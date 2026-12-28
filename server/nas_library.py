"""Game library on a NAS connection.

The NAS has no ShadowMount+ configuration, so this scanner walks the selected
path (bounded in depth and directory count) and recognises what can be played
or installed from a NAS:

* folders named after a title ID, or containing ``sce_sys`` + ``eboot.bin``;
* ShadowMount+ image files (``.ffpkg`` / ``.exfat`` / ``.ffpfs`` / ``.ffpfsc``);
* ``.pkg`` / ``.fpkg`` packages;
* RAR archives (single file or multi-volume ``.partNN.rar`` groups).

Folder sizes are computed on demand through the NAS listing API; covers come
from ``sce_sys/icon0.png`` and are cached in the data directory.
"""
import hashlib
import json
import logging
import posixpath
import re
import threading
import time
from pathlib import Path

import storage
from library import JPEG, MAX_ICON, PNG, LibraryError, image_type, platform
from nas import NasError, clean_path, folder_size
from titles import extract_id

SCAN_TTL = 60
MAX_DEPTH = 3
MAX_DIRS = 600
MAX_GAMES = 800
MAX_FOLDER_ENTRIES = 20000
MAX_ICONS = 500
ICON_EVICT_EVERY = 16
PART = re.compile(r'^(?P<base>.+)\.part(?P<num>\d{1,3})\.rar$', re.I)
RAR = re.compile(r'^(?P<base>.+)\.rar$', re.I)
OLD_RAR = re.compile(r'^.+\.(?:r\d{2}|s\d{2})$', re.I)
PKG_EXTS = ('.pkg', '.fpkg')


def _ignored(name):
    return (not name or name.startswith('.') or name == '__MACOSX'
            or '/' in name or '\\' in name or any(ord(c) < 32 for c in name))


def _rar_group(name):
    match = PART.match(name) or RAR.match(name)
    if match:
        return match.group('base'), match.group('base').casefold()
    if OLD_RAR.match(name):
        base = name.rsplit('.', 1)[0]
        return base, base.casefold()
    return '', ''


def _part_number(name):
    match = PART.match(name)
    return int(match.group('num')) if match else 0


def _is_pkg(name):
    return name.casefold().endswith(PKG_EXTS)


