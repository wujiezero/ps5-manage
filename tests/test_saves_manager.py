import ftplib
import io
import json
import sys
import tempfile
import time
import unittest
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'server'))
from nas import NasError
from saves_manager import SaveError, SavesManager, parse_save_path
from usbnet import UsbnetError


class FakeFtpConn:
    """In-memory FTP stand-in supporting MLSD, RETR, STOR, MKD, DELE, RMD."""

    def __init__(self, fs):
        self.fs = fs  # path -> bytes (file) or None (dir)
        self.sock = None

    def mlsd(self, path, facts=None):
        root = path.rstrip('/') or '/'
        if root not in self.fs:
            raise ftplib.error_perm('550 not found')
        prefix = '/' if root == '/' else root + '/'
        for k, v in sorted(self.fs.items()):
            if k == root or not k.startswith(prefix):
                continue
            rest = k[len(prefix):]
            if '/' in rest:
                continue
            if v is None:
                yield rest, {'type': 'dir', 'size': '0'}
            else:
                yield rest, {'type': 'file', 'size': str(len(v))}

    def retrbinary(self, cmd, callback, blocksize=65536):
        path = cmd[5:].rstrip('/')
        if path not in self.fs or self.fs[path] is None:
            raise ftplib.error_perm('550 not found')
        callback(self.fs[path])

    def storbinary(self, cmd, fp, blocksize=65536):
        path = cmd[5:].rstrip('/')
        buf = bytearray()
        while True:
            chunk = fp.read(blocksize)
            if not chunk:
                break
            buf.extend(chunk)
        self.fs[path] = bytes(buf)

    def mkd(self, path):
        self.fs.setdefault(path.rstrip('/') or '/', None)

    def delete(self, path):
        key = path.rstrip('/')
        if key not in self.fs or self.fs[key] is None:
            raise ftplib.error_perm('550 not found')
        del self.fs[key]

    def rmd(self, path):
        key = path.rstrip('/')
        if key not in self.fs or self.fs[key] is not None:
            raise ftplib.error_perm('550 not dir')
        del self.fs[key]

    def quit(self):
        pass

    def close(self):
        pass


class FakeNasClient:
    def __init__(self, fs):
        self.fs = fs
        self.fs.setdefault('/', None)

    def close(self):
        pass

    def mkdir(self, path):
        self.fs.setdefault(path.rstrip('/') or '/', None)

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
                'name': rest, 'path': k, 'dir': v is None,
                'size': 0 if v is None else len(v), 'mtime': 1700000000,
            })
        return out

    def open(self, path):
        key = path.rstrip('/')
        if key not in self.fs or self.fs[key] is None:
            raise NasError('not found', status=404)
        return io.BytesIO(self.fs[key])

    def stat(self, path):
        key = path.rstrip('/') or '/'
        if key not in self.fs:
            raise NasError('not found', status=404)
        val = self.fs[key]
        return {'dir': val is None, 'size': 0 if val is None else len(val), 'mtime': 1700000000}

    def write(self, path, chunks, size=None):
        key = path.rstrip('/')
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


class FakeUsbnet:
    def __init__(self, saves=None, fail=False):
        self.saves = saves if saves is not None else []
        self.fail = fail
        self.deleted = []

    def cached(self, host):
        return None

    def request(self, host, method, path, query=None, timeout=30):
        if self.fail:
            raise UsbnetError('unreachable', code='unreachable')
        if method == 'GET' and path == '/mgmt/saves':
            return {'saves': self.saves, 'truncated': False}
        if method == 'POST' and path == '/mgmt/saves/delete':
            self.deleted.append(query['path'])
            return {'ok': True}
        raise UsbnetError('unsupported', code='unavailable')


class FakeTitles:
    def lookup(self, ids=()):
        known = {'PPSA01342': '恶魔之魂 重制版', 'CUSA00900': '血源诅咒'}
        return {'titles': {tid: {'name': known[tid]} for tid in ids if tid in known}}


