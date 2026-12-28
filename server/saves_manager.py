"""PS5/PS4 save data manager with NAS backup, rolling versions, and safe restore.

Inspired by phantomptr/ps5upload's save backup system:
- Lists all PS5 (/user/home/<uid>/savedata_prospero/<TITLE>) and PS4
  (/user/home/<uid>/savedata/<TITLE>) saves via tom-ps5-usbnet /mgmt/saves
  with automatic FTP fallback (zftpd 2120 / ftpsrv 2121 / etaHEN FTP 1337).
- Backs up one or many saves as noted ZIP archives onto any connected writable
  NAS path, supporting by-game or by-user directory layouts and rolling version
  retention (keep N newest backups per game/user).
- Restores a NAS backup back to the console, automatically making a
  *_beforerestore.zip safety snapshot of the existing console save first.
- Also supports inspecting save files, downloading a ZIP to the browser,
  copying saves between local PS5 users, and deleting saves.
"""
import collections
import ftplib
import json
import logging
import os
import posixpath
import re
import shutil
import tempfile
import threading
import time
import uuid
import zipfile
from pathlib import Path

from ftp_files import listing as ftp_listing
from nas import NasError, atomic_json, clean_path, client_for, put_file
from save_auto import DEFAULT_AUTO, normalize_auto_config
from usbnet import UsbnetError

CHUNK = 64 * 1024
MAX_SAVE_ZIP = 4 << 30          # 4 GiB safety cap per save archive
MAX_ZIP_MEMBERS = 20_000
DEFAULT_KEEP = 5
MAX_KEEP = 50
KEEP_JOBS = 30
FTP_FALLBACK_PORTS = (2120, 2121, 1337)

_HEX8 = re.compile(r'^[0-9a-f]{8}\Z')
_TITLE = re.compile(r'^[A-Z]{4}\d{5}\Z')
_SAVE_DIR = re.compile(r'^/user/home/([0-9a-f]{8})/(savedata_prospero|savedata)/([A-Z]{4}\d{5})\Z')
_BACKUP_NAME = re.compile(
    r'^(?P<title>[A-Z]{4}\d{5})(?:_(?P<user>[0-9a-f]{8}))?_(?P<stamp>\d{8}-\d{6})(?P<tag>_beforerestore)?\.zip\Z',
    re.I,
)


class SaveError(ValueError):
    """User-fixable save management error."""


class _NoSaveData(SaveError):
    """The target save directory does not exist or contains no files yet."""


def parse_save_path(path):
    """Validate and split a PS5/PS4 save directory path."""
    if not isinstance(path, str):
        raise SaveError('存档路径无效')
    clean = path.rstrip('/')
    match = _SAVE_DIR.fullmatch(clean)
    if not match:
        raise SaveError('存档路径必须在 /user/home/<用户ID>/savedata(_prospero)/<游戏编号> 下')
    user_id, root_name, title_id = match.groups()
    if title_id.startswith('NPXS'):
        raise SaveError('系统应用数据不支持存档管理')
    return {
        'path': clean,
        'user_id': user_id,
        'root_name': root_name,
        'kind': 'ps5' if root_name == 'savedata_prospero' else 'ps4',
        'title_id': title_id,
    }


def _save_key(user_id, kind, title_id):
    return f'{user_id}:{kind}:{title_id}'


def _close_ftp(conn):
    if conn is None:
        return
    try:
        conn.quit()
    except Exception:
        try:
            conn.close()
        except Exception:
            pass


def _ftp_connect(host, ports, timeout=10):
    """Try candidate FTP ports on host and return `(conn, port)`."""
    last_exc = None
    for port in dict.fromkeys(int(p) for p in ports if p):
        conn = ftplib.FTP(timeout=timeout, encoding='utf-8')
        try:
            conn.connect(host, port, timeout=min(timeout, 4))
            conn.login()
            conn.voidcmd('TYPE I')
            if getattr(conn, 'sock', None) is not None:
                conn.sock.settimeout(timeout)
            return conn, port
        except (OSError, EOFError, ftplib.Error) as exc:
            last_exc = exc
            try:
                conn.close()
            except Exception:
                pass
    port_list = ' / '.join(str(p) for p in dict.fromkeys(int(p) for p in ports if p))
    raise SaveError(
        f'无法连接 PS5（{host}）的 FTP 服务（已尝试端口 {port_list}）：'
        f'读写 /user/home 存档需要在 PS5 上开启 FTP 服务（etaHEN 内置 FTP 1337、zftpd 2120 或 ftpsrv 2121）。'
        f'（{last_exc}）'
    )


def _ftp_entries(conn, path):
    items = []
    for name, facts in ftp_listing(conn, path):
        kind = (facts.get('type') or '').lower()
        if kind in ('cdir', 'pdir') or name in ('.', '..') or '/' in name or '\\' in name or '\x00' in name:
            continue
        is_dir = kind == 'dir'
        try:
            size = int(facts.get('size') or 0)
        except ValueError:
            size = 0
        items.append({
            'name': name,
            'path': posixpath.join(path, name),
            'dir': is_dir,
            'size': 0 if is_dir else size,
        })
    return items


def _ftp_walk(conn, root, max_depth=8):
    """Yield `(abs_path, rel_path, is_dir, size)` below root."""
    stack = [(root.rstrip('/'), '', 0)]
    while stack:
        current, rel, depth = stack.pop()
        if depth > max_depth:
            continue
        try:
            entries = _ftp_entries(conn, current)
        except ftplib.Error:
            continue
        for item in entries:
            child_rel = posixpath.join(rel, item['name']) if rel else item['name']
            yield item['path'], child_rel, item['dir'], item['size']
            if item['dir']:
                stack.append((item['path'], child_rel, depth + 1))


