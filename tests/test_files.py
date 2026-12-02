import json
import sys
import threading
import unittest
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'server'))
from files import FileProxy, FileServiceError, _check_path

VOLUMES = {'volumes': [{'path': '/data', 'kind': 'internal', 'format': 'ufs',
                        'total': 1000, 'free': 400}]}
LISTING = {'path': '/data', 'entries': [
    {'name': 'homebrew', 'kind': 'folder', 'size': 0, 'mtime': 1700000000},
    {'name': 'a.elf', 'kind': 'file', 'size': 12, 'mtime': 1700000001}], 'truncated': False}
uploads = []
actions = []


class FakeFiles(BaseHTTPRequestHandler):
    def log_message(self, *_a):
        pass

    def _send(self, payload, code=200, ctype='application/json'):
        body = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        self.send_response(code)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        split = urllib.parse.urlsplit(self.path)
        if split.path == '/fs/volumes':
            return self._send(VOLUMES)
        if split.path == '/fs/list':
            return self._send(LISTING)
        if split.path == '/fs/get':
            return self._send(b'ELF-DATA', ctype='application/octet-stream')
        if split.path == '/fs/tar':
            return self._send(b'TARBALL', ctype='application/x-tar')
        if split.path == '/fs/job':
            return self._send({'state': 'copying', 'percent': 42})
        if split.path == '/fs/transfers':
            return self._send({'transfers': []})
        if split.path == '/fs/size':
            return self._send({'size': 999})
        return self._send({'error': 'not found'}, 404)

    def do_POST(self):
        split = urllib.parse.urlsplit(self.path)
        query = dict(urllib.parse.parse_qsl(split.query))
        length = int(self.headers.get('Content-Length') or 0)
        body = self.rfile.read(length) if length else b''
        actions.append((split.path, query))
        if split.path == '/fs/put':
            uploads.append((query.get('path'), body))
            return self._send({'ok': True})
        if split.path in ('/fs/mkdir', '/fs/rename', '/fs/delete', '/fs/copy', '/fs/move',
                          '/fs/cancel', '/fs/bench'):
            return self._send({})
        return self._send({'error': 'not found'}, 404)


class ProxyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(('127.0.0.1', 0), FakeFiles)
        cls.server.daemon_threads = True
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.proxy = FileProxy('127.0.0.0/8', host='127.0.0.1',
                              port=cls.server.server_address[1], timeout=3)

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def test_info_reports_reachable(self):
        info = self.proxy.info()
        self.assertTrue(info['configured'] and info['reachable'])
        self.assertEqual(info['host'], '127.0.0.1')

    def test_list_normalizes_entries(self):
        listing = self.proxy.list('/data')
        self.assertEqual(listing['path'], '/data')
        folder = listing['entries'][0]
        self.assertTrue(folder['dir'])
        self.assertEqual(folder['path'], '/data/homebrew')
        self.assertEqual(listing['entries'][1]['size'], 12)

    def test_volumes_passthrough(self):
        self.assertEqual(self.proxy.volumes()['volumes'][0]['path'], '/data')

    def test_download_streams_bytes(self):
        with self.proxy.stream('/data/a.elf') as response:
            self.assertEqual(response.read(), b'ELF-DATA')

    def test_tar_streams_bytes(self):
        with self.proxy.stream_folder('/data') as response:
            self.assertEqual(response.read(), b'TARBALL')

    def test_mutations_reach_console(self):
        actions.clear()
        self.proxy.mkdir('/data/new')
        self.proxy.rename('/data/a', '/data/b')
        self.proxy.delete('/data/b')
        self.proxy.copy('/data/a', '/data/c')
        self.proxy.copy('/data/a', '/data/d', move=True)
        self.assertEqual([a[0] for a in actions],
                         ['/fs/mkdir', '/fs/rename', '/fs/delete', '/fs/copy', '/fs/move'])
        self.assertEqual(actions[1][1], {'from': '/data/a', 'to': '/data/b'})

    def test_upload_streams_with_size_and_overwrite(self):
        uploads.clear()
        self.proxy.upload('/data', 'x.elf', [b'abc', b'def'], length=6, overwrite=True)
        path, body = uploads[0]
        self.assertEqual(path, '/data/x.elf')
        self.assertEqual(body, b'abcdef')
        self.assertEqual(actions[-1][1].get('overwrite'), '1')

    def test_path_guard(self):
        for bad in ('relative', '/data/../etc/passwd', '/etc/passwd', '/data/./x'):
            with self.assertRaises(ValueError):
                _check_path(bad)
        self.assertEqual(_check_path('/data'), '/data')
        self.assertEqual(_check_path('/mnt/usb0/x'), '/mnt/usb0/x')

    def test_upload_rejects_bad_filename(self):
        with self.assertRaises(ValueError):
            self.proxy.upload('/data', '../x', [b''], length=0)

    def test_unreachable_is_service_error(self):
        proxy = FileProxy('127.0.0.0/8', host='127.0.0.1', port=1, timeout=1)
        with self.assertRaises(FileServiceError):
            proxy.volumes()
        self.assertFalse(proxy.info()['reachable'])

    def test_configure_rejects_foreign_subnet(self):
        with self.assertRaises(ValueError):
            self.proxy.configure('198.51.100.7')

    def test_fallback_port_probe_and_port_switch(self):
        # usbnet answers on the native IP:9190 without an adapter: a dead primary
        # port must fall back to FALLBACK_PORT. The detected port lives in its own
        # attribute: the configured port never changes, so a later re-probe (or a
        # configure() to another host) tries the configured port again.
        proxy = FileProxy('127.0.0.0/8', host='127.0.0.1', port=1, timeout=2)
        proxy.FALLBACK_PORT = self.server.server_address[1]   # instance override; 9190 needs root here
        self.assertEqual(proxy.volumes()['volumes'][0]['path'], '/data')
        self.assertEqual(proxy.port, 1, 'the configured port must not be overwritten')
        self.assertEqual(proxy._detected_port, self.server.server_address[1])
        self.assertEqual(proxy.base(), f'http://127.0.0.1:{self.server.server_address[1]}')
        self.assertTrue(proxy.info()['reachable'])
        # configure() resets the detection: aimed at a dead host nothing is
        # re-detected, so the reset is observable (connections refused fast).
        proxy.configure('127.0.0.2')
        self.assertIsNone(proxy._detected_port)
        self.assertEqual(proxy.port, 1)
        self.assertEqual(proxy.base(), 'http://127.0.0.2:1')

    def test_no_file_service_message_names_both_http_ports(self):
        proxy = FileProxy('127.0.0.0/8', host='127.0.0.1', port=1, timeout=1, ftp_port=2)
        proxy.FALLBACK_PORT = 3
        with self.assertRaises(FileServiceError) as ctx:
            proxy.volumes()
        self.assertIn('1 / 3', str(ctx.exception))

    def test_read_bytes_and_client_param_and_bytes_size_normalization(self):
        self.assertEqual(self.proxy.read_bytes('/data/a.elf', limit=64), b'ELF-DATA')
        with self.assertRaises(FileServiceError):
            self.proxy.read_bytes('/data/a.elf', limit=2)
        actions.clear()
        self.proxy.upload('/data', 'y.elf', [b'hi'], length=2)
        self.assertEqual(actions[-1][1].get('client'), 'ps5manage')
        size_info = self.proxy.folder_size('/data')
        self.assertEqual(size_info['size'], 999)
        self.assertEqual(size_info['bytes'], 999)



