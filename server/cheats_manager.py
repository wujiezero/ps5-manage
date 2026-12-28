"""PS5 cheat file manager, community repo search/install, and NAS backup/restore.

Mirrors the workflow of phantomptr/ps5upload's cheat manager for etaHEN consoles:
- Scans /data/etaHEN/cheats/{json,shn,mc4} via FileProxy (works over tom-ps5-usbnet
  HTTP and zftpd/ftpsrv FTP alike).
- Parses JSON / SHN / MC4 cheat files for in-browser mod previews.
- Searches and downloads from community GitHub cheat repositories (etaHEN/PS5_Cheats,
  GoldHEN/GoldHEN_Cheat_Repository, TeeKay87/HEN-Cheats-Collection) via netproxy.
- Backs up console cheat files to any connected writable NAS (ZIP snapshot or folder
  mirror) and restores them back onto the console.
"""
import concurrent.futures
import io
import json
import logging
import posixpath
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

import netproxy
from files import FileServiceError
from game_services import CHEAT_ROOT, parse_cheat_zip, write_cheats
from library import platform as title_platform
from nas import NasError, atomic_json, clean_path, client_for, put_file

CHEAT_FORMATS = ('json', 'shn', 'mc4')
CHEAT_FILE_MAX = 4 << 20        # 4 MiB per cheat file (matches ps5upload)
CHEAT_ZIP_MAX = 32 << 20        # 32 MiB per backup/import archive
REPO_CACHE_TTL = 3600.0         # 1 hour; avoids GitHub git-trees rate limit
REPO_TIMEOUT = 20

_TITLE_RE = re.compile(r'^[A-Z]{4}\d{5}\Z')
_VERSION_RE = re.compile(r'^\d+(?:\.\d+)+\Z')
_SAFE_NAME = re.compile(r'^[A-Za-z0-9][A-Za-z0-9 ._+-]{0,120}\.(json|shn|mc4)\Z', re.I)
_CHEAT_PATH = re.compile(r'^/data/etaHEN/cheats/(json|shn|mc4)/([^/\x00]+)\Z')

# Community repositories, matching phantomptr/ps5upload's cheat_repos() priority order.
CHEAT_REPOS = (
    {
        'id': 'etahen',
        'name': 'etaHEN/PS5_Cheats',
        'raw_base': 'https://raw.githubusercontent.com/etaHEN/PS5_Cheats/main/',
        'index_files': ('json.txt', 'shn.txt', 'mc4.txt'),
        'content_base': 'https://raw.githubusercontent.com/etaHEN/PS5_Cheats/main/',
        'tree_api': '',
        'tree_prefix': '',
    },
    {
        'id': 'goldhen',
        'name': 'GoldHEN/GoldHEN_Cheat_Repository',
        'raw_base': 'https://raw.githubusercontent.com/GoldHEN/GoldHEN_Cheat_Repository/main/',
        'index_files': ('json.txt', 'shn.txt', 'mc4.txt'),
        'content_base': 'https://raw.githubusercontent.com/GoldHEN/GoldHEN_Cheat_Repository/main/',
        'tree_api': '',
        'tree_prefix': '',
    },
    {
        'id': 'henmix',
        'name': 'TeeKay87/HEN-Cheats-Collection',
        'raw_base': 'https://raw.githubusercontent.com/TeeKay87/HEN-Cheats-Collection/master/',
        'index_files': (),
        'content_base': 'https://raw.githubusercontent.com/TeeKay87/HEN-Cheats-Collection/master/cheats/',
        'tree_api': 'https://api.github.com/repos/TeeKay87/HEN-Cheats-Collection/git/trees/master?recursive=1',
        'tree_prefix': 'cheats/',
    },
)


class CheatError(ValueError):
    """User-fixable cheat management error."""


def parse_cheat_filename(filename):
    """Split `<TITLE_ID>_<VERSION>[_<variant>].<ext>` into `(title_id, version)`."""
    name = posixpath.basename(str(filename or ''))
    stem = name.rsplit('.', 1)[0] if '.' in name else name
    parts = stem.split('_')
    title = (parts[0] if parts else '').upper()
    if not _TITLE_RE.fullmatch(title):
        return '', ''
    version = parts[1] if len(parts) > 1 and _VERSION_RE.fullmatch(parts[1]) else ''
    return title, version


