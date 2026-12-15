"""NAS game library scanning, covers and on-demand sizes."""
import io
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'server'))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from library import LibraryError  # noqa: E402
from nas import NasError  # noqa: E402
from nas_library import NasLibrary  # noqa: E402

PNG = b'\x89PNG\r\n\x1a\n' + b'icon'

TREE = {
    '/': None,
    '/games': None,
    '/games/PPSA00001': None,
    '/games/PPSA00001/sce_sys': None,
    '/games/PPSA00001/sce_sys/icon0.png': PNG,
    '/games/My Game': None,
    '/games/My Game/eboot.bin': b'EBOOT',
    '/games/My Game/sce_sys': None,
    '/games/My Game/sce_sys/param.json': b'{}',
    '/games/PPSA00002.ffpfsc': b'x' * 10,
    '/games/CUSA00003.pkg': b'p' * 20,
    '/games/Old Game.part02.rar': b'22',
    '/games/Old Game.part01.rar': b'111',
    '/games/notes.txt': b'n',
    '/games/._PPSA00001': b'mac',
    '/nested': None,
    '/nested/level1': None,
    '/nested/level1/level2': None,
    '/nested/level1/level2/level3': None,
    '/nested/level1/level2/level3/deep.pkg': b'deep',
}


class FakeClient:
    def __init__(self, tree):
        self.tree = tree
        self.lists = []

    def list(self, path):
        self.lists.append(path)
        if path not in self.tree:
            raise NasError('NAS 上找不到这个路径', status=404)
        prefix = path.rstrip('/') + '/'
        return [{'name': key[len(prefix):], 'path': key, 'dir': value is None,
                 'size': 0 if value is None else len(value), 'mtime': 10}
                for key, value in self.tree.items()
                if key.startswith(prefix) and '/' not in key[len(prefix):] and key != path]

    def stat(self, path):
        if path not in self.tree:
            raise NasError('NAS 上找不到这个路径', status=404)
        value = self.tree[path]
        return {'dir': value is None, 'size': 0 if value is None else len(value), 'mtime': 10}

    def open(self, path):
        if path not in self.tree:
            raise NasError('NAS 上找不到这个路径', status=404)
        return io.BytesIO(self.tree[path])

    def close(self):
        pass


class FakeStore:
    def get(self, ident):
        if ident != 'nas1':
            raise NasError('没有这个 NAS 连接', status=404)
        return {'id': 'nas1', 'name': '家里 NAS', 'protocol': 'webdav', 'host': '192.0.2.9',
                'port': 5005, 'path': '/'}


class FakeTitles:
    def lookup(self, ids=(), folders=()):
        return {'titles': {'PPSA00001': {'name': '内置游戏'}}}


class NasLibraryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.client = FakeClient(TREE)
        self.library = NasLibrary(FakeStore(), lambda config: self.client, self.tmp.name,
                                  titles=FakeTitles(), clock=lambda: 1000.0)

    def test_scan_recognises_games_and_respects_depth(self):
        result = self.library.scan('nas1', '/games')
        by_path = {game['path']: game for game in result['games']}
        self.assertEqual(sorted(by_path), [
            '/games/CUSA00003.pkg', '/games/My Game', '/games/Old Game.part01.rar',
            '/games/PPSA00001', '/games/PPSA00002.ffpfsc'])
        folder = by_path['/games/PPSA00001']
        self.assertEqual((folder['kind'], folder['title'], folder['size'], folder['platform']),
                         ('folder', 'PPSA00001', None, 'PS5'))
        generic = by_path['/games/My Game']
        self.assertEqual((generic['kind'], generic['title'], generic['platform']), ('folder', '', ''))
        self.assertEqual(generic['name'], 'My Game')
        self.assertEqual(by_path['/games/PPSA00002.ffpfsc']['kind'], 'image')
        self.assertEqual(by_path['/games/CUSA00003.pkg']['kind'], 'package')
        archive = by_path['/games/Old Game.part01.rar']
        self.assertEqual((archive['kind'], archive['parts'], archive['size']),
                         ('archive', 2, 5))
        self.assertEqual(result['source'], 'nas')
        self.assertEqual(result['nas_name'], '家里 NAS')
        self.assertEqual(result['errors'], [])
        self.assertFalse(result['truncated'])

        # Depth bounds how many nested folders below the scan root are opened.
        deeper = self.library.scan('nas1', '/', refresh=True, depth=2)
        self.assertNotIn('/nested/level1/level2/level3/deep.pkg',
                         [game['path'] for game in deeper['games']])
        shallow = self.library.scan('nas1', '/', refresh=True, depth=3)
        self.assertNotIn('/nested/level1/level2/level3/deep.pkg',
                         [game['path'] for game in shallow['games']])
        full = self.library.scan('nas1', '/', refresh=True, depth=4)
        self.assertIn('/nested/level1/level2/level3/deep.pkg',
                      [game['path'] for game in full['games']])

    def test_scanning_a_game_folder_itself_lists_that_game(self):
        result = self.library.scan('nas1', '/games/PPSA00001')
        self.assertEqual([game['path'] for game in result['games']], ['/games/PPSA00001'])
        self.assertEqual(result['games'][0]['title'], 'PPSA00001')

    def test_scan_caches_until_refreshed(self):
        first = self.library.scan('nas1', '/games')
        self.assertFalse(first['cached'])
        second = self.library.scan('nas1', '/games')
        self.assertTrue(second['cached'])
        third = self.library.scan('nas1', '/games', refresh=True)
        self.assertFalse(third['cached'])

    def test_icon_and_size_are_on_demand(self):
        self.library.scan('nas1', '/games')
        data, etag, ctype = self.library.icon('nas1', '/games/PPSA00001')
        self.assertEqual(data, PNG)
        self.assertEqual(ctype, 'image/png')
        self.assertTrue(etag)
        with self.assertRaises(LibraryError):
            self.library.icon('nas1', '/games/My Game')
        with self.assertRaises(LibraryError):
            self.library.icon('nas1', '/games/PPSA00002.ffpfsc')

        result = self.library.size('nas1', '/games/My Game')
        self.assertEqual((result['size'], result['files']), (7, 2))
        package = self.library.size('nas1', '/games/CUSA00003.pkg')
        self.assertEqual(package['size'], 20)
        archive = self.library.size('nas1', '/games/Old Game.part01.rar')
        self.assertEqual((archive['size'], archive['files']), (5, 2))

    def test_empty_or_missing_paths_fail_cleanly(self):
        with self.assertRaises(LibraryError):
            self.library.scan('nas1', '/missing')
        with self.assertRaises(LibraryError):
            self.library.scan('nope', '/')
        result = self.library.scan('nas1', '/games')
        self.assertEqual(result['games'][0]['nas_id'], 'nas1')


if __name__ == '__main__':
    unittest.main()