class NasLibrary:
    def __init__(self, store, client_factory, data_dir, titles=None, clock=time.time):
        self.store = store
        self.client_factory = client_factory
        self.titles = titles
        self.clock = clock
        self.data_dir = Path(data_dir)
        self.icon_dir = self.data_dir / 'library-nas-icons'
        self.size_path = self.data_dir / 'library-nas-sizes.json'
        self.lock = threading.RLock()
        self.size_lock = threading.Lock()
        self.last = {}          # 'nas_id:root' -> (time, result)
        self.sizes = self._load_sizes()
        self._icon_sems = {}
        self._icon_writes = 0

    def _icon_sem(self, nas_id):
        with self.lock:
            sem = self._icon_sems.get(nas_id)
            if sem is None:
                sem = threading.Semaphore(3)
                self._icon_sems[nas_id] = sem
            return sem

    # ---- caches ----
    def _load_sizes(self):
        try:
            data = json.loads(self.size_path.read_text(encoding='utf-8'))
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def _save_sizes(self, snapshot=None):
        if snapshot is None:
            with self.lock:
                snapshot = dict(self.sizes)
        try:
            self.data_dir.mkdir(parents=True, exist_ok=True)
            storage.atomic_write_json(self.size_path, snapshot, mode=0o600,
                                      ensure_ascii=False, fsync=False)
        except OSError as exc:
            logging.warning('nas library: cannot write %s: %s', self.size_path, exc)

    def forget(self, nas_id=None):
        with self.lock:
            if nas_id is None:
                self.last = {}
            else:
                self.last = {key: value for key, value in self.last.items()
                             if not key.startswith(f'{nas_id}:')}

    # ---- scanning ----
    def _config(self, nas_id):
        try:
            config = self.store.get(nas_id)
        except NasError as exc:
            raise LibraryError('没有这个 NAS 连接') from exc
        return config

    def _game(self, kind, path, name, title, size, mtime, context, fmt='', parts=1, root=''):
        return {
            'title': title or '', 'name': name or title or posixpath.basename(path),
            'folder': posixpath.basename(path.rstrip('/')),
            'path': path, 'volume': '', 'volume_label': context['name'],
            'scan_root': root, 'kind': kind, 'format': fmt,
            'platform': platform(title or ''), 'mtime': int(mtime or 0),
            'size': int(size) if isinstance(size, (int, float)) and size >= 0 else None,
            'source': 'nas', 'nas_id': context['nas_id'], 'parts': int(parts or 1),
        }

    def _folder_game(self, path, name, mtime, context, root):
        title = extract_id(name) or ''
        return self._game('folder', path, name, title, None, mtime, context, root=root)

    def _walk(self, client, nas_id, nas_name, root, depth):
        context = {'nas_id': nas_id, 'name': nas_name}
        games, errors = [], []
        seen = set()
        queue = [(root, 0, 0)]
        scanned = 0
        truncated = False

        def add(game):
            nonlocal truncated
            if game['path'] in seen:
                return
            if len(games) >= MAX_GAMES:
                truncated = True
                return
            seen.add(game['path'])
            games.append(game)

        while queue:
            current, level, mtime = queue.pop(0)
            if scanned >= MAX_DIRS:
                truncated = True
                break
            scanned += 1
            try:
                raw = client.list(current)
            except NasError as exc:
                if current == root:
                    raise LibraryError(f'无法读取 NAS 路径 {root}：{exc}') from exc
                errors.append(f'{current}：{str(exc)[:160]}')
                continue
            entries = []
            for item in raw:
                if not isinstance(item, dict):
                    continue
                name = item.get('name')
                if _ignored(name):
                    continue
                path = item.get('path') or (posixpath.join(current, name) if current != '/' else '/' + name)
                entries.append((name, path, bool(item.get('dir')), item))

            # A folder we descended into may itself be a game folder (arbitrary name
            # with sce_sys + eboot.bin). Folder names with a title ID are already
            # claimed by their parent and never queued.
            if current != '/':
                has_sce = any(entry[2] and entry[0].casefold() == 'sce_sys' for entry in entries)
                has_eboot = any(not entry[2] and entry[0].casefold() == 'eboot.bin' for entry in entries)
                base_name = posixpath.basename(current.rstrip('/')) or '/'
                title = extract_id(base_name) or ''
                if has_sce and (has_eboot or title):
                    add(self._folder_game(current, base_name, mtime, context, root))
                    continue
                if title:
                    add(self._folder_game(current, base_name, mtime, context, root))
                    continue

            archives = {}
            for name, path, is_dir, item in entries:
                if is_dir:
                    if name.casefold() == 'sce_sys':
                        continue
                    child_title = extract_id(name) or ''
                    if child_title:
                        add(self._folder_game(path, name, item.get('mtime') or 0, context, root))
                    elif level < depth:
                        queue.append((path, level + 1, item.get('mtime') or 0))
                    continue
                if _is_pkg(name):
                    ext = name.rsplit('.', 1)[-1].lower() if '.' in name else 'pkg'
                    title = extract_id(name) or ''
                    add(self._game('package', path, name, title, item.get('size'),
                                   item.get('mtime') or 0, context, fmt=ext, root=root))
                    continue
                kind = image_type(name)
                if kind:
                    title = extract_id(name) or ''
                    add(self._game('image', path, name, title, item.get('size'),
                                   item.get('mtime') or 0, context, fmt=kind, root=root))
                    continue
                base, group = _rar_group(name)
                if group:
                    archives.setdefault(group, {'base': base, 'entries': []})['entries'].append(item)
            for group in archives.values():
                volumes = sorted(group['entries'],
                                 key=lambda entry: (_part_number(entry.get('name') or ''),
                                                    (entry.get('name') or '').lower()))
                if not volumes:
                    continue
                first = volumes[0]
                path = first.get('path') or posixpath.join(current, first.get('name') or '')
                size = sum(int(entry.get('size') or 0) for entry in volumes)
                title = extract_id(group['base']) or extract_id(first.get('name') or '') or ''
                add(self._game('archive', path, group['base'], title,
                               size if size > 0 else None,
                               max((int(entry.get('mtime') or 0) for entry in volumes), default=0),
                               context, fmt='rar', parts=len(volumes), root=root))
        return games, errors, truncated

    def _names(self, games):
        if self.titles is None or not games:
            return
        try:
            # Only ids: looking up folders would ask the console for param files and
            # make the NAS library depend on the PS5 being reachable.
            found = self.titles.lookup(ids=[game['title'] for game in games if game.get('title')])
        except Exception as exc:      # names are a nicety; the list must still show
            logging.info('nas library: title lookup failed: %s', exc)
            return
        titles = found.get('titles') or {}
        for game in games:
            entry = titles.get(game.get('title')) if game.get('title') else None
            if entry and entry.get('name'):
                game['name'] = entry['name']

    def scan(self, nas_id, root='', refresh=False, depth=MAX_DEPTH):
        config = self._config(nas_id)
        root = clean_path(root or '/')
        key = f'{nas_id}:{root}'
        now = self.clock()
        with self.lock:
            cached = self.last.get(key)
            if not refresh and cached and now - cached[0] < SCAN_TTL:
                return {**cached[1], 'cached': True}
        try:
            info = None
            client = self.client_factory(config)
            try:
                try:
                    info = client.stat(root)
                except NasError:
                    info = None      # let list(root) report a missing path; SMB share roots may not stat
                if info is not None and not info.get('dir'):
                    raise LibraryError('NAS 游戏库路径不是文件夹')
                games, errors, truncated = self._walk(
                    client, nas_id, config.get('name') or nas_id, root, depth)
            finally:
                client.close()
        except NasError as exc:
            raise LibraryError(f'无法读取 NAS 游戏库：{exc}') from exc
        self._names(games)
        result = {
            'source': 'nas', 'nas_id': nas_id, 'nas_name': config.get('name') or nas_id,
            'root': root, 'host': '', 'games': games, 'errors': errors, 'scanned': now,
            'truncated': truncated,
            'scan_paths': [{'path': root, 'volume': '', 'volume_label': config.get('name') or nas_id,
                            'exists': True, 'games': len(games)}],
            'scan_config': {'source': 'nas', 'file': '', 'depth': depth, 'skipped': []},
            'volumes': [], 'cached': False,
        }
        with self.lock:
            self.last[key] = (now, result)
        return result

    def _find_game(self, nas_id, path):
        path = clean_path(path)
        with self.lock:
            cached = [value[1] for key, value in self.last.items()
                      if key.startswith(f'{nas_id}:')]
        for result in cached:
            for game in result.get('games') or []:
                if game.get('path') == path:
                    return game
        result = self.scan(nas_id, '/')
        for game in result.get('games') or []:
            if game.get('path') == path:
                return game
        raise LibraryError('NAS 游戏库里没有这个游戏，请刷新后重试')

    def size(self, nas_id, path):
        game = self._find_game(nas_id, path)
        if game.get('kind') != 'folder':
            size = game.get('size')
            return {'path': game['path'], 'size': int(size or 0),
                    'files': int(game.get('parts') or 1), 'cached': size is not None}
        key = f'{nas_id}:{game["path"]}'
        with self.lock:
            cached = self.sizes.get(key)
        if cached and cached.get('mtime') == game.get('mtime'):
            return {'path': game['path'], 'size': int(cached.get('size') or 0),
                    'files': cached.get('files'), 'cached': True}
        if not self.size_lock.acquire(timeout=1):
            raise LibraryError('正在计算另一个游戏的大小，请稍候')
        try:
            config = self._config(nas_id)
            client = self.client_factory(config)
            try:
                result = folder_size(client, game['path'], max_entries=MAX_FOLDER_ENTRIES)
            finally:
                client.close()
        finally:
            self.size_lock.release()
        size = int(result.get('size') or 0)
        with self.lock:
            self.sizes[key] = {'mtime': game.get('mtime') or 0, 'size': size,
                               'files': result.get('files')}
            snapshot = dict(self.sizes)
        self._save_sizes(snapshot)
        return {'path': game['path'], 'size': size, 'files': result.get('files'), 'cached': False}

    def _read_cover(self, config, path):
        client = self.client_factory(config)
        try:
            reader = client.open(path)
            try:
                data = reader.read(MAX_ICON + 1)
                while len(data) <= MAX_ICON:
                    more = reader.read(MAX_ICON + 1 - len(data))
                    if not more:
                        break
                    data += more
            finally:
                try:
                    reader.close()
                except Exception:
                    pass
        except NasError as exc:
            if exc.status == 404:
                return None
            raise
        finally:
            client.close()
        if len(data) > MAX_ICON:
            raise LibraryError('封面超过 2 MiB')
        if not data.startswith((PNG, JPEG)):
            raise LibraryError('封面不是 PNG 或 JPEG')
        return data

    def icon(self, nas_id, path):
        game = self._find_game(nas_id, path)
        if game.get('kind') != 'folder':
            raise LibraryError('这个游戏没有封面')
        key = hashlib.sha256(f'{nas_id}\0{game["path"]}\0{game.get("mtime") or 0}'
                             .encode()).hexdigest()[:32]
        for suffix, ctype in (('.png', 'image/png'), ('.jpg', 'image/jpeg')):
            try:
                return (self.icon_dir / f'{key}{suffix}').read_bytes(), f'"{key}"', ctype
            except OSError:
                pass
        config = self._config(nas_id)
        cover = posixpath.join(game['path'], 'sce_sys', 'icon0.png')
        with self._icon_sem(nas_id):
            for suffix, ctype in (('.png', 'image/png'), ('.jpg', 'image/jpeg')):
                try:
                    return (self.icon_dir / f'{key}{suffix}').read_bytes(), f'"{key}"', ctype
                except OSError:
                    pass
            try:
                data = self._read_cover(config, cover)
            except NasError:
                data = None
        if data is None:
            raise LibraryError('这个游戏没有封面')
        suffix, ctype = ('.png', 'image/png') if data.startswith(PNG) else ('.jpg', 'image/jpeg')
        try:
            self.icon_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            cached = self.icon_dir / f'{key}{suffix}'
            storage.atomic_write_bytes(cached, data, mode=0o600, fsync=False)
            with self.lock:
                self._icon_writes += 1
                should_evict = self._icon_writes % ICON_EVICT_EVERY == 0
            if should_evict:
                icons = sorted([*self.icon_dir.glob('*.png'), *self.icon_dir.glob('*.jpg')],
                               key=lambda item: item.stat().st_mtime)
                for old in icons[:max(0, len(icons) - MAX_ICONS)]:
                    old.unlink(missing_ok=True)
        except OSError as exc:
            logging.warning('nas library: cannot cache icon: %s', exc)
        return data, f'"{key}"', ctype
