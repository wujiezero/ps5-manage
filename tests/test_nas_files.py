"""NAS file management: bounded copy/move/remove helpers and their HTTP routes."""
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'server'))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from api_console import ConsoleAPI  # noqa: E402
from nas import NasError, check_file_name, copy_path, folder_size, make_dir, move_path, remove_path  # noqa: E402
from settings import Settings  # noqa: E402
from test_console_api import StubHandler, json_body  # noqa: E402


class TreeClient:
    """In-memory WebDAV/SMB/FTP client: values are None (folder) or bytes."""

    def __init__(self, tree):
        self.tree = tree

    def list(self, path):
        prefix = path.rstrip('/') + '/'
        return [{'name': key[len(prefix):], 'path': key, 'dir': value is None,
                 'size': 0 if value is None else len(value), 'mtime': 0}
                for key, value in self.tree.items()
                if key.startswith(prefix) and '/' not in key[len(prefix):] and key != path]

    def stat(self, path):
        if path not in self.tree:
            raise NasError('NAS 上找不到这个路径', status=404)
        value = self.tree[path]
        return {'dir': value is None, 'size': 0 if value is None else len(value), 'mtime': 0}

    def open(self, path):
        return io.BytesIO(self.tree[path])

    def mkdir(self, path):
        if path in self.tree:
            raise NasError('exists', status=409)
        self.tree[path] = None

    def write(self, path, chunks, size):
        data = b''.join(chunks)
        if len(data) != size:
            raise NasError('大小不符')
        self.tree[path] = data

    def rename(self, source, target):
        self.tree[target] = self.tree.pop(source)

    def delete(self, path):
        if path not in self.tree or self.tree[path] is None:
            raise NasError('NAS 上找不到这个路径', status=404)
        self.tree.pop(path)

    def rmdir(self, path):
        prefix = path.rstrip('/') + '/'
        if any(key.startswith(prefix) for key in self.tree):
            raise NasError('folder not empty')
        if path not in self.tree or self.tree[path] is not None:
            raise NasError('NAS 上找不到这个路径', status=404)
        self.tree.pop(path)

    def close(self):
        pass


TREE = {
    '/': None,
    '/games': None,
    '/games/a.bin': b'1234',
    '/games/sub': None,
    '/games/sub/b.bin': b'abcdef',
}


class HelperTests(unittest.TestCase):
    def test_make_move_copy_remove(self):
        tree = dict(TREE)
        client = TreeClient(tree)
        make_dir(client, '/new')
        self.assertIsNone(tree['/new'])
        with self.assertRaises(NasError) as ctx:
            make_dir(client, '/new')
        self.assertEqual(ctx.exception.status, 409)
        with self.assertRaises(ValueError):
            make_dir(client, '/')
        with self.assertRaises(ValueError):
            check_file_name('../x')
        with self.assertRaises(ValueError):
            check_file_name('a/b')
        self.assertEqual(check_file_name('金手指.zip'), '金手指.zip')

        move_path(client, '/games/a.bin', '/games/renamed.bin')
        self.assertEqual(tree['/games/renamed.bin'], b'1234')
        self.assertNotIn('/games/a.bin', tree)
        with self.assertRaises(ValueError):
            move_path(client, '/games', '/games/sub/x')
        with self.assertRaises(NasError) as ctx:
            move_path(client, '/games/renamed.bin', '/games/sub/b.bin')
        self.assertEqual(ctx.exception.status, 409)

        copy_path(client, '/games', '/copy')
        self.assertEqual(tree['/copy/renamed.bin'], b'1234')
        self.assertEqual(tree['/copy/sub/b.bin'], b'abcdef')
        self.assertFalse([path for path in tree if path.endswith('.part')])
        with self.assertRaises(NasError) as ctx:
            copy_path(client, '/games', '/copy')
        self.assertEqual(ctx.exception.status, 409)

        self.assertEqual(folder_size(client, '/games'),
                         {'path': '/games', 'size': 10, 'files': 2, 'folders': 1})
        remove_path(client, '/copy')
        self.assertFalse([path for path in tree if path.startswith('/copy')])
        with self.assertRaises(ValueError):
            remove_path(client, '/')


class RouteTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        settings = Settings.from_mapping({'network': {'host_ip': '127.0.0.1', 'subnet': '127.0.0.0/8'},
                                          'paths': {'data': self.tmp.name}})
        settings.file_manager = True
        settings.max_file_upload = 1 << 20
        self.api = ConsoleAPI(settings, lambda: {'items': []})
        self.nas_id = self.api.nas.save({'protocol': 'webdav', 'host': '192.0.2.9',
                                         'path': '/'})['id']
        self.tree = dict(TREE)
        self.client = TreeClient(self.tree)
        patcher = mock.patch('api_console.client_for', side_effect=lambda *args, **kwargs: self.client)
        self.addCleanup(patcher.stop)
        patcher.start()

    def post(self, route, payload):
        body, headers = json_body(payload)
        handler = StubHandler(route, body, headers)
        self.assertTrue(self.api.handle_post(handler, route))
        return handler

    def test_file_operations(self):
        handler = self.post('/api/nas/mkdir', {'id': self.nas_id, 'path': '/new'})
        self.assertEqual(handler.status, 200)
        self.assertIsNone(self.tree['/new'])

        handler = self.post('/api/nas/move', {'id': self.nas_id, 'from': '/games/a.bin', 'to': '/new/a.bin'})
        self.assertEqual(handler.status, 200)
        self.assertEqual(self.tree['/new/a.bin'], b'1234')

        handler = self.post('/api/nas/copy', {'id': self.nas_id, 'from': '/games', 'to': '/games-copy'})
        self.assertEqual(handler.status, 200)
        self.assertEqual(self.tree['/games-copy/sub/b.bin'], b'abcdef')

        handler = self.post('/api/nas/copy', {'id': self.nas_id, 'from': '/games', 'to': '/games-copy'})
        self.assertEqual(handler.status, 409)
        self.assertEqual(handler.payload.get('code'), 'exists')

        handler = self.post('/api/nas/remove', {'id': self.nas_id, 'path': '/games-copy'})
        self.assertEqual(handler.status, 200)
        self.assertFalse([path for path in self.tree if path.startswith('/games-copy')])

    def test_folder_size_and_download(self):
        handler = StubHandler(f'/api/nas/size?id={self.nas_id}&path=/games')
        self.assertTrue(self.api.handle_get(handler))
        self.assertEqual(handler.status, 200)
        self.assertEqual(handler.payload['size'], 10)
        self.assertEqual(handler.payload['files'], 2)

        handler = StubHandler(f'/api/nas/download?id={self.nas_id}&path=/games/sub/b.bin')
        self.assertTrue(self.api.handle_get(handler))
        self.assertEqual(handler.status, 200)
        self.assertEqual(handler.stream.getvalue(), b'abcdef')
        self.assertIn('attachment', handler.sent_headers['content-disposition'])
        self.assertEqual(handler.sent_headers['content-length'], '6')

        handler = StubHandler(f'/api/nas/download?id={self.nas_id}&path=/games')
        self.assertTrue(self.api.handle_get(handler))
        self.assertEqual(handler.status, 400)

    def test_upload_streams_without_overwriting_unless_asked(self):
        headers = {'X-Filename': 'a%20b.bin', 'Content-Length': '4'}
        handler = StubHandler(f'/api/nas/upload?id={self.nas_id}&path=/new&overwrite=false',
                              b'DATA', headers)
        self.assertTrue(self.api.handle_post(handler, '/api/nas/upload'))
        self.assertEqual(handler.status, 200)
        self.assertEqual(self.tree['/new/a b.bin'], b'DATA')

        handler = StubHandler(f'/api/nas/upload?id={self.nas_id}&path=/new&overwrite=false',
                              b'NEW!', {'X-Filename': 'a%20b.bin', 'Content-Length': '4'})
        self.assertTrue(self.api.handle_post(handler, '/api/nas/upload'))
        self.assertEqual(handler.status, 409)
        self.assertEqual(self.tree['/new/a b.bin'], b'DATA')

        handler = StubHandler(f'/api/nas/upload?id={self.nas_id}&path=/new&overwrite=true',
                              b'NEW!', {'X-Filename': 'a%20b.bin', 'Content-Length': '4'})
        self.assertTrue(self.api.handle_post(handler, '/api/nas/upload'))
        self.assertEqual(handler.status, 200)
        self.assertEqual(self.tree['/new/a b.bin'], b'NEW!')

        handler = StubHandler(f'/api/nas/upload?id={self.nas_id}&path=/new',
                              b'x', {'X-Filename': '..%2Fescape', 'Content-Length': '1'})
        self.assertTrue(self.api.handle_post(handler, '/api/nas/upload'))
        self.assertEqual(handler.status, 400)

    def test_nas_overview_does_not_expose_passwords(self):
        handler = StubHandler('/api/nas')
        with mock.patch.object(self.api, '_queue_unchecked_nas_probes') as probes:
            self.api.handle_get(handler)
        self.assertEqual(handler.status, 200)
        body = json.dumps(handler.payload)
        self.assertNotIn('"password"', body)
        probes.assert_called_once()


if __name__ == '__main__':
    unittest.main()
