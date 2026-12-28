"""Game management through the tom-ps5-usbnet management API on the PS5.

Registration, title listing, saves and PKG installs all talk to the console's
usbnet directly; game bytes continue to use the existing streamed file proxy.
"""
import logging
import os
import posixpath
import re
import sqlite3
import tempfile
import threading
import time
import zipfile
from io import BytesIO

import pkg_ref
from usbnet import UsbnetError

_GAME_PREFIXES = (
    'CUSA|PPSA|PLAS|PCAS|PLJS|PCJS|PLJM|PCJM|PCKS|PLKS|'
    'ELAS|ECAS|ELJS|ECJS|ELJM|ECJM|ELKS|ECKS'
)
TITLE = re.compile(rf'(?:{_GAME_PREFIXES})\d{{5}}\Z')
_CHEAT_FORMATS = ('json', 'shn', 'mc4')
_CHEAT_EXT = re.compile(r'\.(json|shn|mc4)\Z', re.I)
_TITLE_IN_NAME = re.compile(rf'(?:{_GAME_PREFIXES})\d{{5}}', re.I)
_VERSION_IN_NAME = re.compile(r'(?:[_\-.]v?)(\d+(?:\.\d+){1,2})(?:[_\-.]|\Z)', re.I)


class GameServiceError(ValueError):
    pass


# Any PS4 / PS5 title ID usbnet can manage; NPXS system apps are refused.
APP_TITLE = re.compile(r'[A-Z]{4}\d{5}\Z')
# Save folders as usbnet lists them: /user/home/<8 hex>/savedata_prospero/<TITLE> (PS5)
# or .../savedata/<TITLE> (PS4). Nothing else may be deleted through it.
SAVE_PATH = re.compile(r'/user/home/[0-9a-f]{8}/(?:savedata_prospero|savedata)/([A-Z]{4}\d{5})\Z')


def check_app_title(title):
    if not isinstance(title, str) or not APP_TITLE.fullmatch(title) or title.startswith('NPXS'):
        raise GameServiceError('游戏编号无效（系统应用不能卸载）')
    return title


CHEAT_ROOT = '/data/etaHEN/cheats'


def install_timeout(size):
    """How long to wait for one PKG: at least 10 minutes, else ~2 MiB/s plus 5 minutes."""
    return max(600.0, (int(size or 0) / (2 << 20)) + 300.0)


def write_cheats(files, parsed):
    """Write parse_cheat_zip() output to etaHEN's folders through FileProxy.

    Returns {'written': [destination...], 'warnings': [...]}; one failed file
    becomes a warning, the rest are still written.
    """
    written, warnings = [], list(parsed.get('warnings') or [])
    made = set()
    for item in parsed.get('files') or []:
        fmt, name = item['format'], item['name']
        if fmt not in _CHEAT_FORMATS or '/' in name or name in ('', '.', '..'):
            continue
        folder = f'{CHEAT_ROOT}/{fmt}'
        for directory in ('/data/etaHEN', CHEAT_ROOT, folder):
            if directory in made:
                continue
            try:
                files.mkdir(directory)
            except Exception:
                pass            # usually "already exists"; a real problem shows on upload
            made.add(directory)
        data = item['data']
        try:
            files.upload(folder, name, iter((data,)), len(data), overwrite=True)
            written.append(f'{folder}/{name}')
        except Exception as exc:
            warnings.append(f'写入 {folder}/{name} 失败：{str(exc)[:160]}')
    return {'written': written, 'warnings': warnings,
            'note': '需要在 etaHEN 里重新加载金手指（或重启 etaHEN）后才会生效' if written else ''}


def _validate_local_source(path, extension=None):
    if not isinstance(path, str) or not path.startswith('/') or '://' in path:
        raise GameServiceError('源文件必须是本机绝对路径')
    if '\x00' in path or '..' in path.split('/') or posixpath.normpath(path) != path:
        raise GameServiceError('源文件路径不安全')
    if extension and not path.lower().endswith(extension):
        raise GameServiceError(f'安装源必须是 {extension} 文件')