def valid_cheat_filename(filename):
    """Return `(format, clean_filename)` or raise CheatError."""
    if not isinstance(filename, str):
        raise CheatError('金手指文件名无效')
    name = filename.strip()
    if '/' in name or '\\' in name or '\x00' in name or '..' in name:
        raise CheatError('金手指文件名包含非法路径字符')
    match = _SAFE_NAME.fullmatch(name)
    if not match:
        raise CheatError('金手指文件名必须以 .json、.shn 或 .mc4 结尾且只含安全字符')
    return match.group(1).lower(), name


def validate_cheat_path(path):
    """Validate `/data/etaHEN/cheats/<fmt>/<name>` and return `(fmt, name)`."""
    if not isinstance(path, str):
        raise CheatError('金手指路径无效')
    match = _CHEAT_PATH.fullmatch(path)
    if not match:
        raise CheatError('只允许访问 /data/etaHEN/cheats/{json,shn,mc4} 下的金手指文件')
    fmt, name = match.group(1), match.group(2)
    if name in ('.', '..') or '\\' in name or not name.lower().endswith('.' + fmt):
        raise CheatError('金手指文件路径不合法')
    return fmt, name


def parse_cheat_content(fmt, filename, data):
    """Parse JSON / SHN / MC4 cheat bytes into structured metadata and mod list."""
    title_id, version = parse_cheat_filename(filename)
    info = {
        'format': fmt,
        'filename': filename,
        'title_id': title_id,
        'version': version,
        'game_name': '',
        'credits': '',
        'mods': [],
        'size': len(data),
        'encrypted': False,
    }
    if fmt == 'json':
        try:
            doc = json.loads(data.decode('utf-8-sig', errors='replace'))
        except ValueError:
            return info
        if isinstance(doc, dict):
            info['game_name'] = str(doc.get('name') or doc.get('title') or '').strip()
            if doc.get('id') and _TITLE_RE.fullmatch(str(doc['id']).upper()):
                info['title_id'] = str(doc['id']).upper()
            if doc.get('version'):
                info['version'] = str(doc['version']).strip()
            credits = doc.get('credits')
            if isinstance(credits, list):
                info['credits'] = ', '.join(str(c) for c in credits if c)
            elif isinstance(credits, str):
                info['credits'] = credits.strip()
            raw_mods = doc.get('mods') if isinstance(doc.get('mods'), list) else []
            for idx, mod in enumerate(raw_mods[:500]):
                if not isinstance(mod, dict):
                    continue
                info['mods'].append({
                    'index': idx,
                    'name': str(mod.get('name') or f'金手指 #{idx + 1}').strip(),
                    'desc': str(mod.get('desc') or mod.get('description') or '').strip(),
                    'type': str(mod.get('type') or 'checkbox').strip(),
                    'patches': len(mod.get('memory') or []) if isinstance(mod.get('memory'), list) else 0,
                })
        return info

    # SHN and plain-XML MC4 share an XML <Trainer>/<Cheat> structure.
    text = data.decode('utf-8-sig', errors='replace').strip()
    if not text.startswith('<'):
        info['encrypted'] = (fmt == 'mc4')
        return info
    try:
        # ElementTree does not resolve external entities by default in Python 3.
        root = ET.fromstring(text)
    except ET.ParseError:
        info['encrypted'] = (fmt == 'mc4')
        return info
    attrib = {k.lower(): v for k, v in root.attrib.items()}
    info['game_name'] = (attrib.get('game') or attrib.get('title') or '').strip()
    cid = (attrib.get('cusa') or attrib.get('id') or '').strip().upper()
    if cid and _TITLE_RE.fullmatch(cid):
        info['title_id'] = cid
    if attrib.get('version'):
        info['version'] = attrib['version'].strip()
    if attrib.get('creators') or attrib.get('author'):
        info['credits'] = (attrib.get('creators') or attrib.get('author') or '').strip()
    idx = 0
    for elem in root.iter():
        tag = elem.tag.rsplit('}', 1)[-1].lower()
        if tag != 'cheat':
            continue
        ea = {k.lower(): v for k, v in elem.attrib.items()}
        name = (ea.get('text') or ea.get('name') or '').strip()
        if not name:
            continue
        info['mods'].append({
            'index': idx,
            'name': name,
            'desc': (ea.get('description') or ea.get('desc') or '').strip(),
            'type': 'checkbox',
            'patches': sum(1 for child in elem if child.tag.rsplit('}', 1)[-1].lower() == 'cheatline'),
        })
        idx += 1
        if idx >= 500:
            break
    return info


def _parse_index_line(line):
    text = line.strip()
    if not text or text.startswith('#') or '=' not in text:
        return None
    filename, title = text.split('=', 1)
    filename = filename.strip()
    return (filename, title.strip()) if filename else None


