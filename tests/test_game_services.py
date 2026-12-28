"""Game management through the console's tom-ps5-usbnet (same interface as before)."""
import io
import sqlite3
import sys
import threading
import unittest
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'server'))

from game_services import (
    GameServices, GameServiceError, install_timeout, parse_cheat_zip, plan_cheat_import, write_cheats,
)
from usbnet import UsbnetError


class FakeUsbnet:
    """Scripted usbnet: responses are (method, path) -> reply or exception."""

    def __init__(self, responses=None):
        self.responses = dict(responses or {})
        self.calls = []

    def require(self, ip, feature):
        self.calls.append(('require', ip, feature))
        reply = self.responses.get(('require', feature), {'base': 'http://x'})
        if isinstance(reply, Exception):
            raise reply
        return reply

    def request(self, ip, method, path, query=None, form=None, timeout=None, raw=False, limit=1 << 20):
        self.calls.append((method, path, query, form))
        key = (method, path)
        reply = self.responses.get(key)
        if reply is None:
            raise AssertionError(f'unexpected usbnet call {method} {path}')
        if isinstance(reply, list):
            reply = reply.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply

    def locate(self, ip):
        return {'base': 'http://x', 'usb_ip': '192.168.0.5', 'native_ip': ip, 'features': []}


def appdb_bytes(rows_by_table):
    """A real sqlite app.db with per-user tables, as bytes."""
    import tempfile, os
    with tempfile.TemporaryDirectory() as folder:
        path = os.path.join(folder, 'app.db')
        conn = sqlite3.connect(path)
        for table, rows in rows_by_table.items():
            conn.execute(f'CREATE TABLE "{table}" (titleId TEXT, appName TEXT)')
            conn.executemany(f'INSERT INTO "{table}" VALUES (?, ?)', rows)
        conn.commit()
        conn.close()
        with open(path, 'rb') as stream:
            return stream.read()

USER = '/user/home' + '/00000001'