def _normalized_member(name):
    if not isinstance(name, str) or '\x00' in name:
        return None, None
    name = name.replace('\\', '/')
    parts = [part for part in name.lstrip('/').split('/') if part not in ('', '.')]
    if '..' in parts:
        return None, None
    # Locate the etaHEN format directory anywhere in a wrapper archive.
    format_index = next((i for i, part in enumerate(parts) if part.lower() in _CHEAT_FORMATS), None)
    if format_index is not None and format_index + 1 < len(parts):
        fmt, filename = parts[format_index].lower(), parts[-1]
    else:
        filename = parts[-1] if parts else ''
        match = _CHEAT_EXT.search(filename)
        fmt = match.group(1).lower() if match else None
    if fmt not in _CHEAT_FORMATS or not filename or filename.startswith('.'):
        return None, None
    return fmt, filename


def _validate_cheat_name(filename, title=None, version=None):
    match = _TITLE_IN_NAME.search(filename)
    if not match:
        return False, '作弊文件名缺少有效游戏编号：' + filename
    found_title = match.group(0).upper()
    if title and found_title != str(title).upper():
        return False, f'作弊文件游戏编号 {found_title} 与所选 {title} 不一致：{filename}'
    if version:
        version = str(version)
        version_match = _VERSION_IN_NAME.search(filename[match.end():])
        if version_match and version_match.group(1) != version:
            return False, f'作弊文件版本 {version_match.group(1)} 与所选 {version} 不一致：{filename}'
    return True, None


def parse_cheat_files(files, title=None, version=None, max_files=256, max_bytes=16 << 20):
    """Normalize etaHEN cheat files from a mapping or iterable of pairs.

    The returned bytes are intentionally not uploaded.  Unknown wrappers and
    mismatched identities become warnings, while accepted files preserve their
    original bytes and filename.
    """
    if isinstance(files, dict):
        entries = files.items()
    else:
        entries = files
    result, warnings, total = [], [], 0
    for index, entry in enumerate(entries):
        if index >= max_files:
            warnings.append('作弊文件数量超过上限，剩余条目未读取')
            break
        try:
            name, payload = entry
        except (TypeError, ValueError):
            warnings.append('忽略格式无效的作弊文件条目')
            continue
        if not isinstance(payload, (bytes, bytearray)):
            warnings.append(f'忽略非字节作弊文件：{name}')
            continue
        if len(payload) > max_bytes or total + len(payload) > max_bytes:
            warnings.append(f'作弊文件超过大小上限，已忽略：{name}')
            continue
        fmt, filename = _normalized_member(name)
        if not fmt:
            warnings.append(f'忽略非 etaHEN 作弊文件：{name}')
            continue
        valid, warning = _validate_cheat_name(filename, title, version)
        if not valid:
            warnings.append(warning)
            continue
        total += len(payload)
        result.append({'format': fmt, 'name': filename, 'data': bytes(payload)})
    return {'files': result, 'warnings': warnings}


def parse_cheat_zip(source, title=None, version=None, max_zip_bytes=16 << 20,
                    max_member_bytes=4 << 20, max_files=256):
    """Parse bounded ZIP bytes (or a local path) using etaHEN's layout."""
    if isinstance(source, (str, os.PathLike)):
        _validate_local_source(os.fspath(source))
        with open(source, 'rb') as stream:
            source = stream.read(max_zip_bytes + 1)
    if not isinstance(source, (bytes, bytearray)) or len(source) > max_zip_bytes:
        raise GameServiceError('作弊 ZIP 超过大小上限')
    try:
        archive = zipfile.ZipFile(BytesIO(source))
    except (zipfile.BadZipFile, OSError) as exc:
        raise GameServiceError('作弊文件不是有效 ZIP') from exc
    entries, warnings = [], []
    infos = archive.infolist()
    if len(infos) > max_files:
        warnings.append('作弊文件数量超过上限，剩余条目未读取')
        infos = infos[:max_files]
    remaining = max_zip_bytes
    for info in infos:
        if info.is_dir() or info.file_size > max_member_bytes:
            warnings.append(f'忽略超过大小上限或目录条目：{info.filename}')
            continue
        if remaining <= 0:
            warnings.append('作弊文件解压总大小超过上限，剩余条目未读取')
            break
        cap = min(max_member_bytes, remaining)
        try:
            with archive.open(info, 'r') as member:
                data = member.read(cap + 1)
        except (OSError, RuntimeError, zipfile.BadZipFile):
            warnings.append(f'无法读取作弊文件：{info.filename}')
            continue
        if len(data) > cap:
            warnings.append(f'忽略超过大小上限的条目：{info.filename}')
            continue
        remaining -= len(data)
        entries.append((info.filename, data))
    result = parse_cheat_files(entries, title=title, version=version,
                               max_files=max_files, max_bytes=max_zip_bytes)
    result['warnings'] = warnings + result['warnings']
    return result