def _tree_entry(path, prefix):
    if prefix and not path.startswith(prefix):
        return None
    rest = path[len(prefix):]
    if '/' not in rest:
        return None
    fmt, filename = rest.split('/', 1)
    fmt = fmt.lower()
    if '/' in filename or fmt not in CHEAT_FORMATS:
        return None
    if not filename.lower().endswith('.' + fmt):
        return None
    return filename, fmt


def _content_urls(repo, fmt, filename):
    encoded = urllib.parse.quote(filename, safe='._-+')
    base = repo['content_base'].rstrip('/') + '/'
    return (f'{base}{fmt}/{encoded}',)


class CheatsManager:
    """Manage PS5 etaHEN cheats, community repo lookup/install, and NAS backup/restore."""

    def __init__(self, files, nas_store, data_dir, titles=None, client_factory=client_for,
                 opener_factory=netproxy.opener, clock=time.time):
        self.files = files
        self.nas_store = nas_store
        self.data_dir = Path(data_dir)
        self.titles = titles
        self.client_factory = client_factory
        self.opener_factory = opener_factory
        self.clock = clock
        self.config_path = self.data_dir / 'cheats-config.json'
        self.repo_cache_path = self.data_dir / 'cheats-repo-cache.json'
        self.lock = threading.Lock()
        self._repo_index = None         # (timestamp, {'entries': [...], 'failed': [...]})

    # ---- config (default NAS backup target) ----
    def get_config(self):
        try:
            doc = json.loads(self.config_path.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            doc = {}
        if not isinstance(doc, dict):
            doc = {}
        return {
            'nas_id': str(doc.get('nas_id') or ''),
            'dest_path': str(doc.get('dest_path') or '/ps5-cheats-backup'),
            'mode': doc.get('mode') if doc.get('mode') in ('zip', 'mirror') else 'zip',
            'last_backup': doc.get('last_backup') if isinstance(doc.get('last_backup'), dict) else None,
        }

    def save_config(self, nas_id='', dest_path='/ps5-cheats-backup', mode='zip'):
        nas_id = str(nas_id or '').strip()
        if nas_id:
            self.nas_store.get(nas_id)
        dest_path = clean_path(dest_path or '/ps5-cheats-backup')
        if mode not in ('zip', 'mirror'):
            raise CheatError('备份方式只能是 zip（打包快照）或 mirror（目录镜像）')
        with self.lock:
            current = self.get_config()
            current.update(nas_id=nas_id, dest_path=dest_path, mode=mode)
            atomic_json(self.config_path, current)
            return dict(current)

    def _record_backup(self, nas_id, nas_name, dest_path, count, mode):
        with self.lock:
            current = self.get_config()
            current['last_backup'] = {
                'at': self.clock(),
                'nas_id': nas_id,
                'nas_name': nas_name,
                'path': dest_path,
                'files': count,
                'mode': mode,
            }
            try:
                atomic_json(self.config_path, current)
            except OSError as exc:
                logging.warning('cheats: could not save last_backup: %s', exc)

    # ---- console cheat listing & inspection ----
    def _list_format(self, fmt):
        folder = f'{CHEAT_ROOT}/{fmt}'
        try:
            entries = self.files.list(folder).get('entries', [])
        except FileServiceError as exc:
            if exc.status == 404:
                return []
            raise
        items = []
        for entry in entries:
            name = str(entry.get('name') or '')
            if entry.get('dir') or not name or name.startswith('.') or '/' in name:
                continue
            if not name.lower().endswith('.' + fmt):
                continue
            title_id, version = parse_cheat_filename(name)
            items.append({
                'format': fmt,
                'name': name,
                'path': f'{folder}/{name}',
                'size': int(entry.get('size') or 0),
                'mtime': int(entry.get('mtime') or 0),
                'title_id': title_id,
                'version': version,
            })
        return items

    def list_console(self):
        """List all cheat files on the PS5 grouped by title_id."""
        all_files = []
        for fmt in CHEAT_FORMATS:
            all_files.extend(self._list_format(fmt))
        title_ids = sorted({item['title_id'] for item in all_files if item['title_id']})
        names = {}
        if title_ids and self.titles is not None:
            try:
                looked = self.titles.lookup(ids=title_ids)
                names = (looked or {}).get('titles') or {}
            except Exception as exc:
                logging.debug('cheats: title lookup failed: %s', exc)

        grouped = {}
        for item in all_files:
            key = item['title_id'] or '_OTHER_'
            entry = grouped.setdefault(key, {
                'title_id': item['title_id'],
                'name': '',
                'platform': title_platform(item['title_id']) if item['title_id'] else '',
                'formats': [],
                'versions': [],
                'files': [],
                'total_size': 0,
                'file_count': 0,
            })
            entry['files'].append(item)
            entry['total_size'] += item['size']
            entry['file_count'] += 1
            if item['format'] not in entry['formats']:
                entry['formats'].append(item['format'])
            if item['version'] and item['version'] not in entry['versions']:
                entry['versions'].append(item['version'])

        games = []
        for key, group in grouped.items():
            group['files'].sort(key=lambda f: (f['format'], f['name'].lower()))
            group['versions'].sort()
            tid = group['title_id']
            tinfo = names.get(tid) if tid else None
            group['name'] = (tinfo.get('name') if isinstance(tinfo, dict) else '') or (tid or '其他金手指文件')
            games.append(group)
        games.sort(key=lambda g: (not bool(g['title_id']), g['name'].lower(), g['title_id']))
        return {
            'host': getattr(self.files, 'host', '') or '',
            'root': CHEAT_ROOT,
            'games': games,
            'total_files': len(all_files),
            'total_bytes': sum(item['size'] for item in all_files),
            'config': self.get_config(),
        }

    def detail(self, path):
        """Read and parse one cheat file on the PS5."""
        fmt, name = validate_cheat_path(path)
        data = self.files.read_bytes(path, limit=CHEAT_FILE_MAX)
        parsed = parse_cheat_content(fmt, name, data)
        parsed['path'] = path
        if parsed['title_id'] and not parsed['game_name'] and self.titles is not None:
            entry = self.titles.entry(parsed['title_id'])
            if entry:
                parsed['game_name'] = entry.get('zh') or entry.get('en') or ''
        return parsed

    def _ensure_dir(self, fmt, made=None):
        for folder in ('/data/etaHEN', CHEAT_ROOT, f'{CHEAT_ROOT}/{fmt}'):
            if made is not None and folder in made:
                continue
            try:
                self.files.mkdir(folder)
            except Exception:
                pass
            if made is not None:
                made.add(folder)

    def write_file(self, fmt, filename, data, overwrite=True, made=None):
        """Write one validated cheat file to /data/etaHEN/cheats/<fmt>/<filename>."""
        detected_fmt, clean_name = valid_cheat_filename(filename)
        if fmt and fmt != detected_fmt:
            raise CheatError('文件扩展名与金手指格式不一致')
        if not isinstance(data, (bytes, bytearray)) or not data:
            raise CheatError('金手指文件内容为空')
        if len(data) > CHEAT_FILE_MAX:
            raise CheatError('单个金手指文件不能超过 4 MiB')
        self._ensure_dir(detected_fmt, made=made)
        folder = f'{CHEAT_ROOT}/{detected_fmt}'
        payload = bytes(data)
        self.files.upload(folder, clean_name, iter((payload,)), len(payload), overwrite=overwrite)
        return {'ok': True, 'path': f'{folder}/{clean_name}', 'format': detected_fmt,
                'name': clean_name, 'size': len(payload),
                'note': '需要在 etaHEN 里重新加载金手指后生效'}

    def upload_bytes(self, filename, data):
        """Upload either a single .json/.shn/.mc4 file or a .zip bundle of cheats."""
        name = posixpath.basename(str(filename or '')).strip()
        if name.lower().endswith('.zip'):
            parsed = parse_cheat_zip(data, max_zip_bytes=CHEAT_ZIP_MAX, max_member_bytes=CHEAT_FILE_MAX)
            if not parsed['files']:
                raise CheatError('ZIP 里没有有效的金手指文件（需要含有效游戏编号的 .json/.shn/.mc4）')
            result = write_cheats(self.files, parsed)
            return {'ok': True, 'kind': 'zip', **result}
        fmt, clean = valid_cheat_filename(name)
        return self.write_file(fmt, clean, data, overwrite=True)

    def delete(self, path='', title_id=''):
        """Delete one cheat file by path OR all cheat files belonging to title_id."""
        deleted = []
        if path:
            validate_cheat_path(path)
            self.files.delete(path)
            deleted.append(path)
            return {'ok': True, 'deleted': deleted}
        tid = str(title_id or '').strip().upper()
        if not _TITLE_RE.fullmatch(tid):
            raise CheatError('请提供要删除的金手指路径或有效游戏编号')
        for fmt in CHEAT_FORMATS:
            for item in self._list_format(fmt):
                if item['title_id'] == tid:
                    self.files.delete(item['path'])
                    deleted.append(item['path'])
        if not deleted:
            raise CheatError(f'主机上没有 {tid} 的金手指文件')
        return {'ok': True, 'deleted': deleted}

    # ---- community cheat repositories (ps5upload parity) ----
    def _fetch_url(self, url, limit=8 << 20, timeout=REPO_TIMEOUT):
        request = urllib.request.Request(url, headers={
            'User-Agent': 'ps5-manage',
            'Accept': 'application/json, text/plain, */*',
        })
        opener = self.opener_factory()
        with opener.open(request, timeout=timeout) as response:
            data = response.read(limit + 1)
        if len(data) > limit:
            raise CheatError('上游文件超过大小上限')
        return data

    def _list_repo(self, repo):
        rows = []
        if repo['tree_api']:
            body = self._fetch_url(repo['tree_api'], limit=16 << 20)
            doc = json.loads(body.decode('utf-8', errors='replace'))
            for node in doc.get('tree') or []:
                if not isinstance(node, dict) or node.get('type') != 'blob':
                    continue
                parsed = _tree_entry(str(node.get('path') or ''), repo['tree_prefix'])
                if parsed:
                    rows.append((parsed[0], '', parsed[1]))
            return rows
        any_ok = False
        last_exc = None
        for idx_name in repo['index_files']:
            fmt = idx_name.removesuffix('.txt')
            try:
                body = self._fetch_url(repo['raw_base'] + idx_name, limit=8 << 20)
                any_ok = True
            except Exception as exc:
                last_exc = exc
                continue
            for line in body.decode('utf-8', errors='replace').splitlines():
                parsed = _parse_index_line(line)
                if parsed:
                    rows.append((parsed[0], parsed[1], fmt))
        if not any_ok and last_exc is not None:
            raise last_exc
        return rows

    def _load_disk_cache(self):
        try:
            doc = json.loads(self.repo_cache_path.read_text(encoding='utf-8'))
            if isinstance(doc, dict) and isinstance(doc.get('entries'), list):
                return float(doc.get('at') or 0), doc
        except (OSError, ValueError):
            pass
        return 0.0, None

    def repo_index(self, refresh=False):
        """Fetch & merge community cheat indexes (cached for REPO_CACHE_TTL)."""
        now = self.clock()
        with self.lock:
            if not refresh and self._repo_index and now - self._repo_index[0] < REPO_CACHE_TTL:
                return self._repo_index[1]
            if not refresh and self._repo_index is None:
                ts, disk = self._load_disk_cache()
                if disk and now - ts < REPO_CACHE_TTL:
                    self._repo_index = (ts, disk)
                    return disk

        seen = set()
        entries = []
        failed = []
        def fetch_one(repo):
            try:
                return repo, self._list_repo(repo), None
            except Exception as exc:
                return repo, None, exc

        with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, len(CHEAT_REPOS))) as pool:
            fetched = list(pool.map(fetch_one, CHEAT_REPOS))
        for repo, rows, exc in fetched:
            if exc is not None:
                logging.info('cheats repo %s fetch failed: %s', repo['id'], exc)
                failed.append({'id': repo['id'], 'name': repo['name'], 'error': str(exc)[:120]})
                continue
            for filename, game_title, fmt in rows:
                key = (fmt, filename)
                if key in seen:
                    continue
                try:
                    valid_cheat_filename(filename)
                except CheatError:
                    continue
                seen.add(key)
                tid, ver = parse_cheat_filename(filename)
                entries.append({
                    'filename': filename,
                    'game_title': game_title,
                    'format': fmt,
                    'repo_id': repo['id'],
                    'repo_name': repo['name'],
                    'title_id': tid,
                    'version': ver,
                    'platform': title_platform(tid) if tid else '',
                })
        result = {
            'at': now,
            'entries': entries,
            'failed': failed,
            'repos': [{'id': r['id'], 'name': r['name']} for r in CHEAT_REPOS],
            'hint': netproxy.hint() if failed and not entries else '',
        }
        with self.lock:
            if entries:
                self._repo_index = (now, result)
                try:
                    atomic_json(self.repo_cache_path, result)
                except OSError:
                    pass
        return result

    def search_repos(self, query='', title_id='', fmt='', repo_id='', installed_titles=None,
                     refresh=False, limit=150):
        """Search community cheat repositories with optional filters."""
        index = self.repo_index(refresh=refresh)
        q = str(query or '').strip().lower()
        tid = str(title_id or '').strip().upper()
        fmt = str(fmt or '').strip().lower()
        repo_id = str(repo_id or '').strip().lower()
        installed = {str(t).upper() for t in (installed_titles or ()) if t} if installed_titles is not None else None

        # Pre-resolve Chinese/English names via TitleCatalog.search_ids().
        matched_ids = set()
        if q and self.titles is not None and not _TITLE_RE.fullmatch(q.upper()):
            search_fn = getattr(self.titles, 'search_ids', None)
            if callable(search_fn):
                matched_ids = set(search_fn(q))
            else:
                for candidate_tid, entry in getattr(self.titles, 'entries', {}).items():
                    if not isinstance(entry, dict):
                        continue
                    zh = str(entry.get('zh') or '').lower()
                    en = str(entry.get('en') or '').lower()
                    if q in zh or q in en:
                        matched_ids.add(candidate_tid)

        out = []
        total_matches = 0
        for item in index['entries']:
            if tid and item['title_id'] != tid:
                continue
            if fmt and item['format'] != fmt:
                continue
            if repo_id and item['repo_id'] != repo_id:
                continue
            if installed is not None and item['title_id'] not in installed:
                continue
            if q:
                hay = f"{item['title_id']} {item['game_title']} {item['filename']} {item['version']}".lower()
                if q not in hay and item['title_id'] not in matched_ids:
                    continue
            total_matches += 1
            if len(out) < limit:
                enriched = dict(item)
                if item['title_id'] and self.titles is not None:
                    tinfo = self.titles.entry(item['title_id'])
                    if tinfo:
                        enriched['title_zh'] = tinfo.get('zh') or ''
                        if not enriched['game_title']:
                            enriched['game_title'] = tinfo.get('zh') or tinfo.get('en') or ''
                out.append(enriched)
        return {
            'entries': out,
            'total': total_matches,
            'index_total': len(index['entries']),
            'truncated': total_matches > len(out),
            'failed': index['failed'],
            'repos': index['repos'],
            'hint': index.get('hint') or '',
        }

    def install_from_repo(self, repo_id, fmt, filename):
        """Download a cheat file from a community repository and push it to PS5."""
        repo = next((r for r in CHEAT_REPOS if r['id'] == repo_id), None)
        if repo is None:
            raise CheatError('未知的金手指仓库')
        detected_fmt, clean_name = valid_cheat_filename(filename)
        if fmt and fmt.lower() != detected_fmt:
            raise CheatError('金手指格式与文件扩展名不一致')
        last_exc = None
        data = None
        for url in _content_urls(repo, detected_fmt, clean_name):
            try:
                data = self._fetch_url(url, limit=CHEAT_FILE_MAX)
                break
            except Exception as exc:
                last_exc = exc
        if not data:
            hint = netproxy.hint()
            raise CheatError(f'无法从 {repo["name"]} 下载 {clean_name}：{last_exc}{hint}')
        result = self.write_file(detected_fmt, clean_name, data, overwrite=True)
        result['repo'] = repo['name']
        return result

    # ---- browser download + NAS backup & restore ----
    def build_zip(self, title_ids=None):
        """Build an in-memory ZIP of console cheat files; returns `(bytes, filename, count)`."""
        wanted = {str(t).strip().upper() for t in (title_ids or ()) if str(t).strip()} or None
        files_to_pack = []
        for fmt in CHEAT_FORMATS:
            for item in self._list_format(fmt):
                if wanted is not None and item['title_id'] not in wanted:
                    continue
                files_to_pack.append(item)
        if not files_to_pack:
            raise CheatError('主机上没有符合条件的金手指文件可备份')
        buf = io.BytesIO()
        manifest = {
            'schema': 1,
            'kind': 'ps5-cheats',
            'host': getattr(self.files, 'host', '') or '',
            'created_at': time.strftime('%Y-%m-%dT%H:%M:%S%z'),
            'files': [],
        }
        total = 0
        with zipfile.ZipFile(buf, 'w', compression=zipfile.ZIP_DEFLATED) as zf:
            for item in files_to_pack:
                data = self.files.read_bytes(item['path'], limit=CHEAT_FILE_MAX)
                total += len(data)
                if total > CHEAT_ZIP_MAX:
                    raise CheatError('金手指打包体积超过 32 MiB 上限')
                arcname = f"{item['format']}/{item['name']}"
                zf.writestr(arcname, data)
                manifest['files'].append({
                    'format': item['format'], 'name': item['name'],
                    'title_id': item['title_id'], 'version': item['version'], 'size': len(data),
                })
            zf.comment = json.dumps({
                'schema': 1, 'kind': 'ps5-cheats',
                'count': len(files_to_pack),
                'titles': sorted({f['title_id'] for f in files_to_pack if f['title_id']}),
                'created_at': manifest['created_at'],
            }, ensure_ascii=False).encode('utf-8')
            zf.writestr('manifest.json', json.dumps(manifest, ensure_ascii=False, indent=2).encode('utf-8'))
        stamp = time.strftime('%Y%m%d-%H%M%S')
        if wanted and len(wanted) == 1:
            zip_name = f'{next(iter(wanted))}-cheats-{stamp}.zip'
        else:
            zip_name = f'ps5-cheats-{stamp}.zip'
        return buf.getvalue(), zip_name, len(files_to_pack)

    @staticmethod
    def _nas_mkdirs(client, path):
        current = ''
        for part in [p for p in path.split('/') if p]:
            current += '/' + part
            client.mkdir(current)

    def backup_to_nas(self, nas_id, dest_path, title_ids=None, mode='zip'):
        """Back up console cheat files to a connected NAS path."""
        config = self.nas_store.get(nas_id)
        dest_path = clean_path(dest_path or '/ps5-cheats-backup')
        if mode not in ('zip', 'mirror'):
            raise CheatError('备份方式只能是 zip 或 mirror')

        client = self.client_factory(config)
        try:
            self._nas_mkdirs(client, dest_path)
            if mode == 'zip':
                blob, zip_name, count = self.build_zip(title_ids=title_ids)
                target = posixpath.join(dest_path, zip_name)
                put_file(client, target, iter((blob,)), len(blob))
                self._record_backup(nas_id, config['name'], target, count, 'zip')
                return {'ok': True, 'mode': 'zip', 'nas_id': nas_id, 'nas_name': config['name'],
                        'target': target, 'filename': zip_name, 'files': count, 'size': len(blob)}

            # Mirror mode: write raw json/shn/mc4 folders directly onto NAS.
            wanted = {str(t).strip().upper() for t in (title_ids or ()) if str(t).strip()} or None
            written = 0
            total_bytes = 0
            made = set()
            for fmt in CHEAT_FORMATS:
                items = [item for item in self._list_format(fmt)
                         if wanted is None or item['title_id'] in wanted]
                if not items:
                    continue
                fmt_dir = posixpath.join(dest_path, fmt)
                if fmt_dir not in made:
                    client.mkdir(fmt_dir)
                    made.add(fmt_dir)
                for item in items:
                    data = self.files.read_bytes(item['path'], limit=CHEAT_FILE_MAX)
                    put_file(client, posixpath.join(fmt_dir, item['name']), iter((data,)), len(data))
                    written += 1
                    total_bytes += len(data)
            if not written:
                raise CheatError('主机上没有符合条件的金手指文件可备份')
            self._record_backup(nas_id, config['name'], dest_path, written, 'mirror')
            return {'ok': True, 'mode': 'mirror', 'nas_id': nas_id, 'nas_name': config['name'],
                    'target': dest_path, 'files': written, 'size': total_bytes}
        finally:
            try:
                client.close()
            except Exception:
                pass

    def list_nas_backups(self, nas_id, path):
        """List cheat backup ZIPs and mirrored folders under a NAS path."""
        config = self.nas_store.get(nas_id)
        path = clean_path(path or '/ps5-cheats-backup')
        client = self.client_factory(config)
        try:
            try:
                entries = client.list(path)
            except NasError as exc:
                if exc.status == 404:
                    return {'nas_id': nas_id, 'nas_name': config['name'], 'path': path,
                            'backups': [], 'has_mirror': False}
                raise
            backups = []
            mirror_formats = []
            for entry in entries:
                name = str(entry.get('name') or '')
                if not name or name.startswith('.'):
                    continue
                if entry.get('dir') and name.lower() in CHEAT_FORMATS:
                    mirror_formats.append(name.lower())
                elif not entry.get('dir') and name.lower().endswith('.zip'):
                    tid, _ = parse_cheat_filename(name.replace('-', '_'))
                    backups.append({
                        'name': name,
                        'path': entry.get('path') or posixpath.join(path, name),
                        'size': int(entry.get('size') or 0),
                        'mtime': int(entry.get('mtime') or 0),
                        'title_id': tid,
                        'kind': 'zip',
                    })
            backups.sort(key=lambda item: (-item['mtime'], item['name'].lower()))
            return {
                'nas_id': nas_id,
                'nas_name': config['name'],
                'path': path,
                'backups': backups,
                'has_mirror': bool(mirror_formats),
                'mirror_formats': sorted(mirror_formats),
            }
        finally:
            try:
                client.close()
            except Exception:
                pass

    def restore_from_nas(self, nas_id, nas_path, kind='zip'):
        """Restore cheat files from a NAS ZIP backup or mirrored folder back to PS5."""
        config = self.nas_store.get(nas_id)
        nas_path = clean_path(nas_path)
        client = self.client_factory(config)
        try:
            if kind == 'zip' or nas_path.lower().endswith('.zip'):
                info = client.stat(nas_path)
                if info.get('dir'):
                    raise CheatError('所选路径是文件夹，不是备份 ZIP')
                if int(info.get('size') or 0) > CHEAT_ZIP_MAX:
                    raise CheatError('备份 ZIP 超过 32 MiB 上限')
                reader = client.open(nas_path)
                chunks, total = [], 0
                try:
                    while True:
                        chunk = reader.read(65536)
                        if not chunk:
                            break
                        total += len(chunk)
                        if total > CHEAT_ZIP_MAX:
                            raise CheatError('备份 ZIP 超过 32 MiB 上限')
                        chunks.append(chunk)
                finally:
                    reader.close()
                raw = b''.join(chunks)
                written, warnings = self._restore_zip_bytes(raw)
                return {'ok': True, 'written': written, 'warnings': warnings,
                        'note': '需要在 etaHEN 里重新加载金手指后生效'}

            # Mirror directory restore: read <nas_path>/{json,shn,mc4}/*
            written, warnings = [], []
            made = set()
            for fmt in CHEAT_FORMATS:
                sub = posixpath.join(nas_path, fmt)
                try:
                    entries = client.list(sub)
                except NasError:
                    continue
                for entry in entries:
                    if entry.get('dir'):
                        continue
                    name = str(entry.get('name') or '')
                    try:
                        _, clean_name = valid_cheat_filename(name)
                    except CheatError:
                        warnings.append(f'忽略无效金手指文件：{name}')
                        continue
                    if int(entry.get('size') or 0) > CHEAT_FILE_MAX:
                        warnings.append(f'忽略过大文件：{name}')
                        continue
                    reader = client.open(entry.get('path') or posixpath.join(sub, name))
                    try:
                        buf = bytearray()
                        while True:
                            chunk = reader.read(65536)
                            if not chunk:
                                break
                            buf.extend(chunk)
                            if len(buf) > CHEAT_FILE_MAX:
                                break
                    finally:
                        reader.close()
                    if not buf or len(buf) > CHEAT_FILE_MAX:
                        warnings.append(f'忽略空或过大文件：{name}')
                        continue
                    res = self.write_file(fmt, clean_name, bytes(buf), overwrite=True, made=made)
                    written.append(res['path'])
            if not written:
                raise CheatError('所选 NAS 目录里没有可恢复的金手指文件')
            return {'ok': True, 'written': written, 'warnings': warnings,
                    'note': '需要在 etaHEN 里重新加载金手指后生效'}
        finally:
            try:
                client.close()
            except Exception:
                pass

    def _restore_zip_bytes(self, raw):
        try:
            zf = zipfile.ZipFile(io.BytesIO(raw))
        except (zipfile.BadZipFile, OSError) as exc:
            raise CheatError('备份文件不是有效的 ZIP') from exc
        written, warnings = [], []
        made = set()
        remaining = CHEAT_ZIP_MAX
        with zf:
            infos = zf.infolist()
            if len(infos) > 4096:
                warnings.append('备份 ZIP 条目超过 4096，仅处理前 4096 项')
                infos = infos[:4096]
            for info in infos:
                if info.is_dir():
                    continue
                name = info.filename.replace('\\', '/')
                if name == 'manifest.json' or name.startswith('__MACOSX/'):
                    continue
                parts = [p for p in name.lstrip('/').split('/') if p not in ('', '.')]
                if not parts or '..' in parts:
                    warnings.append(f'忽略不安全路径：{info.filename}')
                    continue
                base = parts[-1]
                try:
                    fmt, clean_name = valid_cheat_filename(base)
                except CheatError:
                    warnings.append(f'忽略非金手指文件：{info.filename}')
                    continue
                if info.file_size > CHEAT_FILE_MAX:
                    warnings.append(f'忽略过大文件：{base}')
                    continue
                if remaining <= 0:
                    warnings.append('备份 ZIP 解压总大小超过 32 MiB 上限，剩余条目已跳过')
                    break
                cap = min(CHEAT_FILE_MAX, remaining)
                with zf.open(info, 'r') as member:
                    data = member.read(cap + 1)
                if not data or len(data) > cap:
                    warnings.append(f'忽略空或过大文件：{base}')
                    continue
                remaining -= len(data)
                res = self.write_file(fmt, clean_name, data, overwrite=True, made=made)
                written.append(res['path'])
        if not written:
            raise CheatError('备份 ZIP 中没有可恢复的金手指文件')
        return written, warnings