def _ftp_download_file(conn, remote_path, local_path, on_bytes=None, cancel=None):
    Path(local_path).parent.mkdir(parents=True, exist_ok=True)
    with open(local_path, 'wb') as out:
        def write_chunk(data):
            if cancel is not None and cancel.is_set():
                raise _Canceled()
            out.write(data)
            if on_bytes:
                on_bytes(len(data))
        conn.retrbinary('RETR ' + remote_path, write_chunk, blocksize=CHUNK)


def _ftp_mkdirs(conn, path):
    current = ''
    for part in [p for p in path.split('/') if p]:
        current += '/' + part
        try:
            conn.mkd(current)
        except ftplib.Error:
            pass


def _ftp_upload_file(conn, local_path, remote_path, on_bytes=None, cancel=None):
    _ftp_mkdirs(conn, posixpath.dirname(remote_path))
    with open(local_path, 'rb') as stream:
        if on_bytes is None and cancel is None:
            conn.storbinary('STOR ' + remote_path, stream, blocksize=CHUNK)
            return

        class _Meter:
            def read(self, size=CHUNK):
                if cancel is not None and cancel.is_set():
                    raise _Canceled()
                data = stream.read(size)
                if data and on_bytes:
                    on_bytes(len(data))
                return data

        conn.storbinary('STOR ' + remote_path, _Meter(), blocksize=CHUNK)


def _ftp_rmtree(conn, root):
    items = list(_ftp_walk(conn, root))
    for path, _rel, is_dir, _size in reversed(items):
        try:
            if is_dir:
                conn.rmd(path)
            else:
                conn.delete(path)
        except ftplib.Error:
            pass
    conn.rmd(root)


def _nas_mkdirs(client, path):
    current = ''
    for part in [p for p in path.split('/') if p]:
        current += '/' + part
        client.mkdir(current)


def _nas_read_to_file(client, remote_path, local_path, max_bytes=MAX_SAVE_ZIP, on_bytes=None, cancel=None):
    reader = client.open(remote_path)
    total = 0
    try:
        with open(local_path, 'wb') as out:
            while True:
                if cancel is not None and cancel.is_set():
                    raise _Canceled()
                chunk = reader.read(CHUNK)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    raise SaveError('存档备份超过大小上限')
                out.write(chunk)
                if on_bytes:
                    on_bytes(len(chunk))
    finally:
        reader.close()
    return total


def _file_chunks(path, on_bytes=None):
    with open(path, 'rb') as stream:
        while True:
            data = stream.read(CHUNK)
            if not data:
                break
            if on_bytes:
                on_bytes(len(data))
            yield data


def _extract_zip_strict(zip_path, target_dir):
    """Validate and unpack a save ZIP; return `(meta, extracted_files_rel, title_id)`."""
    try:
        zf = zipfile.ZipFile(zip_path, 'r')
    except (zipfile.BadZipFile, OSError) as exc:
        raise SaveError('所选文件不是有效的存档 ZIP 备份') from exc
    meta = {}
    with zf:
        if zf.comment:
            try:
                parsed = json.loads(zf.comment.decode('utf-8', errors='replace'))
                if isinstance(parsed, dict):
                    meta = parsed
            except ValueError:
                pass
        infos = zf.infolist()
        if not infos:
            raise SaveError('存档备份 ZIP 为空')
        if len(infos) > MAX_ZIP_MEMBERS:
            raise SaveError('存档备份包含的文件数量超过上限')

        # Detect whether all members sit under a single <TITLE_ID>/ prefix (ps5upload convention).
        file_infos = [i for i in infos if not i.is_dir()]
        if not file_infos:
            raise SaveError('存档备份里没有任何文件')

        top_dirs = set()
        cleaned = []
        total_unpacked = 0
        for info in file_infos:
            raw_name = info.filename.replace('\\', '/')
            if raw_name.startswith('/') or '\x00' in raw_name:
                raise SaveError(f'存档备份包含不安全路径：{info.filename[:80]}')
            parts = [p for p in raw_name.split('/') if p not in ('', '.')]
            if not parts or '..' in parts:
                raise SaveError(f'存档备份包含不安全路径：{info.filename[:80]}')
            # Skip symlinks encoded in unix external_attr.
            mode = (info.external_attr >> 16) & 0o170000
            if mode == 0o120000:
                raise SaveError(f'存档备份不允许包含符号链接：{info.filename[:80]}')
            total_unpacked += info.file_size
            if total_unpacked > MAX_SAVE_ZIP:
                raise SaveError('存档解压体积超过安全上限')
            top_dirs.add(parts[0])
            cleaned.append((info, parts))

        prefix_title = ''
        if len(top_dirs) == 1:
            only = next(iter(top_dirs)).upper()
            if _TITLE.fullmatch(only) and all(len(parts) > 1 for _, parts in cleaned):
                prefix_title = only

        title_id = str(meta.get('title_id') or prefix_title or '').upper()
        root = Path(target_dir).resolve()
        extracted = []
        actual_total = 0
        for info, parts in cleaned:
            rel_parts = parts[1:] if prefix_title else parts
            rel = '/'.join(rel_parts)
            dest = (root / rel).resolve()
            if not dest.is_relative_to(root):
                raise SaveError(f'存档备份路径越界：{info.filename[:80]}')
            dest.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info, 'r') as src, open(dest, 'wb') as out:
                while True:
                    chunk = src.read(CHUNK)
                    if not chunk:
                        break
                    actual_total += len(chunk)
                    if actual_total > MAX_SAVE_ZIP:
                        raise SaveError('存档解压体积超过安全上限')
                    out.write(chunk)
            extracted.append((rel, dest))
    return meta, extracted, title_id


