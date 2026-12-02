import io
import json
import posixpath
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'server'))
from cheats_manager import (
    CheatError,
    CheatsManager,
    parse_cheat_content,
    parse_cheat_filename,
    valid_cheat_filename,
    validate_cheat_path,
)
from files import FileServiceError
from nas import NasError


class FakeFileProxy:
    def __init__(self, host='192.168.1.50'):
        self.host = host
        self.store = {}  # abs_path -> bytes
        self.dirs = set()

    def mkdir(self, path):
        self.dirs.add(path.rstrip('/'))

    def list(self, path):
        root = path.rstrip('/')
        prefix = root + '/'
        entries = []
        found_dir = root in self.dirs or any(p.startswith(prefix) for p in self.store)
        if not found_dir:
            raise FileServiceError('not found', status=404)
        for p, data in sorted(self.store.items()):
            if not p.startswith(prefix):
                continue
            rest = p[len(prefix):]
            if '/' not in rest:
                entries.append({'name': rest, 'dir': False, 'size': len(data), 'mtime': 1700000000})
        return {'entries': entries}

    def read_bytes(self, path, limit=4 << 20):
        if path not in self.store:
            raise FileServiceError('not found', status=404)
        data = self.store[path]
        if len(data) > limit:
            raise FileServiceError('too large', status=413)
        return data

    def upload(self, directory, name, chunks, length, overwrite=False):
        target = f'{directory.rstrip("/")}/{name}'
        if target in self.store and not overwrite:
            raise FileServiceError('exists', status=409)
        self.store[target] = b''.join(chunks)
        return {'ok': True}

    def delete(self, path):
        if path not in self.store:
            raise FileServiceError('not found', status=404)
        del self.store[path]
        return {'ok': True}


class FakeNasClient:
    def __init__(self, fs):
        self.fs = fs  # shared dict: path -> bytes (file) or None (dir)
        self.fs.setdefault('/', None)

    def close(self):
        pass

    def mkdir(self, path):
        self.fs.setdefault(path.rstrip('/') or '/', None)

    def stat(self, path):
        key = path.rstrip('/') or '/'
        if key not in self.fs:
            raise NasError('not found', status=404)
        val = self.fs[key]
        if val is None:
            return {'name': posixpath.basename(key), 'path': key, 'dir': True, 'size': 0, 'mtime': 0}
        return {'name': posixpath.basename(key), 'path': key, 'dir': False, 'size': len(val), 'mtime': 1700000000}

    def list(self, path):
        root = path.rstrip('/') or '/'
        if root not in self.fs:
            raise NasError('not found', status=404)
        prefix = '/' if root == '/' else root + '/'
        out = []
        for k, v in sorted(self.fs.items()):
            if k == root or not k.startswith(prefix):
                continue
            rest = k[len(prefix):]
            if '/' in rest:
                continue
            out.append({
                'name': rest,
                'path': k,
                'dir': v is None,
                'size': 0 if v is None else len(v),
                'mtime': 1700000000,
            })
        return out

    def open(self, path):
        key = path.rstrip('/')
        if key not in self.fs or self.fs[key] is None:
            raise NasError('not found', status=404)
        return io.BytesIO(self.fs[key])

    def write(self, path, chunks, size=None):
        key = path.rstrip('/')
        parent = posixpath.dirname(key) or '/'
        self.fs.setdefault(parent, None)
        self.fs[key] = b''.join(chunks)

    def rename(self, src, dst):
        self.fs[dst.rstrip('/')] = self.fs.pop(src.rstrip('/'))

    def delete(self, path):
        self.fs.pop(path.rstrip('/'), None)


class FakeNasStore:
    def __init__(self, configs):
        self.configs = {c['id']: c for c in configs}

    def get(self, ident):
        if ident not in self.configs:
            raise NasError('没有这个 NAS 连接', status=404)
        return dict(self.configs[ident])


class FakeTitles:
    def __init__(self):
        self.entries = {
            'PPSA01342': {'zh': '恶魔之魂 重制版', 'en': "Demon's Souls"},
            'CUSA00900': {'zh': '血源诅咒', 'en': 'Bloodborne'},
        }

    def entry(self, tid):
        return self.entries.get(tid)

    def lookup(self, ids=()):
        return {'titles': {tid: {'name': self.entries[tid]['zh']} for tid in ids if tid in self.entries}}


class FakeUrlResponse:
    def __init__(self, payload):
        self.buf = io.BytesIO(payload)

    def read(self, n=-1):
        return self.buf.read(n)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass


class CheatsManagerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.files = FakeFileProxy()
        self.nas_fs = {'/': None}
        self.nas_store = FakeNasStore([
            {'id': 'nas-rw', 'name': '家庭群晖', 'writable': True},
            {'id': 'nas-ro', 'name': '只读备份盘', 'writable': False},
        ])
        self.urls = {}

        def fake_opener():
            class _Opener:
                def open(_, req, timeout=20):
                    url = req.full_url if hasattr(req, 'full_url') else str(req)
                    if url not in self.urls:
                        raise OSError(f'404 {url}')
                    return FakeUrlResponse(self.urls[url])
            return _Opener()

        self.mgr = CheatsManager(
            self.files, self.nas_store, Path(self.tmp.name),
            titles=FakeTitles(),
            client_factory=lambda cfg: FakeNasClient(self.nas_fs),
            opener_factory=fake_opener,
        )

    def test_filename_and_path_validation(self):
        self.assertEqual(parse_cheat_filename('PPSA01342_01.004.json'), ('PPSA01342', '01.004'))
        self.assertEqual(parse_cheat_filename('CUSA00900_01.09_v2.shn'), ('CUSA00900', '01.09'))
        self.assertEqual(parse_cheat_filename('notes.json'), ('', ''))
        self.assertEqual(valid_cheat_filename('PPSA01342_01.00.json'), ('json', 'PPSA01342_01.00.json'))
        with self.assertRaises(CheatError):
            valid_cheat_filename('../evil.json')
        with self.assertRaises(CheatError):
            valid_cheat_filename('bad.txt')
        self.assertEqual(validate_cheat_path('/data/etaHEN/cheats/json/PPSA01342_01.00.json'),
                         ('json', 'PPSA01342_01.00.json'))
        with self.assertRaises(CheatError):
            validate_cheat_path('/data/etaHEN/cheats/json/../shn/PPSA01342_01.00.shn')
        with self.assertRaises(CheatError):
            validate_cheat_path('/data/etaHEN/cheats/json/PPSA01342_01.00.shn')

    def test_parse_cheat_content_json_shn_mc4(self):
        jdata = json.dumps({
            'name': 'Bloodborne',
            'id': 'CUSA00900',
            'version': '01.09',
            'credits': ['AuthorA'],
            'mods': [{'name': 'Infinite HP', 'type': 'checkbox', 'memory': [{'offset': '1', 'on': '90'}]}],
        }).encode('utf-8')
        parsed = parse_cheat_content('json', 'CUSA00900_01.09.json', jdata)
        self.assertEqual(parsed['title_id'], 'CUSA00900')
        self.assertEqual(parsed['credits'], 'AuthorA')
        self.assertEqual(len(parsed['mods']), 1)
        self.assertEqual(parsed['mods'][0]['patches'], 1)

        shn = b'<Trainer Game="Demon\'s Souls" Cusa="PPSA01342" Version="01.004" Creators="Modder"><Cheat Text="God Mode" Description="No dmg"><Cheatline /><Cheatline /></Cheat></Trainer>'
        parsed_shn = parse_cheat_content('shn', 'PPSA01342_01.004.shn', shn)
        self.assertEqual(parsed_shn['game_name'], "Demon's Souls")
        self.assertEqual(parsed_shn['mods'][0]['name'], 'God Mode')
        self.assertEqual(parsed_shn['mods'][0]['patches'], 2)

        parsed_mc4 = parse_cheat_content('mc4', 'CUSA00900_01.09.mc4', b'\x00\xffencrypted-mc4-payload')
        self.assertTrue(parsed_mc4['encrypted'])
        self.assertEqual(parsed_mc4['mods'], [])

    def test_console_upload_list_detail_delete(self):
        sample = json.dumps({'name': 'Bloodborne', 'id': 'CUSA00900', 'mods': [{'name': 'Inf Stamina'}]}).encode()
        self.mgr.upload_bytes('CUSA00900_01.09.json', sample)
        listing = self.mgr.list_console()
        self.assertEqual(listing['total_files'], 1)
        self.assertEqual(listing['games'][0]['title_id'], 'CUSA00900')
        self.assertEqual(listing['games'][0]['name'], '血源诅咒')

        detail = self.mgr.detail('/data/etaHEN/cheats/json/CUSA00900_01.09.json')
        self.assertEqual(detail['mods'][0]['name'], 'Inf Stamina')

        # Upload a ZIP containing another cheat file
        zbuf = io.BytesIO()
        with zipfile.ZipFile(zbuf, 'w') as zf:
            zf.writestr('shn/PPSA01342_01.004.shn', b'<Trainer><Cheat Text="Max Souls"/></Trainer>')
        up = self.mgr.upload_bytes('pack.zip', zbuf.getvalue())
        self.assertEqual(up['kind'], 'zip')
        self.assertEqual(len(up['written']), 1)

        # Delete by title_id
        deleted = self.mgr.delete(title_id='PPSA01342')
        self.assertEqual(deleted['deleted'], ['/data/etaHEN/cheats/shn/PPSA01342_01.004.shn'])

    def test_repo_search_dedup_and_install(self):
        self.urls['https://raw.githubusercontent.com/etaHEN/PS5_Cheats/main/json.txt'] = (
            b'PPSA01342_01.004.json=Demon\'s Souls\n'
        )
        self.urls['https://raw.githubusercontent.com/GoldHEN/GoldHEN_Cheat_Repository/main/json.txt'] = (
            b'PPSA01342_01.004.json=Duplicate Should Lose\nCUSA00900_01.09.json=Bloodborne\n'
        )
        self.urls['https://api.github.com/repos/TeeKay87/HEN-Cheats-Collection/git/trees/master?recursive=1'] = json.dumps({
            'tree': [{'type': 'blob', 'path': 'cheats/mc4/CUSA00900_01.09.mc4'}]
        }).encode()
        self.urls['https://raw.githubusercontent.com/etaHEN/PS5_Cheats/main/json/PPSA01342_01.004.json'] = (
            b'{"name":"Demon\'s Souls","mods":[{"name":"Inf HP"}]}'
        )

        # Chinese query matches via FakeTitles
        zh_res = self.mgr.search_repos(query='恶魔之魂')
        self.assertEqual(zh_res['total'], 1)
        self.assertEqual(zh_res['entries'][0]['repo_id'], 'etahen')  # priority wins over goldhen duplicate

        # Installed filter
        inst = self.mgr.search_repos(installed_titles={'CUSA00900'})
        self.assertEqual(inst['total'], 2)

        # Install from repo writes to PS5
        res = self.mgr.install_from_repo('etahen', 'json', 'PPSA01342_01.004.json')
        self.assertTrue(res['ok'])
        self.assertIn('/data/etaHEN/cheats/json/PPSA01342_01.004.json', self.files.store)

    def test_nas_backup_zip_and_mirror_and_restore(self):
        self.mgr.write_file('json', 'CUSA00900_01.09.json', b'{"mods":[{"name":"HP"}]}')
        self.mgr.write_file('shn', 'PPSA01342_01.004.shn', b'<Trainer><Cheat Text="MP"/></Trainer>')

        # Read-only NAS is rejected with 403
        with self.assertRaises(NasError) as ctx:
            self.mgr.backup_to_nas('nas-ro', '/cheats-bak', mode='zip')
        self.assertEqual(ctx.exception.status, 403)

        # ZIP snapshot backup
        bak_zip = self.mgr.backup_to_nas('nas-rw', '/cheats-bak', mode='zip')
        self.assertEqual(bak_zip['files'], 2)
        self.assertTrue(bak_zip['target'].endswith('.zip'))

        # Mirror backup
        bak_mir = self.mgr.backup_to_nas('nas-rw', '/cheats-bak', mode='mirror')
        self.assertEqual(bak_mir['files'], 2)

        # List NAS backups shows both ZIP and mirror formats
        listed = self.mgr.list_nas_backups('nas-rw', '/cheats-bak')
        self.assertTrue(listed['has_mirror'])
        self.assertEqual(listed['mirror_formats'], ['json', 'shn'])
        self.assertEqual(len(listed['backups']), 1)

        # Wipe console and restore from ZIP
        self.files.store.clear()
        restored = self.mgr.restore_from_nas('nas-rw', bak_zip['target'], kind='zip')
        self.assertEqual(len(restored['written']), 2)
        self.assertIn('/data/etaHEN/cheats/json/CUSA00900_01.09.json', self.files.store)

        # Wipe console and restore from mirror directory
        self.files.store.clear()
        restored_m = self.mgr.restore_from_nas('nas-rw', '/cheats-bak', kind='mirror')
        self.assertEqual(len(restored_m['written']), 2)

        # Malicious traversal ZIP member is ignored safely
        evil = io.BytesIO()
        with zipfile.ZipFile(evil, 'w') as zf:
            zf.writestr('../../etc/passwd.json', b'{"x":1}')
            zf.writestr('json/CUSA00900_01.09.json', b'{"ok":true}')
        self.nas_fs['/cheats-bak/evil.zip'] = evil.getvalue()
        self.files.store.clear()
        res_evil = self.mgr.restore_from_nas('nas-rw', '/cheats-bak/evil.zip', kind='zip')
        self.assertEqual(res_evil['written'], ['/data/etaHEN/cheats/json/CUSA00900_01.09.json'])
        self.assertTrue(any('不安全路径' in w for w in res_evil['warnings']))


if __name__ == '__main__':
    unittest.main()