def wait_job(mgr, job_id, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        snap = mgr.snapshot_one(job_id)
        if snap['state'] in ('done', 'failed', 'canceled'):
            return snap
        time.sleep(0.02)
    raise AssertionError(f'job {job_id} did not finish in time')


class SavesManagerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.ftp_fs = {
            '/': None,
            '/user': None,
            '/user/home': None,
            '/user/home/10000000': None,
            '/user/home/10000000/savedata_prospero': None,
            '/user/home/10000000/savedata_prospero/PPSA01342': None,
            '/user/home/10000000/savedata_prospero/PPSA01342/sdimg_000': b'PS5-SAVE-DATA-1234',
            '/user/home/10000000/savedata_prospero/PPSA01342/meta': None,
            '/user/home/10000000/savedata_prospero/PPSA01342/meta/info.bin': b'META',
            '/user/home/10000000/savedata': None,
            '/user/home/10000000/savedata/CUSA00900': None,
            '/user/home/10000000/savedata/CUSA00900/savedata.bin': b'PS4-SAVE-DATA',
            '/user/home/10000000/savedata/NPXS40001': None,
            '/user/home/10000000/savedata/NPXS40001/sys.bin': b'SYS',
        }
        self.nas_fs = {'/': None}
        self.nas_store = FakeNasStore([
            {'id': 'nas-rw', 'name': '家庭群晖', 'writable': True},
            {'id': 'nas-ro', 'name': '只读盘', 'writable': False},
        ])
        self.usbnet = FakeUsbnet(saves=[
            {'path': '/user/home/10000000/savedata_prospero/PPSA01342', 'size': 22, 'mtime': 1700000000},
            {'path': '/user/home/10000000/savedata/CUSA00900', 'size': 13, 'mtime': 1700000000},
        ])
        self.mgr = SavesManager(
            self.usbnet, self.nas_store, Path(self.tmp.name),
            titles=FakeTitles(),
            client_factory=lambda cfg: FakeNasClient(self.nas_fs),
            ftp_connector=lambda host, ports, timeout=10: (FakeFtpConn(self.ftp_fs), 2120),
        )

    def test_parse_save_path_validation(self):
        info = parse_save_path('/user/home/10000000/savedata_prospero/PPSA01342')
        self.assertEqual(info['kind'], 'ps5')
        self.assertEqual(info['user_id'], '10000000')
        self.assertEqual(info['title_id'], 'PPSA01342')
        with self.assertRaises(SaveError):
            parse_save_path('/user/home/10000000/savedata/NPXS40001')
        with self.assertRaises(SaveError):
            parse_save_path('/user/home/10000000/savedata/../PPSA01342')
        with self.assertRaises(SaveError):
            parse_save_path('/data/games/PPSA01342')

    def test_list_usbnet_and_ftp_fallback(self):
        res = self.mgr.list_console('192.168.1.50')
        self.assertEqual(res['source'], 'usbnet')
        self.assertTrue(res['ftp_available'])
        self.assertEqual(res['ftp_port'], 2120)
        self.assertEqual(len(res['saves']), 2)
        self.assertEqual(res['saves'][0]['name'], '恶魔之魂 重制版')

        # Fallback to FTP when usbnet fails; NPXS system app must be skipped
        self.usbnet.fail = True
        res_ftp = self.mgr.list_console('192.168.1.50')
        self.assertEqual(res_ftp['source'], 'ftp')
        self.assertEqual({s['title_id'] for s in res_ftp['saves']}, {'PPSA01342', 'CUSA00900'})

    def test_list_files_and_download_zip(self):
        detail = self.mgr.list_save_files('192.168.1.50', '/user/home/10000000/savedata_prospero/PPSA01342')
        self.assertEqual({f['rel'] for f in detail['files']}, {'sdimg_000', 'meta/info.bin'})
        temp_dir, zip_path, filename = self.mgr.download_zip('192.168.1.50', '/user/home/10000000/savedata_prospero/PPSA01342')
        try:
            self.assertTrue(filename.startswith('PPSA01342_10000000_'))
            with zipfile.ZipFile(zip_path, 'r') as zf:
                self.assertEqual(set(zf.namelist()), {'PPSA01342/sdimg_000', 'PPSA01342/meta/info.bin'})
                meta = json.loads(zf.comment.decode('utf-8'))
                self.assertEqual(meta['kind'], 'ps5')
        finally:
            import shutil
            shutil.rmtree(temp_dir, ignore_errors=True)

    def test_backup_rolling_retention_and_safe_restore(self):
        # Seed two older regular backups + one beforerestore safety backup
        self.nas_fs['/saves-bak'] = None
        self.nas_fs['/saves-bak/PPSA01342'] = None
        self.nas_fs['/saves-bak/PPSA01342/PPSA01342_10000000_20250101-000001.zip'] = b'old1'
        self.nas_fs['/saves-bak/PPSA01342/PPSA01342_10000000_20250102-000001.zip'] = b'old2'
        self.nas_fs['/saves-bak/PPSA01342/PPSA01342_10000000_20250101-000002_beforerestore.zip'] = b'keep-safety'

        job = self.mgr.start_backup(
            '192.168.1.50', 'nas-rw', '/saves-bak',
            ['/user/home/10000000/savedata_prospero/PPSA01342'],
            keep=2, layout='by_game',
        )
        done = wait_job(self.mgr, job['id'])
        self.assertEqual(done['state'], 'done')
        self.assertEqual(done['done'], 1)
        target_zip = done['results'][0]['target']

        # Oldest regular backup pruned (keep=2), safety backup preserved!
        self.assertNotIn('/saves-bak/PPSA01342/PPSA01342_10000000_20250101-000001.zip', self.nas_fs)
        self.assertIn('/saves-bak/PPSA01342/PPSA01342_10000000_20250102-000001.zip', self.nas_fs)
        self.assertIn('/saves-bak/PPSA01342/PPSA01342_10000000_20250101-000002_beforerestore.zip', self.nas_fs)

        # list_nas_backups finds them and marks before_restore
        listed = self.mgr.list_nas_backups('nas-rw', '/saves-bak')
        self.assertEqual(len(listed['backups']), 3)
        self.assertTrue(any(b['before_restore'] for b in listed['backups']))

        # Modify console save, then restore with safety_backup=True
        self.ftp_fs['/user/home/10000000/savedata_prospero/PPSA01342/sdimg_000'] = b'MODIFIED-ON-PS5'
        rjob = self.mgr.start_restore('192.168.1.50', 'nas-rw', target_zip, target_user='10000000', safety_backup=True)
        rdone = wait_job(self.mgr, rjob['id'])
        self.assertEqual(rdone['state'], 'done')
        self.assertTrue(rdone['safety_path'].endswith('_beforerestore.zip'))
        self.assertIn(rdone['safety_path'], self.nas_fs)
        # Console file restored back to original backup contents
        self.assertEqual(self.ftp_fs['/user/home/10000000/savedata_prospero/PPSA01342/sdimg_000'], b'PS5-SAVE-DATA-1234')
        # Safety snapshot contains the pre-restore console state
        with zipfile.ZipFile(io.BytesIO(self.nas_fs[rdone['safety_path']]), 'r') as zf:
            self.assertEqual(zf.read('PPSA01342/sdimg_000'), b'MODIFIED-ON-PS5')

    def test_backup_by_user_layout_and_copy_user_and_delete(self):
        job = self.mgr.start_backup(
            '192.168.1.50', 'nas-rw', '/saves-user',
            ['/user/home/10000000/savedata/CUSA00900'],
            keep=3, layout='by_user',
        )
        done = wait_job(self.mgr, job['id'])
        self.assertEqual(done['state'], 'done')
        self.assertTrue(done['results'][0]['target'].startswith('/saves-user/10000000/PS4/CUSA00900/'))

        listed = self.mgr.list_nas_backups('nas-rw', '/saves-user')
        self.assertEqual(len(listed['backups']), 1)
        self.assertEqual(listed['backups'][0]['kind'], 'ps4')
        self.assertEqual(listed['backups'][0]['user_id'], '10000000')

        # Cross-user copy
        cjob = self.mgr.start_copy_user('192.168.1.50', '/user/home/10000000/savedata/CUSA00900', '10000001')
        cdone = wait_job(self.mgr, cjob['id'])
        self.assertEqual(cdone['state'], 'done')
        self.assertEqual(self.ftp_fs['/user/home/10000001/savedata/CUSA00900/savedata.bin'], b'PS4-SAVE-DATA')

        # Delete via usbnet
        dres = self.mgr.delete_save('192.168.1.50', '/user/home/10000000/savedata/CUSA00900')
        self.assertEqual(dres['via'], 'usbnet')
        self.assertEqual(self.usbnet.deleted, ['/user/home/10000000/savedata/CUSA00900'])

        # Delete via FTP fallback when usbnet unavailable
        self.usbnet.fail = True
        dres_ftp = self.mgr.delete_save('192.168.1.50', '/user/home/10000001/savedata/CUSA00900')
        self.assertEqual(dres_ftp['via'], 'ftp')
        self.assertNotIn('/user/home/10000001/savedata/CUSA00900/savedata.bin', self.ftp_fs)

    def test_restore_rejects_traversal_zip(self):
        evil = io.BytesIO()
        with zipfile.ZipFile(evil, 'w') as zf:
            zf.writestr('../escape.bin', b'bad')
        self.nas_fs['/saves-bak'] = None
        self.nas_fs['/saves-bak/PPSA01342_10000000_20250101-000001.zip'] = evil.getvalue()
        rjob = self.mgr.start_restore('192.168.1.50', 'nas-rw', '/saves-bak/PPSA01342_10000000_20250101-000001.zip',
                                      target_user='10000000', safety_backup=False)
        rdone = wait_job(self.mgr, rjob['id'])
        self.assertEqual(rdone['state'], 'failed')
        self.assertIn('不安全路径', rdone['error'])

    def test_restore_skips_safety_snapshot_only_on_no_save_data(self):
        from unittest import mock
        import saves_manager

        buf = io.BytesIO()
        with zipfile.ZipFile(buf, 'w') as zf:
            zf.writestr('PPSA01342/sdimg_000', b'NEW-DATA')
        self.nas_fs['/saves-bak'] = None
        bak_path = '/saves-bak/PPSA01342_10000000_20250101-000002.zip'
        self.nas_fs[bak_path] = buf.getvalue()

        # 1) Empty console save slot (_NoSaveData) -> restore proceeds
        with mock.patch.object(self.mgr, '_pack_save_to_zip', side_effect=saves_manager._NoSaveData('empty')):
            job = self.mgr.start_restore('192.168.1.50', 'nas-rw', bak_path,
                                         target_user='10000000', safety_backup=True)
            done = wait_job(self.mgr, job['id'])
            self.assertEqual(done['state'], 'done')
            self.assertEqual(self.ftp_fs['/user/home/10000000/savedata_prospero/PPSA01342/sdimg_000'], b'NEW-DATA')

        # 2) Real SaveError / NasError during snapshot -> restore aborts without overwriting
        self.ftp_fs['/user/home/10000000/savedata_prospero/PPSA01342/sdimg_000'] = b'KEEP-ME'
        for exc in (saves_manager.SaveError('ftp broken'), saves_manager.NasError('nas down')):
            with self.subTest(exc=type(exc).__name__), \
                    mock.patch.object(self.mgr, '_pack_save_to_zip', side_effect=exc):
                job = self.mgr.start_restore('192.168.1.50', 'nas-rw', bak_path,
                                             target_user='10000000', safety_backup=True)
                done = wait_job(self.mgr, job['id'])
                self.assertEqual(done['state'], 'failed')
                self.assertEqual(self.ftp_fs['/user/home/10000000/savedata_prospero/PPSA01342/sdimg_000'], b'KEEP-ME')


if __name__ == '__main__':
    unittest.main()