def plan_cheat_import(file_names, title, version=None, loader='etaHEN'):
    """Return an explicit FileProxy transfer plan; never claims auto-upload."""
    if str(loader).lower() != 'etahen':
        raise GameServiceError('仅支持 etaHEN 作弊加载器')
    if not TITLE.fullmatch(str(title)):
        raise GameServiceError('游戏编号无效')
    files, warnings = [], []
    for entry in file_names:
        name = entry.get('name') if isinstance(entry, dict) else entry
        fmt, filename = _normalized_member(name)
        if not fmt:
            warnings.append(f'忽略非 etaHEN 作弊文件：{name}')
            continue
        valid, warning = _validate_cheat_name(filename, title, version)
        if not valid:
            warnings.append(warning)
            continue
        files.append({'source': name, 'name': filename, 'format': fmt,
                      'destination': f'/data/etaHEN/cheats/{fmt}/{filename}'})
    warnings.append('需要通过现有 FileProxy 显式传输文件，并由调用方重新加载 etaHEN；本计划不会自动上传或刷新缓存')
    return {'loader': 'etaHEN', 'title': str(title), 'version': version,
            'files': files, 'warnings': warnings}




_DETAIL_STORAGE = {'internal': '内置存储', 'm2': 'M.2 存储', 'usb': 'USB 扩展存储', 'extended': '扩展存储'}

_PKG_ERROR_TEXTS = {
    'no_space': '主机存储空间不足',
    'bad_pkg': '不是有效的 PKG 文件',
    'source_unreachable': 'PS5 连不上本服务的 PKG 地址：检查 [network] host_ip 与防火墙',
    'source_failed': 'PS5 从本服务读取 PKG 失败',
    'source_changed': 'NAS 上的 PKG 在安装过程中被修改了',
}


def _usb_error(exc, prefix=''):
    text = str(exc)
    if getattr(exc, 'code', '') == 'outdated':
        text = '需要 PS5 上运行 tom-ps5-usbnet 0.4.0+：' + text
    return GameServiceError(prefix + text)