class SavesManager:
    """Manage PS5/PS4 console saves, NAS backups (with rolling retention), and safe restores."""

    def __init__(self, usbnet, nas_store, data_dir, ftp_port=2120, titles=None,
                 client_factory=client_for, ftp_connector=_ftp_connect, clock=time.time):
        self.usbnet = usbnet
        self.nas_store = nas_store
        self.data_dir = Path(data_dir)
        self.ftp_port = int(ftp_port or 2120)
        self.titles = titles
        self.client_factory = client_factory
        self.ftp_connector = ftp_connector
        self.clock = clock
        self.config_path = self.data_dir / 'saves-config.json'
        self.state_path = self.data_dir / 'saves-state.json'
        self.lock = threading.RLock()
        self.jobs = collections.OrderedDict()
        self.cancels = {}
        self.queue = collections.deque()
        self.worker = None
        self._ftp_probe_cache = {}   # host -> (ts, port_or_none)

    # ---- persistent config & backup history ----
    def get_config(self):
        try:
            doc = json.loads(self.config_path.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            doc = {}
        if not isinstance(doc, dict):
            doc = {}
        keep = doc.get('keep', DEFAULT_KEEP)
        try:
            keep = max(1, min(MAX_KEEP, int(keep)))
        except (TypeError, ValueError):
            keep = DEFAULT_KEEP
        try:
            auto = normalize_auto_config(doc.get('auto'))
        except ValueError:
            auto = dict(DEFAULT_AUTO)
        return {
            'nas_id': str(doc.get('nas_id') or ''),
            'dest_path': str(doc.get('dest_path') or '/ps5-saves-backup'),
            'layout': doc.get('layout') if doc.get('layout') in ('by_game', 'by_user') else 'by_game',
            'keep': keep,
            'auto': auto,
        }

    def save_config(self, nas_id='', dest_path='/ps5-saves-backup', layout='by_game', keep=DEFAULT_KEEP,
                    auto=None):
        nas_id = str(nas_id or '').strip()
        if nas_id:
            self.nas_store.get(nas_id)
        dest_path = clean_path(dest_path or '/ps5-saves-backup')
        if layout not in ('by_game', 'by_user'):
            raise SaveError('备份目录结构只能是 by_game（按游戏）或 by_user（按用户）')
        try:
            keep = int(keep)
        except (TypeError, ValueError) as exc:
            raise SaveError('保留版本数必须是整数') from exc
        if not 1 <= keep <= MAX_KEEP:
            raise SaveError(f'保留版本数必须在 1–{MAX_KEEP} 之间')
        current = self.get_config()
        try:
            auto_cfg = normalize_auto_config(auto, current['auto']) if auto is not None else current['auto']
        except ValueError as exc:
            raise SaveError(str(exc)) from exc
        if auto_cfg['enabled']:
            if not nas_id:
                raise SaveError('启用自动备份前请先选择 NAS 连接')
            if not auto_cfg['on_game_close'] and auto_cfg['schedule'] == 'off':
                raise SaveError('启用自动备份时请至少选择「游戏退出后自动备份」或一种定时方式')
        config = {'nas_id': nas_id, 'dest_path': dest_path, 'layout': layout, 'keep': keep,
                  'auto': auto_cfg}
        with self.lock:
            atomic_json(self.config_path, config)
        return config

    def _read_state(self):
        try:
            doc = json.loads(self.state_path.read_text(encoding='utf-8'))
            records = doc.get('backups') if isinstance(doc, dict) else None
            return dict(records) if isinstance(records, dict) else {}
        except (OSError, ValueError):
            return {}

    def _record_backup(self, user_id, kind, title_id, nas_id, nas_name, nas_path, size):
        key = _save_key(user_id, kind, title_id)
        with self.lock:
            records = self._read_state()
            records[key] = {
                'at': self.clock(),
                'nas_id': nas_id,
                'nas_name': nas_name,
                'path': nas_path,
                'size': int(size),
            }
            try:
                atomic_json(self.state_path, {'schema': 1, 'backups': records})
            except OSError as exc:
                logging.warning('saves: could not write state: %s', exc)

    # ---- console FTP resolution ----
    def _ftp_host(self, host):
        """Prefer PS5 native IP when host is a USB adapter IP."""
        cached_fn = getattr(self.usbnet, 'cached', None)
        if callable(cached_fn):
            try:
                ep = cached_fn(host)
            except Exception:
                ep = None
            if isinstance(ep, dict) and ep.get('mode') == 'usb' and ep.get('native_ip'):
                return str(ep['native_ip'])
        return host

    def _ftp_ports(self):
        return tuple(dict.fromkeys((self.ftp_port, *FTP_FALLBACK_PORTS)))

    def _open_ftp(self, host, timeout=15):
        return self.ftp_connector(self._ftp_host(host), self._ftp_ports(), timeout=timeout)

    def _probe_ftp(self, host):
        now = self.clock()
        with self.lock:
            cached = self._ftp_probe_cache.get(host)
            if cached and now - cached[0] < 30.0:
                return cached[1]
        try:
            conn, port = self._open_ftp(host, timeout=3)
            _close_ftp(conn)
        except SaveError:
            port = None
        with self.lock:
            if len(self._ftp_probe_cache) > 16:
                self._ftp_probe_cache.clear()
            self._ftp_probe_cache[host] = (now, port)
        return port

    # ---- listing console saves ----
    def _list_via_usbnet(self, host):
        data = self.usbnet.request(host, 'GET', '/mgmt/saves', timeout=30)
        saves = []
        for item in data.get('saves') or []:
            if not isinstance(item, dict):
                continue
            path = str(item.get('path') or '')
            try:
                parsed = parse_save_path(path)
            except SaveError:
                continue
            saves.append({
                **parsed,
                'size': int(item.get('size') or 0),
                'mtime': int(item.get('mtime') or 0),
            })
        return saves, bool(data.get('truncated'))

    def _list_via_ftp(self, host):
        conn, port = self._open_ftp(host, timeout=10)
        saves = []
        try:
            for user_entry in _ftp_entries(conn, '/user/home'):
                uid = user_entry['name']
                if not user_entry['dir'] or not _HEX8.fullmatch(uid):
                    continue
                for root_name, kind in (('savedata_prospero', 'ps5'), ('savedata', 'ps4')):
                    base = f'/user/home/{uid}/{root_name}'
                    try:
                        title_entries = _ftp_entries(conn, base)
                    except ftplib.Error:
                        continue
                    for tentry in title_entries:
                        tid = tentry['name'].upper()
                        if not tentry['dir'] or not _TITLE.fullmatch(tid) or tid.startswith('NPXS'):
                            continue
                        save_path = f'{base}/{tid}'
                        total = sum(sz for _p, _r, is_d, sz in _ftp_walk(conn, save_path, max_depth=4) if not is_d)
                        saves.append({
                            'path': save_path,
                            'user_id': uid,
                            'root_name': root_name,
                            'kind': kind,
                            'title_id': tid,
                            'size': total,
                            'mtime': 0,
                        })
        finally:
            _close_ftp(conn)
        return saves, False, port

    def list_console(self, host):
        """List all PS5/PS4 saves on the console, enriched with game names and last backup info."""
        source = ''
        ftp_port = None
        truncated = False
        try:
            saves, truncated = self._list_via_usbnet(host)
            source = 'usbnet'
            ftp_port = self._probe_ftp(host)
        except UsbnetError:
            saves, truncated, ftp_port = self._list_via_ftp(host)
            source = 'ftp'

        title_ids = sorted({item['title_id'] for item in saves})
        names = {}
        if title_ids and self.titles is not None:
            try:
                names = (self.titles.lookup(ids=title_ids) or {}).get('titles') or {}
            except Exception as exc:
                logging.debug('saves: title lookup failed: %s', exc)
        history = self._read_state()
        users = sorted({item['user_id'] for item in saves})
        for item in saves:
            tinfo = names.get(item['title_id'])
            item['name'] = (tinfo.get('name') if isinstance(tinfo, dict) else '') or item['title_id']
            item['last_backup'] = history.get(_save_key(item['user_id'], item['kind'], item['title_id']))
        saves.sort(key=lambda s: (s['name'].lower(), s['title_id'], s['user_id'], s['kind']))
        return {
            'host': host,
            'source': source,
            'ftp_available': ftp_port is not None,
            'ftp_port': ftp_port,
            'users': users,
            'saves': saves,
            'total_bytes': sum(s['size'] for s in saves),
            'truncated': truncated,
            'config': self.get_config(),
        }

    def list_save_files(self, host, path):
        """Inspect individual files inside one save folder on PS5 (via FTP)."""
        info = parse_save_path(path)
        conn, _port = self._open_ftp(host, timeout=10)
        try:
            files = []
            for abs_path, rel, is_dir, size in _ftp_walk(conn, info['path']):
                if is_dir:
                    continue
                files.append({'name': posixpath.basename(rel), 'rel': rel, 'path': abs_path, 'size': size})
            files.sort(key=lambda f: f['rel'].lower())
            return {**info, 'files': files, 'total_bytes': sum(f['size'] for f in files)}
        finally:
            _close_ftp(conn)

    def delete_save(self, host, path):
        """Delete one save folder on PS5 (usbnet preferred, FTP fallback)."""
        info = parse_save_path(path)
        try:
            self.usbnet.request(host, 'POST', '/mgmt/saves/delete', query={'path': info['path']}, timeout=120)
            return {'ok': True, 'path': info['path'], 'via': 'usbnet'}
        except UsbnetError as exc:
            if exc.code not in ('unreachable', 'outdated', 'unavailable'):
                raise SaveError(f'删除存档失败：{exc}') from exc
        conn, _port = self._open_ftp(host, timeout=30)
        try:
            _ftp_rmtree(conn, info['path'])
        except ftplib.Error as exc:
            raise SaveError(f'通过 FTP 删除存档失败：{exc}') from exc
        finally:
            _close_ftp(conn)
        return {'ok': True, 'path': info['path'], 'via': 'ftp'}

    # ---- packing one save to a ZIP on disk ----
    def _pack_save_to_zip(self, host, info, zip_path, tag='', on_bytes=None, cancel=None):
        """Download a PS5 save folder via FTP and pack it as a noted ZIP file."""
        conn, _port = self._open_ftp(host, timeout=30)
        work = tempfile.mkdtemp(prefix='ps5-save-')
        try:
            entries = list(_ftp_walk(conn, info['path']))
            files = [(abs_p, rel, sz) for abs_p, rel, is_d, sz in entries if not is_d]
            if not files:
                raise _NoSaveData(f'存档目录 {info["path"]} 为空，没有可备份的文件')
            total = 0
            local_files = []
            for abs_p, rel, sz in files:
                if cancel is not None and cancel.is_set():
                    raise _Canceled()
                total += sz
                if total > MAX_SAVE_ZIP:
                    raise SaveError('单个存档体积超过 4 GiB 安全上限')
                local_file = os.path.join(work, rel)
                _ftp_download_file(conn, abs_p, local_file, on_bytes=on_bytes, cancel=cancel)
                local_files.append((rel, local_file))
            meta = {
                'schema': 1,
                'kind': info['kind'],
                'title_id': info['title_id'],
                'user_id': info['user_id'],
                'save_path': info['path'],
                'host': host,
                'tag': tag,
                'created_at': time.strftime('%Y-%m-%dT%H:%M:%S%z'),
            }
            with zipfile.ZipFile(zip_path, 'w', compression=zipfile.ZIP_DEFLATED) as zf:
                zf.comment = json.dumps(meta, ensure_ascii=False).encode('utf-8')
                for rel, local_file in local_files:
                    if cancel is not None and cancel.is_set():
                        raise _Canceled()
                    zf.write(local_file, arcname=f'{info["title_id"]}/{rel}')
            return os.path.getsize(zip_path), len(local_files)
        finally:
            _close_ftp(conn)
            shutil.rmtree(work, ignore_errors=True)

    def download_zip(self, host, path):
        """Create a temporary ZIP for browser download; caller must remove temp_dir."""
        info = parse_save_path(path)
        temp_dir = tempfile.mkdtemp(prefix='ps5-save-dl-')
        stamp = time.strftime('%Y%m%d-%H%M%S')
        filename = f'{info["title_id"]}_{info["user_id"]}_{stamp}.zip'
        zip_path = os.path.join(temp_dir, filename)
        try:
            self._pack_save_to_zip(host, info, zip_path)
            return temp_dir, zip_path, filename
        except Exception:
            shutil.rmtree(temp_dir, ignore_errors=True)
            raise

    # ---- NAS backup listing ----
    def _backup_folder(self, dest_path, info, layout):
        if layout == 'by_user':
            plat = 'PS5' if info['kind'] == 'ps5' else 'PS4'
            return posixpath.join(dest_path, info['user_id'], plat, info['title_id'])
        return posixpath.join(dest_path, info['title_id'])

    def list_nas_backups(self, nas_id, dest_path, title_id=''):
        """Scan NAS backup path (both by_game and by_user layouts) for save backup ZIPs."""
        config = self.nas_store.get(nas_id)
        dest_path = clean_path(dest_path or '/ps5-saves-backup')
        filter_title = str(title_id or '').strip().upper()
        client = self.client_factory(config)
        backups = []
        try:
            try:
                root_entries = client.list(dest_path)
            except NasError as exc:
                if exc.status == 404:
                    return {'nas_id': nas_id, 'nas_name': config['name'], 'path': dest_path, 'backups': []}
                raise
            stack = [(dest_path, 0, [], root_entries)]
            scanned = 0
            while stack and scanned < 400:
                current, depth, rel_parts, preloaded = stack.pop()
                scanned += 1
                if preloaded is not None:
                    entries = preloaded
                else:
                    try:
                        entries = client.list(current)
                    except NasError:
                        continue
                for entry in entries:
                    name = str(entry.get('name') or '')
                    if not name or name.startswith('.'):
                        continue
                    epath = entry.get('path') or posixpath.join(current, name)
                    if entry.get('dir'):
                        if depth < 3:
                            stack.append((epath, depth + 1, rel_parts + [name], None))
                        continue
                    match = _BACKUP_NAME.fullmatch(name)
                    if not match:
                        continue
                    tid = match.group('title').upper()
                    if filter_title and tid != filter_title:
                        continue
                    uid = (match.group('user') or '').lower()
                    if not uid and rel_parts and _HEX8.fullmatch(rel_parts[0].lower()):
                        uid = rel_parts[0].lower()
                    kind = ''
                    for part in rel_parts:
                        if part.upper() == 'PS5':
                            kind = 'ps5'
                        elif part.upper() == 'PS4':
                            kind = 'ps4'
                    if not kind:
                        kind = 'ps5' if tid.startswith(('PPSA', 'ELAS', 'ECAS', 'ELJS', 'ECJS', 'ELJM', 'ECJM', 'ELKS', 'ECKS')) else 'ps4'
                    backups.append({
                        'title_id': tid,
                        'user_id': uid,
                        'kind': kind,
                        'stamp': match.group('stamp'),
                        'before_restore': bool(match.group('tag')),
                        'filename': name,
                        'path': epath,
                        'size': int(entry.get('size') or 0),
                        'mtime': int(entry.get('mtime') or 0),
                    })
        finally:
            try:
                client.close()
            except Exception:
                pass
        if backups and self.titles is not None:
            try:
                names = (self.titles.lookup(ids=sorted({b['title_id'] for b in backups})) or {}).get('titles') or {}
            except Exception:
                names = {}
            for b in backups:
                tinfo = names.get(b['title_id'])
                b['name'] = (tinfo.get('name') if isinstance(tinfo, dict) else '') or b['title_id']
        else:
            for b in backups:
                b['name'] = b['title_id']
        backups.sort(key=lambda b: (b['stamp'], b['mtime'], b['filename']), reverse=True)
        return {'nas_id': nas_id, 'nas_name': config['name'], 'path': dest_path, 'backups': backups}

    def _prune_old_backups(self, client, folder, title_id, user_id, keep):
        """Keep the newest `keep` regular backups for (title_id, user_id); keep beforerestore copies."""
        try:
            entries = client.list(folder)
        except NasError:
            return
        regular = []
        for entry in entries:
            if entry.get('dir'):
                continue
            name = str(entry.get('name') or '')
            match = _BACKUP_NAME.fullmatch(name)
            if not match or match.group('tag'):
                continue
            if match.group('title').upper() != title_id:
                continue
            if user_id and match.group('user') and match.group('user').lower() != user_id:
                continue
            regular.append((match.group('stamp'), entry.get('path') or posixpath.join(folder, name)))
        regular.sort(reverse=True)
        for _stamp, stale_path in regular[keep:]:
            try:
                client.delete(stale_path)
            except Exception as exc:
                logging.debug('saves: could not prune %s: %s', stale_path, exc)

    # ---- background jobs (backup, restore, copy-user) ----
    def _enqueue(self, job):
        ident = job['id']
        with self.lock:
            self.jobs[ident] = job
            self.cancels[ident] = threading.Event()
            self.queue.append(ident)
            finished = [k for k, j in self.jobs.items() if j['state'] in ('done', 'failed', 'canceled')]
            while len(self.jobs) > KEEP_JOBS and finished:
                old = finished.pop(0)
                self.jobs.pop(old, None)
                self.cancels.pop(old, None)
            if self.worker is None or not self.worker.is_alive():
                self.worker = threading.Thread(target=self._run, daemon=True, name='ps5-saves')
                self.worker.start()
        return self.snapshot_one(ident)

    def snapshot_one(self, ident):
        with self.lock:
            job = self.jobs.get(ident)
            if job is None:
                raise SaveError('没有这个存档任务')
            return dict(job)

    def snapshot(self):
        with self.lock:
            return [dict(self.jobs[k]) for k in reversed(self.jobs)]

    def cancel(self, ident):
        with self.lock:
            job = self.jobs.get(ident)
            if job is None:
                raise SaveError('没有这个存档任务')
            self.cancels[ident].set()
            if job['state'] == 'queued':
                job['state'] = 'canceled'
                job['finished'] = self.clock()
                try:
                    self.queue.remove(ident)
                except ValueError:
                    pass
        return {'ok': True}

    def busy_for_host(self, host):
        """True while this console has a queued or running save job."""
        with self.lock:
            return any(
                job.get('host') == host and job.get('state') in ('queued', 'running')
                for job in self.jobs.values()
            )

    def start_backup(self, host, nas_id, dest_path, paths, keep=None, layout=None,
                     trigger='manual', reason=''):
        """Queue a backup of one or more PS5 save folders to a connected NAS."""
        config = self.nas_store.get(nas_id)
        dest_path = clean_path(dest_path or self.get_config()['dest_path'])
        saved_cfg = self.get_config()
        layout = layout or saved_cfg['layout']
        if layout not in ('by_game', 'by_user'):
            raise SaveError('备份目录结构只能是 by_game 或 by_user')
        keep = saved_cfg['keep'] if keep is None else max(1, min(MAX_KEEP, int(keep)))
        if not isinstance(paths, list) or not 0 < len(paths) <= 500:
            raise SaveError('请选择 1–500 个要备份的存档')
        items = [parse_save_path(p) for p in paths]
        ident = uuid.uuid4().hex[:10]
        label = items[0]['title_id'] if len(items) == 1 else f'{items[0]["title_id"]} 等 {len(items)} 个存档'
        if trigger == 'auto':
            reason_label = {'game_close': '游戏退出', 'schedule': '定时'}.get(reason, '自动')
            name = f'自动备份存档 · {reason_label} · {label}'
        else:
            name = f'备份存档 · {label}'
        job = {
            'id': ident, 'kind': 'backup', 'host': host,
            'nas_id': nas_id, 'nas_name': config['name'], 'dest_path': dest_path,
            'layout': layout, 'keep': keep, 'items': items,
            'name': name, 'trigger': trigger, 'reason': reason,
            'state': 'queued', 'total': len(items), 'done': 0, 'failed': 0,
            'bytes_done': 0, 'current': '', 'error': '', 'errors': [], 'results': [],
            'created': self.clock(), 'started': None, 'finished': None,
        }
        return self._enqueue(job)

    def start_restore(self, host, nas_id, nas_path, target_user='', safety_backup=True):
        """Queue restoring a NAS save ZIP back to the console (with optional pre-restore safety backup)."""
        config = self.nas_store.get(nas_id)
        nas_path = clean_path(nas_path)
        if not nas_path.lower().endswith('.zip'):
            raise SaveError('请选择一个 .zip 存档备份文件')
        target_user = str(target_user or '').strip().lower()
        if target_user and not _HEX8.fullmatch(target_user):
            raise SaveError('目标用户 ID 必须是 8 位十六进制字符')
        ident = uuid.uuid4().hex[:10]
        fname = posixpath.basename(nas_path)
        job = {
            'id': ident, 'kind': 'restore', 'host': host,
            'nas_id': nas_id, 'nas_name': config['name'], 'nas_path': nas_path,
            'target_user': target_user, 'safety_backup': bool(safety_backup),
            'name': f'恢复存档 · {fname}',
            'state': 'queued', 'total': 1, 'done': 0, 'failed': 0,
            'bytes_done': 0, 'current': fname, 'error': '', 'errors': [],
            'safety_path': '', 'restored_path': '',
            'created': self.clock(), 'started': None, 'finished': None,
        }
        return self._enqueue(job)

    def start_copy_user(self, host, source_path, target_user_id):
        """Queue copying one save to another local PS5 user ID on the same console."""
        src = parse_save_path(source_path)
        uid = str(target_user_id or '').strip().lower()
        if not _HEX8.fullmatch(uid):
            raise SaveError('目标用户 ID 必须是 8 位十六进制字符')
        if uid == src['user_id']:
            raise SaveError('目标用户与原用户相同')
        target_path = f'/user/home/{uid}/{src["root_name"]}/{src["title_id"]}'
        ident = uuid.uuid4().hex[:10]
        job = {
            'id': ident, 'kind': 'copy_user', 'host': host,
            'source': src, 'target_user': uid, 'target_path': target_path,
            'name': f'跨用户复制 · {src["title_id"]} ({src["user_id"]} → {uid})',
            'state': 'queued', 'total': 1, 'done': 0, 'failed': 0,
            'bytes_done': 0, 'current': src['title_id'], 'error': '', 'errors': [],
            'created': self.clock(), 'started': None, 'finished': None,
        }
        return self._enqueue(job)

    def _set(self, job, **fields):
        with self.lock:
            job.update(fields)

    def _run(self):
        while True:
            with self.lock:
                if not self.queue:
                    self.worker = None
                    return
                ident = self.queue.popleft()
                job = self.jobs.get(ident)
                cancel = self.cancels.get(ident)
                if job is None or job['state'] != 'queued':
                    continue
                job['state'] = 'running'
                job['started'] = self.clock()
            try:
                if job['kind'] == 'backup':
                    self._exec_backup(job, cancel)
                elif job['kind'] == 'restore':
                    self._exec_restore(job, cancel)
                elif job['kind'] == 'copy_user':
                    self._exec_copy_user(job, cancel)
            except _Canceled:
                self._set(job, state='canceled')
            except (SaveError, NasError, ValueError, OSError, ftplib.Error) as exc:
                self._set(job, state='failed', error=str(exc)[:300])
            except Exception as exc:
                logging.exception('saves job failed')
                self._set(job, state='failed', error=f'内部错误：{exc}'[:300])
            finally:
                self._set(job, finished=self.clock())

    def _exec_backup(self, job, cancel):
        config = self.nas_store.get(job['nas_id'])
        client = self.client_factory(config)
        temp_dir = tempfile.mkdtemp(prefix='ps5-save-bak-')
        try:
            _nas_mkdirs(client, job['dest_path'])
            for item in job['items']:
                if cancel.is_set():
                    raise _Canceled()
                self._set(job, current=f'{item["title_id"]} ({item["user_id"]})')
                stamp = time.strftime('%Y%m%d-%H%M%S')
                zip_name = f'{item["title_id"]}_{item["user_id"]}_{stamp}.zip'
                local_zip = os.path.join(temp_dir, zip_name)
                try:
                    def add_bytes(n):
                        with self.lock:
                            job['bytes_done'] += n

                    size, file_count = self._pack_save_to_zip(
                        job['host'], item, local_zip, on_bytes=add_bytes, cancel=cancel)
                    folder = self._backup_folder(job['dest_path'], item, job['layout'])
                    _nas_mkdirs(client, folder)
                    target = posixpath.join(folder, zip_name)
                    put_file(client, target, _file_chunks(local_zip), size)
                    self._prune_old_backups(client, folder, item['title_id'], item['user_id'], job['keep'])
                    self._record_backup(item['user_id'], item['kind'], item['title_id'],
                                        job['nas_id'], config['name'], target, size)
                    with self.lock:
                        job['done'] += 1
                        job['results'].append({'title_id': item['title_id'], 'user_id': item['user_id'],
                                               'target': target, 'size': size, 'files': file_count})
                except _Canceled:
                    raise
                except Exception as exc:
                    with self.lock:
                        job['failed'] += 1
                        if len(job['errors']) < 20:
                            job['errors'].append(f'{item["title_id"]} ({item["user_id"]})：{str(exc)[:180]}')
                finally:
                    try:
                        os.unlink(local_zip)
                    except OSError:
                        pass
            if job['failed'] and not job['done']:
                raise SaveError(job['errors'][0] if job['errors'] else '存档备份失败')
            self._set(job, state='done', current='',
                      error=f'{job["failed"]} 个存档备份失败' if job['failed'] else '')
        finally:
            shutil.rmtree(temp_dir, ignore_errors=True)
            try:
                client.close()
            except Exception:
                pass

    def _exec_restore(self, job, cancel):
        config = self.nas_store.get(job['nas_id'])
        client = self.client_factory(config)
        temp_dir = tempfile.mkdtemp(prefix='ps5-save-res-')
        try:
            local_zip = os.path.join(temp_dir, 'backup.zip')
            self._set(job, current='正在从 NAS 下载备份…')

            def add_bytes(n):
                with self.lock:
                    job['bytes_done'] += n

            _nas_read_to_file(client, job['nas_path'], local_zip, on_bytes=add_bytes, cancel=cancel)
            if cancel.is_set():
                raise _Canceled()
            extract_dir = os.path.join(temp_dir, 'unpacked')
            os.makedirs(extract_dir, exist_ok=True)
            meta, extracted, title_id = _extract_zip_strict(local_zip, extract_dir)
            if not _TITLE.fullmatch(title_id):
                fname_match = _BACKUP_NAME.fullmatch(posixpath.basename(job['nas_path']))
                title_id = fname_match.group('title').upper() if fname_match else ''
            if not _TITLE.fullmatch(title_id):
                raise SaveError('无法从备份中识别有效的游戏编号，已中止恢复')

            user_id = job['target_user'] or str(meta.get('user_id') or '').lower()
            if not _HEX8.fullmatch(user_id):
                fname_match = _BACKUP_NAME.fullmatch(posixpath.basename(job['nas_path']))
                user_id = (fname_match.group('user') or '').lower() if fname_match else ''
            if not _HEX8.fullmatch(user_id):
                raise SaveError('无法识别目标用户 ID，请在恢复对话框里指定 PS5 用户')

            kind = str(meta.get('kind') or '').lower()
            if kind not in ('ps5', 'ps4'):
                kind = 'ps5' if title_id.startswith(('PPSA', 'ELAS', 'ECAS', 'ELJS', 'ECJS', 'ELJM', 'ECJM', 'ELKS', 'ECKS')) else 'ps4'
            root_name = 'savedata_prospero' if kind == 'ps5' else 'savedata'
            target_info = parse_save_path(f'/user/home/{user_id}/{root_name}/{title_id}')

            # Pre-restore safety snapshot of the console's existing save (if any).
            if job['safety_backup']:
                self._set(job, current=f'恢复前先备份主机当前存档 {title_id}…')
                stamp = time.strftime('%Y%m%d-%H%M%S')
                safety_name = f'{title_id}_{user_id}_{stamp}_beforerestore.zip'
                safety_local = os.path.join(temp_dir, safety_name)
                try:
                    sz, _ = self._pack_save_to_zip(job['host'], target_info, safety_local,
                                                   tag='beforerestore', cancel=cancel)
                    safety_folder = posixpath.dirname(job['nas_path'])
                    _nas_mkdirs(client, safety_folder)
                    safety_nas = posixpath.join(safety_folder, safety_name)
                    put_file(client, safety_nas, _file_chunks(safety_local), sz)
                    self._set(job, safety_path=safety_nas)
                except _NoSaveData as exc:
                    # Target save does not exist yet or is empty on console — safe to proceed.
                    logging.info('saves: pre-restore snapshot skipped for %s: %s', target_info['path'], exc)

            if cancel.is_set():
                raise _Canceled()
            self._set(job, current=f'正在写入主机存档 {target_info["path"]}…')
            conn, _port = self._open_ftp(job['host'], timeout=30)
            try:
                _ftp_mkdirs(conn, target_info['path'])
                for rel, local_file in extracted:
                    if cancel.is_set():
                        raise _Canceled()
                    remote_file = posixpath.join(target_info['path'], rel)
                    _ftp_upload_file(conn, local_file, remote_file, on_bytes=add_bytes, cancel=cancel)
            finally:
                _close_ftp(conn)
            self._set(job, state='done', done=1, restored_path=target_info['path'], current='')
        finally:
            shutil.rmtree(temp_dir, ignore_errors=True)
            try:
                client.close()
            except Exception:
                pass

    def _exec_copy_user(self, job, cancel):
        src = job['source']
        target_path = job['target_path']
        temp_dir = tempfile.mkdtemp(prefix='ps5-save-copy-')
        try:
            conn, _port = self._open_ftp(job['host'], timeout=30)
            try:
                files = [(abs_p, rel, sz) for abs_p, rel, is_d, sz in _ftp_walk(conn, src['path']) if not is_d]
                if not files:
                    raise SaveError(f'源存档目录 {src["path"]} 为空')
                total = 0
                local_files = []
                for abs_p, rel, sz in files:
                    if cancel.is_set():
                        raise _Canceled()
                    total += sz
                    if total > MAX_SAVE_ZIP:
                        raise SaveError('单个存档体积超过 4 GiB 安全上限')
                    lf = os.path.join(temp_dir, rel)

                    def add_checked(n):
                        nonlocal total
                        self._add_bytes(job, n)

                    _ftp_download_file(conn, abs_p, lf, on_bytes=add_checked, cancel=cancel)
                    if os.path.getsize(lf) > MAX_SAVE_ZIP:
                        raise SaveError('单个存档体积超过 4 GiB 安全上限')
                    local_files.append((rel, lf))
                if sum(os.path.getsize(lf) for _, lf in local_files) > MAX_SAVE_ZIP:
                    raise SaveError('单个存档体积超过 4 GiB 安全上限')
                _ftp_mkdirs(conn, target_path)
                for rel, lf in local_files:
                    if cancel.is_set():
                        raise _Canceled()
                    _ftp_upload_file(conn, lf, posixpath.join(target_path, rel),
                                     on_bytes=lambda n: self._add_bytes(job, n), cancel=cancel)
            finally:
                _close_ftp(conn)
            self._set(job, state='done', done=1, current='')
        finally:
            shutil.rmtree(temp_dir, ignore_errors=True)

    def _add_bytes(self, job, count):
        with self.lock:
            job['bytes_done'] += count


class _Canceled(Exception):
    pass