class ReadOnlyRootTests(unittest.TestCase):
    """[ps5] backup_roots widen list / stream only; every write keeps the volume whitelist."""

    ROOT = '/user/av_contents'

    def setUp(self):
        self.proxy = FileProxy('192.0.2.0/24', host='192.0.2.5', read_roots=(self.ROOT,))
        self.calls = []
        self.proxy._call = lambda name, *args, **kwargs: self.calls.append((name,) + args) or {'entries': []}

    def test_list_and_stream_accept_the_root_and_below(self):
        for path in (self.ROOT, self.ROOT + '/photo', self.ROOT + '/photo/a.jpg'):
            self.proxy.list(path)
            self.proxy.stream(path)
        self.assertEqual(len(self.calls), 6)

    def test_neighbours_and_tricks_stay_refused(self):
        for path in ('/user/av_contents2', '/user', '/user/av_contents/../home', '/user/./av_contents'):
            with self.subTest(path=path), self.assertRaises(ValueError):
                self.proxy.list(path)
        self.assertEqual(self.calls, [])

    def test_every_write_ignores_the_read_only_root(self):
        inside = self.ROOT + '/photo'
        writes = {
            'mkdir': lambda: self.proxy.mkdir(inside),
            'rename from': lambda: self.proxy.rename(inside, '/data/x'),
            'rename to': lambda: self.proxy.rename('/data/x', inside),
            'delete': lambda: self.proxy.delete(inside),
            'copy from': lambda: self.proxy.copy(inside, '/data/x'),
            'move from': lambda: self.proxy.copy(inside, '/data/x', move=True),
            'copy to': lambda: self.proxy.copy('/data/x', inside),
            'upload': lambda: self.proxy.upload(inside, 'a.bin', iter([b'x']), 1),
            'folder size': lambda: self.proxy.folder_size(inside),
            'tar': lambda: self.proxy.stream_folder(inside),
            'bench': lambda: self.proxy.bench(inside),
            'file size': lambda: self.proxy.file_size(inside + '/a.jpg'),
        }
        for name, action in writes.items():
            with self.subTest(name=name), self.assertRaises(ValueError):
                action()
        self.assertEqual(self.calls, [])

    def test_without_roots_nothing_changes(self):
        proxy = FileProxy('192.0.2.0/24', host='192.0.2.5')
        with self.assertRaises(ValueError):
            proxy.list(self.ROOT)

    def test_settings_roots_are_cleaned_and_empty_by_default(self):
        from settings import Settings, clean_roots
        self.assertEqual(Settings(host_ip='1.2.3.4', subnet='1.2.3.0/24').backup_roots, ())
        self.assertEqual(clean_roots(['/user/av_contents/', '/', 'relative', '/a/../b', '/a//b', '/ok', '/ok']),
                         ['/user/av_contents', '/ok'])
        self.assertEqual(clean_roots('/a,/b'), ['/a', '/b'])
        self.assertEqual(clean_roots(None), [])

if __name__ == '__main__':
    unittest.main()