class GameServices:
    """Same interface as before, transported over tom-ps5-usbnet."""

    APPDB_CACHE_TTL = 30.0

    def __init__(self, usbnet, poll_interval=2.0, poll_timeout=300.0):
        self.usbnet = usbnet
        self.poll_interval = max(0.0, float(poll_interval))
        self.poll_timeout = max(0.1, float(poll_timeout))
        self._appdb_lock = threading.Lock()
        self._appdb_cache = {}     # (host, frozenset(missing)) -> (ts, list)

    def preflight(self, host, feature='apps'):
        try:
            self.usbnet.require(host, feature)
        except UsbnetError as exc:
            min_ver = '0.4.1+' if feature == 'pkg_url' else '0.4.0+'
            raise GameServiceError(f'需要 PS5 上运行 tom-ps5-usbnet {min_ver}：{exc}') from exc

    def register(self, host, game):
        title, path = game.get('title', ''), game.get('path', '')
        if not TITLE.fullmatch(title):
            raise GameServiceError('游戏编号无效，不能注册主屏幕图标')
        if (not isinstance(path, str) or not path.startswith(('/data/', '/mnt/ext', '/mnt/usb'))
                or '..' in path.split('/') or posixpath.normpath(path) != path
                or posixpath.basename(path) != title
                or not re.match(r'^/(?:data|mnt/(?:ext|usb)\d+)/', path)):
            raise GameServiceError('游戏最终路径必须是所选存储下的游戏编号目录')
        try:
            result = self.usbnet.request(host, 'POST', '/mgmt/apps/register', query={'path': path}, timeout=75)
        except UsbnetError as exc:
            if exc.code == 'installed':
                storage = _DETAIL_STORAGE.get(exc.detail, '扩展存储')
                raise GameServiceError(f'主机已经用 PKG 安装了 {title}（{storage}），不能再注册文件夹版本') from exc
            raise _usb_error(exc) from exc
        if result.get('title_id') != title:
            raise GameServiceError('注册返回的游戏编号与实际游戏不一致')
        return {'state': 'done', 'title': title, 'name': result.get('title_name') or game.get('name') or title,
                'path': path, 'used_nullfs': bool(result.get('used_nullfs'))}

    # -- installed titles, plus FW 13.x app.db additions --
    def _appdb_additions(self, host, listed, missing_dirs):
        """FW 13.x titles from homebrew installers have no /user/appmeta: find them in app.db."""
        cache_key = (host, frozenset(missing_dirs))
        now = time.monotonic()
        with self._appdb_lock:
            cached = self._appdb_cache.get(cache_key)
            if cached and now - cached[0] < self.APPDB_CACHE_TTL:
                return [dict(item) for item in cached[1]]
        try:
            main = self.usbnet.request(host, 'GET', '/mgmt/appdb', raw=True, limit=64 << 20, timeout=30)
        except UsbnetError as exc:
            logging.debug('app.db download failed: %s', exc)
            return None
        try:
            wal = self.usbnet.request(host, 'GET', '/mgmt/appdb', query={'part': 'wal'}, raw=True,
                                      limit=64 << 20, timeout=30)
        except UsbnetError as exc:
            if exc.status != 404:
                logging.debug('app.db-wal download failed: %s', exc)
            wal = None
        try:
            with tempfile.TemporaryDirectory() as folder:
                db_path = os.path.join(folder, 'app.db')
                with open(db_path, 'wb') as out:
                    out.write(main)
                if wal:
                    with open(os.path.join(folder, 'app.db-wal'), 'wb') as out:
                        out.write(wal)
                rows = []
                conn = sqlite3.connect(db_path)
                try:
                    tables = [r[0] for r in conn.execute(
                        "SELECT name FROM sqlite_master WHERE type='table'")]
                    for table in tables:
                        if not isinstance(table, str):
                            continue
                        quoted = table.replace('"', '""')
                        try:
                            columns = [r[1] for r in conn.execute(f'PRAGMA table_info("{quoted}")')]
                        except sqlite3.Error:
                            continue
                        if 'titleId' not in columns:
                            continue
                        name_col = next((c for c in ('appName', 'titleName', 'name', 'title_name', 'canonicalTitle')
                                         if c in columns), None)
                        select = '"titleId"' + (f', "{name_col}"' if name_col else '')
                        try:
                            for row in conn.execute(f'SELECT {select} FROM "{quoted}"'):
                                rows.append((row[0], row[1] if name_col and len(row) > 1 else None))
                        except sqlite3.Error:
                            continue
                finally:
                    conn.close()
        except (sqlite3.Error, OSError) as exc:
            logging.debug('app.db read failed: %s', exc)
            return None
        known = {t['title'] for t in listed}
        best_names = {}
        for title_id, name in rows:
            if not isinstance(title_id, str) or title_id in known:
                continue
            if not APP_TITLE.fullmatch(title_id) or title_id.startswith('NPXS'):
                continue
            if title_id not in missing_dirs:
                continue
            cleaned = str(name).strip() if name else ''
            if title_id not in best_names or (not best_names[title_id] and cleaned):
                best_names[title_id] = cleaned
        additions = [
            {'title': title_id, 'name': cleaned or title_id, 'origin': 'pkg',
             'source': '', 'image_backed': False, 'system': False}
            for title_id, cleaned in best_names.items()
        ]
        with self._appdb_lock:
            if len(self._appdb_cache) > 16:
                self._appdb_cache.clear()
            self._appdb_cache[cache_key] = (time.monotonic(), [dict(item) for item in additions])
        return additions

    def installed(self, host):
        """Titles on the console now: [{title, name, origin, source, system}].

        origin is 'registered' (a folder game registered through usbnet; source is its folder,
        or a ShadowMount+ image mount when image_backed), 'pkg' (installed by Sony's
        installer) or 'system'.
        """
        try:
            result = self.usbnet.request(host, 'GET', '/mgmt/apps', timeout=30)
        except UsbnetError as exc:
            raise _usb_error(exc) from exc
        titles = []
        for item in result.get('titles') or []:
            if not isinstance(item, dict) or not isinstance(item.get('title_id'), str):
                continue
            titles.append({'title': item['title_id'], 'name': str(item.get('title_name') or ''),
                           'origin': str(item.get('origin') or ''), 'source': str(item.get('source') or ''),
                           'image_backed': bool(item.get('image_backed')),
                           'system': bool(item.get('system')) or item['title_id'].startswith('NPXS')})
        incomplete = bool(result.get('incomplete'))
        app_dirs = set(result.get('app_dirs') or [])
        known_ids = {t['title'] for t in titles}
        missing_dirs = {tid for tid in app_dirs
                        if isinstance(tid, str) and APP_TITLE.fullmatch(tid)
                        and not tid.startswith('NPXS') and tid not in known_ids}
        if missing_dirs:
            additions = self._appdb_additions(host, titles, missing_dirs)
            if additions is None:
                incomplete = True
            else:
                titles.extend(additions)
        return {'titles': titles, 'incomplete': incomplete, 'registered_unavailable': False}

    def unregister(self, host, title):
        """Remove a title's home-screen entry; for a PKG install this is Sony's uninstall."""
        check_app_title(title)
        try:
            result = self.usbnet.request(host, 'POST', '/mgmt/apps/unregister',
                                         query={'title_id': title, 'registration_only': 0}, timeout=600)
        except UsbnetError as exc:
            if exc.code == 'uninstall_refused':
                return {'refused': True, 'rc': exc.detail, 'still_present': None}
            raise _usb_error(exc) from exc
        return {'refused': bool(result.get('sony_uninstall_refused')),
                'rc': str(result.get('sony_uninstall_rc') or ''),
                'still_present': result.get('still_present') if isinstance(result.get('still_present'), bool) else None}

    def saves(self, host, title):
        """Save folders of one title, for every user on the console."""
        check_app_title(title)
        try:
            result = self.usbnet.request(host, 'GET', '/mgmt/saves', query={'title_id': title}, timeout=30)
        except UsbnetError as exc:
            raise _usb_error(exc) from exc
        found = []
        for item in result.get('saves') or []:
            path = item.get('path') if isinstance(item, dict) else None
            match = SAVE_PATH.fullmatch(path) if isinstance(path, str) else None
            if match and match.group(1) == title and item.get('title_id') in (title, None):
                found.append({'path': path, 'size': int(item.get('size') or 0), 'user': item.get('user_id')})
        return {'saves': found, 'truncated': bool(result.get('truncated'))}

    def delete_save(self, host, path, title):
        match = SAVE_PATH.fullmatch(path) if isinstance(path, str) else None
        if not match or match.group(1) != check_app_title(title):
            raise GameServiceError('只能删除这个游戏自己的存档文件夹')
        try:
            self.usbnet.request(host, 'POST', '/mgmt/saves/delete', query={'path': path}, timeout=600)
        except UsbnetError as exc:
            raise _usb_error(exc) from exc

    def package_install(self, host, source, timeout=None, progress=None, cancel=None, name=None):
        """Install one PKG from a URL served by this host and wait for the verdict.

        source: {'url': 'http://...'} — the console reads the package with Range
        requests. timeout: seconds to wait (default poll_timeout); progress(status)
        is called with every status; cancel (threading.Event) stops the job.
        """
        if not (isinstance(source, dict) and set(source) == {'url'}):
            raise GameServiceError('安装源必须是本服务提供的 http 地址')
        url = source['url']
        if not isinstance(url, str) or not re.fullmatch(r'http://[0-9.]+:\d+/[A-Za-z0-9_./-]+', url):
            raise GameServiceError('安装源地址无效')
        form = {'url': url}
        if name:
            form['name'] = str(name)[:255]
        try:
            self.usbnet.request(host, 'POST', '/mgmt/pkg/install', form=form, timeout=75)
        except UsbnetError as exc:
            if exc.code in ('busy', 'job_running'):
                return {'state': 'conflict', 'error_code': 'busy',
                        'error': 'PS5 上的 tom-ps5-usbnet 正在执行另一个任务'}
            if exc.code == 'bad_url':
                raise GameServiceError('安装源地址无效') from exc
            raise _usb_error(exc) from exc
        deadline = time.monotonic() + (self.poll_timeout if timeout is None else max(0.0, float(timeout)))
        cancel_deadline = None
        # One dropped poll must not kill the install: the console keeps going
        # while the network recovers. Only sustained failures give up.
        poll_failures = 0
        while True:
            if cancel is not None and cancel.is_set() and cancel_deadline is None:
                self._cancel_job(host)
                cancel_deadline = time.monotonic() + 30.0
            try:
                status = self.usbnet.request(host, 'GET', '/fs/job', timeout=20)
                poll_failures = 0
            except UsbnetError as exc:
                if exc.code in ('unreachable', 'failed', 'timeout'):
                    poll_failures += 1
                    if poll_failures <= 5:
                        if self.poll_interval:
                            if cancel is not None and not cancel.is_set():
                                cancel.wait(self.poll_interval)
                            else:
                                time.sleep(self.poll_interval)
                        continue
                    return {'state': 'failed', 'error_code': 'status_failed',
                            'error': '无法读取主机的安装进度，安装可能仍在继续'}
                raise _usb_error(exc) from exc
            state = str(status.get('state') or '')
            kind = str(status.get('kind') or '')
            detail = str(status.get('detail') or '')
            done_bytes = int(status.get('done') or 0)
            if progress is not None and kind == 'pkg':
                if state == 'running' and detail == 'promoting':
                    phase = 'install'
                elif state == 'running' and done_bytes > 0:
                    phase = 'transfer'
                elif state == 'running':
                    phase = 'prepare'
                else:
                    phase = 'verify'
                try:
                    progress({'state': state, 'phase': phase, 'done': done_bytes,
                              'total': int(status.get('total') or 0), 'detail': detail,
                              'error': str(status.get('error') or '')})
                except Exception:
                    pass
            if kind == 'pkg' and state and state != 'running':
                if state == 'done':
                    result = dict(status)
                    result.update(state='done', verdict='installed')
                    return result
                if state == 'canceled':
                    return {'state': 'canceled', 'error_code': 'canceled', 'error': '安装已取消'}
                error_code = str(status.get('error') or 'install_failed')
                sony_code = pkg_ref.parse_code(detail)
                text = _PKG_ERROR_TEXTS.get(error_code)
                if text is None:
                    text = pkg_ref.refusal_text(sony_code)
                elif sony_code:
                    text += f'（0x{sony_code:08X}）'
                if not text:
                    if error_code == 'install_refused':
                        text = f'主机安装器拒绝了这个 PKG（{detail}）' if detail else '主机安装器拒绝了这个 PKG'
                    else:
                        text = f'安装失败（{error_code}）'
                return {'state': 'failed', 'error_code': error_code, 'error': text,
                        'sony_code': f'0x{sony_code:08X}' if sony_code else ''}
            if cancel_deadline is not None and time.monotonic() >= cancel_deadline:
                return {'state': 'canceled', 'error_code': 'canceled', 'error': '已取消'}
            if time.monotonic() >= deadline:
                self._cancel_job(host)
                return {'state': 'failed', 'error_code': 'timeout', 'error': '安装超时，已请求主机停止'}
            if self.poll_interval:
                if cancel is not None and not cancel.is_set():
                    cancel.wait(self.poll_interval)
                else:
                    time.sleep(self.poll_interval)

    def _cancel_job(self, host):
        try:
            self.usbnet.request(host, 'POST', '/fs/cancel', timeout=20)
        except UsbnetError:
            pass