class GameServicesTests(unittest.TestCase):
    def services(self, responses):
        return GameServices(FakeUsbnet(responses), poll_interval=0)

    def test_preflight_requires_the_apps_feature(self):
        usb = FakeUsbnet()
        GameServices(usb).preflight('192.0.2.5')
        self.assertEqual(usb.calls, [('require', '192.0.2.5', 'apps')])

    def test_preflight_error_mentions_usbnet_version(self):
        usb = FakeUsbnet({('require', 'apps'): UsbnetError('x', code='outdated')})
        with self.assertRaisesRegex(GameServiceError, 'tom-ps5-usbnet 0.4.0'):
            GameServices(usb).preflight('192.0.2.5')

    def test_register_uses_final_console_path(self):
        usb = FakeUsbnet({('POST', '/mgmt/apps/register'): {'title_id': 'CUSA12345', 'title_name': 'Game',
                                                            'used_nullfs': True}})
        services = GameServices(usb)
        game = {'title': 'CUSA12345', 'path': '/mnt/ext0/games/CUSA12345'}
        result = services.register('192.0.2.5', game)
        self.assertEqual(result['state'], 'done')
        self.assertEqual(result['title'], 'CUSA12345')
        self.assertTrue(result['used_nullfs'])
        method, path, query, form = usb.calls[-1]
        self.assertEqual((method, path), ('POST', '/mgmt/apps/register'))
        self.assertEqual(query, {'path': game['path']})

    def test_registration_with_wrong_identity_is_not_reported_successful(self):
        usb = FakeUsbnet({('POST', '/mgmt/apps/register'): {'title_id': 'PPSA99999'}})
        with self.assertRaisesRegex(GameServiceError, '编号'):
            GameServices(usb).register('192.0.2.5', {'title': 'CUSA12345', 'path': '/data/homebrew/CUSA12345'})

    def test_bad_final_path_is_refused_before_the_call(self):
        usb = FakeUsbnet()
        services = GameServices(usb)
        for path in ('/data/homebrew/../CUSA12345', '/system/CUSA12345', '/data/homebrew/other'):
            with self.subTest(path=path), self.assertRaises(GameServiceError):
                services.register('192.0.2.5', {'title': 'CUSA12345', 'path': path})
        self.assertEqual(usb.calls, [])

    def test_register_installed_conflict_names_the_storage(self):
        usb = FakeUsbnet({('POST', '/mgmt/apps/register'): UsbnetError('x', code='installed', detail='internal')})
        with self.assertRaisesRegex(GameServiceError, '内置存储'):
            GameServices(usb).register('192.0.2.5', {'title': 'CUSA12345', 'path': '/mnt/ext0/games/CUSA12345'})

    def test_installed_maps_titles_and_adds_appdb_rows(self):
        blob = appdb_bytes({
            'tbl_info_10000001': [('PPSA11111', 'Homebrew Game'), ('NPXS20001', 'System Thing'), ('PPSA22222', 'No Dir')],
            'tbl_info_10000002': [('CUSA12345', 'Already Listed')],
        })
        usb = FakeUsbnet({
            ('GET', '/mgmt/apps'): {'titles': [
                {'title_id': 'CUSA12345', 'title_name': 'Game', 'origin': 'registered',
                 'source': '/data/games/CUSA12345', 'image_backed': False, 'system': False}],
                'app_dirs': ['CUSA12345', 'PPSA11111'], 'incomplete': False},
            ('GET', '/mgmt/appdb'): blob,
        })
        result = GameServices(usb).installed('192.0.2.5')
        titles = {item['title']: item for item in result['titles']}
        self.assertIn('PPSA11111', titles)          # addition from app.db
        self.assertEqual(titles['PPSA11111']['name'], 'Homebrew Game')
        self.assertEqual(titles['PPSA11111']['origin'], 'pkg')
        self.assertNotIn('NPXS20001', titles)       # system rows stay out
        self.assertNotIn('PPSA22222', titles)       # no app dir -> not installed any more
        self.assertEqual(titles['CUSA12345']['name'], 'Game')   # appmeta wins over the db row
        self.assertFalse(result['incomplete'])

    def test_installed_appdb_failure_is_incomplete_not_an_error(self):
        usb = FakeUsbnet({
            ('GET', '/mgmt/apps'): {'titles': [], 'app_dirs': ['PPSA11111'], 'incomplete': False},
            ('GET', '/mgmt/appdb'): UsbnetError('x', code='not_found', status=404),
        })
        result = GameServices(usb).installed('192.0.2.5')
        self.assertTrue(result['incomplete'])

    def test_installed_skips_appdb_when_app_dirs_already_listed(self):
        usb = FakeUsbnet({
            ('GET', '/mgmt/apps'): {'titles': [
                {'title_id': 'CUSA12345', 'title_name': 'Game', 'origin': 'pkg',
                 'source': '', 'image_backed': False, 'system': False}],
                'app_dirs': ['CUSA12345', 'NPXS20001'], 'incomplete': False},
        })
        result = GameServices(usb).installed('192.0.2.5')
        self.assertFalse(result['incomplete'])
        self.assertEqual([c[1] for c in usb.calls], ['/mgmt/apps'])

    def test_package_install_job_running_is_conflict_and_extended_prefixes(self):
        usb = FakeUsbnet({('POST', '/mgmt/pkg/install'): UsbnetError('x', code='job_running', status=409)})
        url = 'http://192.0.2.1:8090/p/abcdefghijklmnopqrstuvwx.pkg'
        result = GameServices(usb, poll_interval=0).package_install('192.0.2.5', {'url': url})
        self.assertEqual((result['state'], result['error_code']), ('conflict', 'busy'))
        usb_reg = FakeUsbnet({('POST', '/mgmt/apps/register'): {'title_id': 'ELAS10001', 'title_name': 'Asia'}})
        reg = GameServices(usb_reg).register('192.0.2.5', {'title': 'ELAS10001', 'path': '/mnt/ext0/ELAS10001'})
        self.assertEqual(reg['title'], 'ELAS10001')

    def test_installed_wal_part_is_optional(self):
        blob = appdb_bytes({'tbl_info_1': [('PPSA11111', 'G')]})
        usb = FakeUsbnet({
            ('GET', '/mgmt/apps'): {'titles': [], 'app_dirs': ['PPSA11111'], 'incomplete': False},
            ('GET', '/mgmt/appdb'): blob,
        })
        result = GameServices(usb).installed('192.0.2.5')
        self.assertEqual([t['title'] for t in result['titles']], ['PPSA11111'])
        wal_calls = [c for c in usb.calls if c[2] == {'part': 'wal'}]
        self.assertTrue(wal_calls)

    def test_unregister_passes_registration_only_zero(self):
        usb = FakeUsbnet({('POST', '/mgmt/apps/unregister'): {'sony_uninstall_refused': False,
                                                              'still_present': False}})
        result = GameServices(usb).unregister('192.0.2.5', 'CUSA12345')
        self.assertFalse(result['refused'])
        query = usb.calls[-1][2]
        self.assertEqual(query['registration_only'], 0)

    def test_unregister_refusal_is_returned_not_raised(self):
        usb = FakeUsbnet({('POST', '/mgmt/apps/unregister'): UsbnetError('x', code='uninstall_refused',
                                                                         detail='0x80990015', status=502)})
        result = GameServices(usb).unregister('192.0.2.5', 'CUSA12345')
        self.assertTrue(result['refused'])
        self.assertEqual(result['rc'], '0x80990015')

    def test_saves_filters_to_the_title(self):
        usb = FakeUsbnet({('GET', '/mgmt/saves'): {'saves': [
            {'path': USER + '/savedata/CUSA12345', 'title_id': 'CUSA12345', 'size': 10, 'user_id': '00000001'},
            {'path': USER + '/savedata/PPSA99999', 'title_id': 'PPSA99999', 'size': 5, 'user_id': '00000001'},
        ], 'truncated': False}})
        result = GameServices(usb).saves('192.0.2.5', 'CUSA12345')
        self.assertEqual(len(result['saves']), 1)
        self.assertEqual(result['saves'][0]['user'], '00000001')

    def test_delete_save_validates_the_path(self):
        usb = FakeUsbnet({('POST', '/mgmt/saves/delete'): {}})
        services = GameServices(usb)
        services.delete_save('192.0.2.5', USER + '/savedata/CUSA12345', 'CUSA12345')
        with self.assertRaises(GameServiceError):
            services.delete_save('192.0.2.5', USER + '/savedata/PPSA99999', 'CUSA12345')

    def test_package_install_posts_form_and_polls_fs_job(self):
        usb = FakeUsbnet({
            ('POST', '/mgmt/pkg/install'): {'ok': True},
            ('GET', '/fs/job'): [
                {'kind': 'pkg', 'state': 'running', 'done': 100, 'total': 200, 'detail': ''},
                {'kind': 'pkg', 'state': 'done', 'done': 200, 'total': 200, 'detail': ''},
            ],
        })
        url = 'http://192.0.2.1:8090/p/abcdefghijklmnopqrstuvwx.pkg'
        seen = []
        result = GameServices(usb, poll_interval=0).package_install(
            '192.0.2.5', {'url': url}, progress=lambda status: seen.append(status['phase']), name='game.pkg')
        self.assertEqual((result['state'], result['verdict']), ('done', 'installed'))
        form = usb.calls[0][3]
        self.assertEqual(form['url'], url)
        self.assertEqual(form['name'], 'game.pkg')
        self.assertEqual(seen, ['transfer', 'verify'])

    def test_package_install_tolerates_transient_poll_failures(self):
        # Dropped polls must not kill a running install; a good poll resets the count.
        usb = FakeUsbnet({
            ('POST', '/mgmt/pkg/install'): {'ok': True},
            ('GET', '/fs/job'): [
                UsbnetError('x', code='unreachable'),
                UsbnetError('x', code='unreachable'),
                {'kind': 'pkg', 'state': 'running', 'done': 100, 'total': 200, 'detail': ''},
                UsbnetError('x', code='unreachable'),
                UsbnetError('x', code='failed'),
                UsbnetError('x', code='unreachable'),
                UsbnetError('x', code='unreachable'),
                UsbnetError('x', code='unreachable'),      # 5 in a row, still tolerated
                {'kind': 'pkg', 'state': 'done', 'done': 200, 'total': 200, 'detail': ''},
            ],
        })
        url = 'http://192.0.2.1:8090/p/abcdefghijklmnopqrstuvwx.pkg'
        result = GameServices(usb, poll_interval=0).package_install('192.0.2.5', {'url': url})
        self.assertEqual(result['state'], 'done')

    def test_package_install_sustained_poll_failure_is_status_failed(self):
        usb = FakeUsbnet({
            ('POST', '/mgmt/pkg/install'): {'ok': True},
            ('GET', '/fs/job'): [UsbnetError('x', code='unreachable')] * 7,
        })
        url = 'http://192.0.2.1:8090/p/abcdefghijklmnopqrstuvwx.pkg'
        result = GameServices(usb, poll_interval=0).package_install('192.0.2.5', {'url': url})
        self.assertEqual(result['state'], 'failed')
        self.assertEqual(result['error_code'], 'status_failed')

    def test_package_install_promoting_maps_to_install_phase(self):
        usb = FakeUsbnet({
            ('POST', '/mgmt/pkg/install'): {'ok': True},
            ('GET', '/fs/job'): [
                {'kind': 'pkg', 'state': 'running', 'done': 0, 'total': 200, 'detail': 'promoting'},
                {'kind': 'pkg', 'state': 'done', 'done': 200, 'total': 200, 'detail': ''},
            ],
        })
        url = 'http://192.0.2.1:8090/p/abcdefghijklmnopqrstuvwx.pkg'
        seen = []
        GameServices(usb, poll_interval=0).package_install('192.0.2.5', {'url': url},
                                                           progress=lambda s: seen.append(s['phase']))
        self.assertEqual(seen, ['install', 'verify'])

    def test_package_install_busy_conflict(self):
        usb = FakeUsbnet({('POST', '/mgmt/pkg/install'): UsbnetError('x', code='busy', status=409)})
        url = 'http://192.0.2.1:8090/p/abcdefghijklmnopqrstuvwx.pkg'
        result = GameServices(usb, poll_interval=0).package_install('192.0.2.5', {'url': url})
        self.assertEqual((result['state'], result['error_code']), ('conflict', 'busy'))

    def test_package_install_error_texts(self):
        for code, needle in (('no_space', '空间不足'), ('source_unreachable', 'host_ip'),
                             ('source_changed', '被修改'), ('bad_pkg', 'PKG')):
            with self.subTest(code=code):
                usb = FakeUsbnet({
                    ('POST', '/mgmt/pkg/install'): {'ok': True},
                    ('GET', '/fs/job'): [{'kind': 'pkg', 'state': 'failed', 'error': code, 'detail': ''}],
                })
                url = 'http://192.0.2.1:8090/p/abcdefghijklmnopqrstuvwx.pkg'
                result = GameServices(usb, poll_interval=0).package_install('192.0.2.5', {'url': url})
                self.assertEqual(result['state'], 'failed')
                self.assertIn(needle, result['error'])

    def test_package_install_decodes_the_sony_code(self):
        """A refusal carries a code; the table borrowed from ps5upload says what it means."""
        url = 'http://192.0.2.1:8090/p/abcdefghijklmnopqrstuvwx.pkg'
        for detail, needle, shown in (('0x80a30004', '先安装本体', '0x80A30004'),
                                      ('0x80a30011', '版本', '0x80A30011'),
                                      ('0x80b21165', '没有公开含义', '0x80B21165')):
            with self.subTest(detail=detail):
                usb = FakeUsbnet({
                    ('POST', '/mgmt/pkg/install'): {'ok': True},
                    ('GET', '/fs/job'): [{'kind': 'pkg', 'state': 'failed',
                                          'error': 'install_refused', 'detail': detail}],
                })
                result = GameServices(usb, poll_interval=0).package_install('192.0.2.5', {'url': url})
                self.assertEqual(result['error_code'], 'install_refused')
                self.assertIn(needle, result['error'])
                self.assertEqual(result['sony_code'], shown)

    def test_package_install_preserves_a_code_reported_after_transfer_starts(self):
        usb = FakeUsbnet({
            ('POST', '/mgmt/pkg/install'): {'ok': True},
            ('GET', '/fs/job'): [{'kind': 'pkg', 'state': 'failed', 'done': 4096,
                                  'error': 'install_failed', 'detail': '0x80b21165'}],
        })
        url = 'http://192.0.2.1:8090/p/abcdefghijklmnopqrstuvwx.pkg'
        result = GameServices(usb, poll_interval=0).package_install('192.0.2.5', {'url': url})
        self.assertEqual(result['sony_code'], '0x80B21165')
        self.assertIn('0x80B21165', result['error'])
        self.assertNotIn('开始下载前', result['error'])

    def test_a_refusal_without_a_code_keeps_the_plain_wording(self):
        usb = FakeUsbnet({
            ('POST', '/mgmt/pkg/install'): {'ok': True},
            ('GET', '/fs/job'): [{'kind': 'pkg', 'state': 'failed',
                                  'error': 'install_refused', 'detail': ''}],
        })
        url = 'http://192.0.2.1:8090/p/abcdefghijklmnopqrstuvwx.pkg'
        result = GameServices(usb, poll_interval=0).package_install('192.0.2.5', {'url': url})
        self.assertIn('主机安装器拒绝了这个 PKG', result['error'])
        self.assertEqual(result['sony_code'], '')

    def test_package_install_refuses_odd_urls(self):
        services = GameServices(FakeUsbnet(), poll_interval=0)
        for source in ({'url': 'file:///etc/passwd'}, {'url': 'http://evil.example/x.pkg'},
                       {'url': 'http://1.2.3.4:1/a b'}, {'url': 'x', 'host_file': '/a.pkg'}, '/tmp/game.pkg'):
            with self.subTest(source=source), self.assertRaises(GameServiceError):
                services.package_install('192.0.2.5', source)

    def test_package_install_timeout_and_cancel_post_cancel(self):
        usb = FakeUsbnet({
            ('POST', '/mgmt/pkg/install'): {'ok': True},
            ('GET', '/fs/job'): [{'kind': 'pkg', 'state': 'running', 'done': 0, 'total': 1}],
            ('POST', '/fs/cancel'): {'ok': True},
        })
        url = 'http://192.0.2.1:8090/p/abcdefghijklmnopqrstuvwx.pkg'
        result = GameServices(usb, poll_interval=0).package_install('192.0.2.5', {'url': url}, timeout=0.0)
        self.assertEqual((result['state'], result['error_code']), ('failed', 'timeout'))
        self.assertIn(('POST', '/fs/cancel', None, None), usb.calls)

        usb = FakeUsbnet({
            ('POST', '/mgmt/pkg/install'): {'ok': True},
            ('GET', '/fs/job'): [{'kind': 'pkg', 'state': 'canceled', 'error': ''}],
            ('POST', '/fs/cancel'): {'ok': True},
        })
        cancel = threading.Event()
        cancel.set()
        result = GameServices(usb, poll_interval=0).package_install('192.0.2.5', {'url': url}, cancel=cancel)
        self.assertEqual(result['state'], 'canceled')
        self.assertIn(('POST', '/fs/cancel', None, None), usb.calls)

    def test_install_timeout_scales_with_size_with_a_ten_minute_floor(self):
        self.assertEqual(install_timeout(0), 600)
        self.assertEqual(install_timeout(100 << 20), 600)
        self.assertGreater(install_timeout(50 << 30), 6 * 3600)

    def test_write_cheats_creates_eta_hen_folders_and_skips_bad_members(self):
        data = io.BytesIO()
        with zipfile.ZipFile(data, 'w') as archive:
            archive.writestr('cheats/json/CUSA12345_01.00.json', '{"a": 1}')
            archive.writestr('CUSA12345_01.00.shn', b'<xml/>')
            archive.writestr('../../etc/CUSA12345.mc4', b'evil')
            archive.writestr('readme.txt', b'x')
        files = FakeFiles()
        result = write_cheats(files, parse_cheat_zip(data.getvalue(), title='CUSA12345'))
        self.assertEqual(sorted(result['written']), ['/data/etaHEN/cheats/json/CUSA12345_01.00.json',
                                                     '/data/etaHEN/cheats/shn/CUSA12345_01.00.shn'])
        self.assertEqual(files.uploads['/data/etaHEN/cheats/shn/CUSA12345_01.00.shn'], b'<xml/>')
        self.assertIn('/data/etaHEN/cheats', files.dirs)
        self.assertNotIn('/etc', ' '.join(files.uploads))
        self.assertIn('重新加载', result['note'])
        self.assertTrue(any('readme.txt' in warning or '..' in warning for warning in result['warnings']))

    def test_write_cheats_keeps_going_after_one_upload_fails(self):
        files = FakeFiles(fail='a')
        parsed = {'files': [{'format': 'json', 'name': 'a', 'data': b'1'},
                            {'format': 'json', 'name': 'b', 'data': b'2'}], 'warnings': []}
        result = write_cheats(files, parsed)
        self.assertEqual(result['written'], ['/data/etaHEN/cheats/json/b'])
        self.assertTrue(any('失败' in warning for warning in result['warnings']))

    def test_cheat_zip_normalizes_eta_hen_wrapper_and_validates_identity(self):
        data = io.BytesIO()
        with zipfile.ZipFile(data, 'w') as archive:
            archive.writestr('wrapper/etaHEN/cheats/json/CUSA12345.json', '{}')
            archive.writestr('wrapper/etaHEN/cheats/shn/CUSA12345_01.00.shn', b'shn')
            archive.writestr('wrapper/etaHEN/cheats/mc4/PPSA99999_01.00.mc4', b'bad')
        result = parse_cheat_zip(data.getvalue(), title='CUSA12345', version='01.00')
        self.assertEqual([item['format'] for item in result['files']], ['json', 'shn'])
        self.assertTrue(any('PPSA99999' in warning for warning in result['warnings']))

    def test_cheat_plan_routes_all_formats_and_requires_explicit_transfer(self):
        result = plan_cheat_import([
            'CUSA12345.json', 'CUSA12345_01.00.shn', 'CUSA12345_01.00.mc4',
        ], title='CUSA12345', version='01.00')
        self.assertEqual([item['destination'] for item in result['files']], [
            '/data/etaHEN/cheats/json/CUSA12345.json',
            '/data/etaHEN/cheats/shn/CUSA12345_01.00.shn',
            '/data/etaHEN/cheats/mc4/CUSA12345_01.00.mc4',
        ])
        self.assertTrue(any('传输' in warning and '加载' in warning for warning in result['warnings']))

    def test_cheat_zip_enforces_streaming_decompressed_byte_cap(self):
        data = io.BytesIO()
        with zipfile.ZipFile(data, 'w', compression=zipfile.ZIP_DEFLATED) as archive:
            archive.writestr('etaHEN/cheats/json/CUSA12345.json', b'A' * 6000)
            archive.writestr('etaHEN/cheats/json/CUSA12346.json', b'B' * 6000)
        # Small max_zip_bytes allows the compressed ZIP itself, while total decompressed bytes exceed it.
        raw = data.getvalue()
        self.assertLess(len(raw), 4096)
        result = parse_cheat_zip(raw, max_zip_bytes=4096, max_member_bytes=8192)
        self.assertEqual(result['files'], [])
        self.assertTrue(any('大小上限' in w for w in result['warnings']))


class FakeFiles:
    def __init__(self, fail=None):
        self.dirs, self.uploads, self.fail = set(), {}, fail

    def mkdir(self, path):
        if path in self.dirs:
            raise OSError('exists')
        self.dirs.add(path)

    def upload(self, directory, name, chunks, length, overwrite=False):
        if name == self.fail:
            raise OSError('disk full')
        self.uploads[f'{directory}/{name}'] = b''.join(chunks)


if __name__ == '__main__':
    unittest.main()
