"""Console-facing API: PS5 host control (/api/ps5*) and file manager (/api/files*).

Kept apart from server.py so the routing table there stays readable; the admin
handler only forwards paths that start with /api/ps5 or /api/files.
"""
import ipaddress
import json
import logging
import os
import posixpath
import shutil
import threading
import urllib.parse

import archive
from cheats_manager import CHEAT_ZIP_MAX, CheatsManager
from files import FileServiceError, FileProxy
from nas import NasError, NasStore, SecretBox, TransferManager, check_connection, check_file_name, \
    clean_path, client_for, copy_path, folder_size, make_dir, move_path, put_file, remove_path, \
    smb_available, unrar_engine_available
from nas_library import NasLibrary
from notify import Notifier, NotifyStore
from power import PairingStore, PowerError, PowerManager
from game_services import GameServices, parse_cheat_zip, write_cheats
from game_sources import plan_sources
from library import Library, LibraryError
from migrate import MIGRATE_LIMIT, migration_target
from uninstall import UNINSTALL_LIMIT
from pkg_host import PkgHost
from profile import NP_PAYLOAD_MAX, ProfileManager
from ps5 import ConsoleError, HostManager
from ps5_services import PortScanner
from save_auto import SaveAutoBackup, probe_running_game
from saves_manager import SavesManager
from telemetry import ConsoleTelemetry
from engine_telemetry import EngineTelemetry
from usbnet import UsbnetClient

MAX_JSON = 32 * 1024
CHUNK = 64 * 1024


class ConsoleAPI:
    def __init__(self, settings, catalog, autoscan=False):
        self.settings = settings
        self.ps5 = HostManager(settings, catalog)
        self.files = FileProxy(settings.subnet, port=settings.file_port,
                               ftp_port=getattr(settings, 'ftp_port', 2120),
                               space_port=getattr(settings, 'space_port', 8888),
                               read_roots=getattr(settings, 'backup_roots', ()))
        self.state_path = settings.data_dir / 'console.json'
        self._restore()
        self.enabled = settings.ps5_control
        self.file_manager = settings.file_manager
        self.nas = NasStore(settings.data_dir / 'nas.json',
                            getattr(settings, 'secret_key_path', None))
        self.nas_probe_lock = threading.Lock()
        self.nas_probing = set()
        self.nas_probe_after = {}
        self.usbnet = UsbnetClient(candidates=self._usbnet_candidates)
        self.files.usbnet = self.usbnet
        self.game_services = GameServices(self.usbnet)
        # Started on the first PKG install; reachable only by the console and this host.
        host_ip = getattr(settings, 'host_ip', '') or '127.0.0.1'
        self.pkg_host = PkgHost(host_ip, getattr(settings, 'pkg_port', 8090), self.nas, client_for)
        self.transfers = TransferManager(self.nas, self.files, work_dir=settings.data_dir / 'extract',
                                         game_services=self.game_services, host=self.files.host,
                                         state_path=settings.data_dir / 'transfers.json',
                                         retries=getattr(settings, 'transfer_retries', 3),
                                         pkg_host=self.pkg_host)
        self.power = PowerManager(self.usbnet, PairingStore(settings.data_dir / 'rp-pairings.json', self.nas.box),
                                  self.ps5.validate_ip)
        # titles is attached by the server once its TitleCatalog exists.
        self.library = Library(self.files, settings.data_dir,
                               getattr(settings, 'game_dirs', None) or ('games', 'homebrew', 'etaHEN/games'))
        self.nas_library = NasLibrary(self.nas, client_for, settings.data_dir)
        # Channel secrets share the NAS key (and its backup / restore).
        self.notify_store = NotifyStore(settings.data_dir / 'notify.json', self.nas.box)
        self.notifier = Notifier(self.notify_store, state_path=settings.data_dir / 'notify-state.json')
        self.port_scanner = PortScanner(self.ps5.validate_ip, usbnet=self.usbnet)
        self.telemetry = ConsoleTelemetry(self.usbnet, files=self.files, library=self.library,
                                          data_dir=settings.data_dir, engine=EngineTelemetry())
        self.cheats = CheatsManager(self.files, self.nas, settings.data_dir)
        self.saves = SavesManager(self.usbnet, self.nas, settings.data_dir,
                                  ftp_port=getattr(settings, 'ftp_port', 2120))
        self.saves_auto = SaveAutoBackup(
            self.saves,
            host_provider=lambda: self._save_host('', required=False),
            probe=self._probe_save_game,
        )
        self.profile = ProfileManager(self.usbnet, settings.data_dir, self.ps5.validate_ip,
                                      repo_dir=getattr(settings, 'repo_dir', None),
                                      elf_port=getattr(settings, 'elf_port', 9021))
        self.transfers.listeners.append(self.notifier.job_finished)
        self.transfers.listeners.append(self._migrated)
        if self.files.host:
            self.ps5.discovery.remember_known(self.files.host)
        if autoscan and self.enabled:
            # The discovery cache is in memory; without this the host list is
            # empty after every restart until someone presses "rescan".
            extra = [self.files.host] if self.files.host else []
            self.ps5.discovery.scan_in_background(extra)

    def _usbnet_candidates(self):
        """Alternate addresses of the same console: FileProxy's host first, then known hosts and USB peers."""
        hosts = []
        if self.files.host:
            hosts.append(self.files.host)
        for host in self.ps5.discovery.snapshot().get('hosts') or []:
            usb = host.get('usbnet') if isinstance(host.get('usbnet'), dict) else {}
            for ip in (usb.get('ip'), host.get('ip')):
                if ip:
                    hosts.append(str(ip))
        valid, seen = [], set()
        for ip in hosts:
            try:
                clean = self.ps5.validate_ip(ip)
            except (ValueError, TypeError):
                continue
            if clean not in seen:
                seen.add(clean)
                valid.append(clean)
        return valid

    def _resolve_host(self, requested, required=False):
        """Validate a caller-supplied PS5 host (or fall back to the configured file host)."""
        raw = requested if requested is not None and str(requested).strip() else self.files.host
        if not raw:
            if required:
                raise ValueError('请先选择或配置 PS5 主机地址')
            return ''
        return self.ps5.validate_ip(raw)

    def _restore(self):
        try:
            saved = json.loads(self.state_path.read_text())
        except (OSError, ValueError):
            return
        host = saved.get('files_host')
        if host:
            try:
                self.files.host = str(ipaddress.IPv4Address(host))
            except ValueError:
                pass

    def _sync_files_host(self):
        self.transfers.host = self.files.host
        self.library.forget()
        self.usbnet.forget()

    def set_files_host(self, host):
        """Select the PS5 file host (from a backup); must be an IPv4 address."""
        clean = self.ps5.validate_ip(host)
        self.files.configure(clean)
        self.ps5.discovery.remember_known(clean)
        self._sync_files_host()
        self._remember()

    def _remember(self):
        payload = json.dumps({'files_host': self.files.host}).encode()
        tmp = self.state_path.with_suffix('.tmp')
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, 'wb') as handle:
            handle.write(payload)
        os.replace(tmp, self.state_path)

    # ---------- helpers ----------
    def _json_body(self, handler):
        if handler.headers.get('Transfer-Encoding'):
            raise ValueError('不支持分块请求')
        length = int(handler.headers.get('Content-Length', '0') or 0)
        if not 0 < length <= MAX_JSON:
            raise ValueError('请求大小必须在 1–32768 字节之间')
        body = json.loads(handler.rfile.read(length) or b'{}')
        if not isinstance(body, dict):
            raise ValueError('请求必须是 JSON 对象')
        return body

    def _query(self, handler):
        return urllib.parse.parse_qs(urllib.parse.urlsplit(handler.path).query)

    def _arg(self, handler, key, default=''):
        return (self._query(handler).get(key) or [default])[0]

    def _fail(self, handler, exc):
        if isinstance(exc, (ValueError, KeyError, TypeError)):
            handler.send_body(400, {'error': str(exc) or '请求参数不正确'})
        elif isinstance(exc, FileServiceError):
            # Keep "already exists" / "not found" distinguishable for the page.
            status = exc.status if exc.status in (404, 409) else 502
            handler.send_body(status, {'error': str(exc),
                                       **({'code': 'exists'} if status == 409 else {})})
        elif isinstance(exc, ConsoleError):
            handler.send_body(502, {'error': str(exc)})
        elif isinstance(exc, PowerError):
            handler.send_body(502, {'error': str(exc)})
        elif isinstance(exc, NasError):
            # Never 401 here: the page treats 401 as "admin session expired".
            status = 404 if exc.status == 404 else 409 if exc.status == 409 else 400 if exc.status == 403 else 502
            handler.send_body(status, {'error': str(exc),
                                       **({'code': 'exists'} if status == 409 else {})})
        else:
            logging.exception('console api failed')
            handler.send_body(500, {'error': '操作失败，请检查服务日志'})

    def _disabled(self, handler, path):
        if path.startswith(('/api/nas', '/api/transfers')) and not self.file_manager:
            handler.send_body(403, {'error': 'PS5 文件管理已在配置中关闭（[ps5] file_manager）'})
            return True
        if path.startswith('/api/ps5') and not self.enabled:
            handler.send_body(403, {'error': 'PS5 主机控制已在配置中关闭（[ps5] control）'})
            return True
        if path.startswith(('/api/files', '/api/library', '/api/cheats', '/api/saves')) and not self.file_manager:
            handler.send_body(403, {'error': 'PS5 文件管理已在配置中关闭（[ps5] file_manager）'})
            return True
        return False

    # ---------- GET ----------
    # Answered even when [ps5] control is off ('/api/ps5' reports it disabled).
    _GET_ALWAYS = frozenset(('/api/ps5', '/api/ps5/power', '/api/ps5/progress'))
    GET_ROUTES = {
        '/api/ps5': '_get_ps5',
        '/api/ps5/power': '_get_power',
        '/api/ps5/progress': '_get_progress',
        '/api/ps5/services': '_get_ps5_services',
        '/api/ps5/telemetry': '_get_ps5_telemetry',
        '/api/ps5/telemetry/cover': '_get_ps5_telemetry_cover',
        '/api/ps5/profile': '_get_ps5_profile',
        '/api/files/info': '_get_files_info',
        '/api/files/download': '_get_download',
        '/api/files/tar': '_get_tar',
        '/api/files/volumes': '_get_volumes',
        '/api/files/list': '_get_list',
        '/api/files/size': '_get_size',
        '/api/files/job': '_get_job',
        '/api/nas': '_get_nas',
        '/api/nas/archive': '_get_nas_archive',
        '/api/nas/plan': '_get_nas_plan',
        '/api/nas/list': '_get_nas_list',
        '/api/nas/download': '_get_nas_download',
        '/api/nas/size': '_get_nas_size',
        '/api/transfers': '_get_transfers',
        '/api/library': '_get_library',
        '/api/library/nas': '_get_library_nas',
        '/api/library/nas/size': '_get_library_nas_size',
        '/api/library/nas/icon': '_get_library_nas_icon',
        '/api/library/size': '_get_library_size',
        '/api/library/icon': '_get_library_icon',
        '/api/library/apps': '_get_library_apps',
        '/api/files/transfers': '_get_file_transfers',
        '/api/cheats': '_get_cheats',
        '/api/cheats/detail': '_get_cheats_detail',
        '/api/cheats/repos': '_get_cheats_repos',
        '/api/cheats/nas-backups': '_get_cheats_nas_backups',
        '/api/cheats/download': '_get_cheats_download',
        '/api/cheats/config': '_get_cheats_config',
        '/api/saves': '_get_saves',
        '/api/saves/files': '_get_saves_files',
        '/api/saves/download': '_get_saves_download',
        '/api/saves/nas-backups': '_get_saves_nas_backups',
        '/api/saves/jobs': '_get_saves_jobs',
        '/api/saves/config': '_get_saves_config',
        '/api/saves/auto': '_get_saves_auto',
    }

    def handle_get(self, handler):
        """True when answered; False for an unknown path (the caller answers 404)."""
        path = urllib.parse.urlsplit(handler.path).path
        if not handler.require_session():
            return True
        try:
            name = self.GET_ROUTES.get(path)
            if path not in self._GET_ALWAYS:
                if path == '/api/files/info' and not self.file_manager:
                    handler.send_body(200, {'configured': False, 'enabled': False, 'hosts': [],
                                            'error': 'PS5 文件管理已在配置中关闭'})
                    return True
                if self._disabled(handler, path):
                    return True
            if name is None:
                return False
            result = getattr(self, name)(handler)
            return True if result is None else result
        except Exception as exc:  # every failure must still answer the browser
            self._fail(handler, exc)
            return True

    def _get_ps5(self, handler):
        if not self.enabled:
            handler.send_body(200, {'hosts': [], 'discovery': {'enabled': False}})
            return
        handler.send_body(200, self._with_power(self.ps5.overview()))

    def _get_power(self, handler):
        handler.send_body(200, self.power.status(self._arg(handler, 'ip')))

    def _get_progress(self, handler):
        handler.send_body(200, {'progress': self.ps5.progress(self._arg(handler, 'ip'))})

    def _primary_host(self, requested=''):
        if requested:
            return self.ps5.validate_ip(requested)
        snap = self.ps5.discovery.snapshot()
        hosts = snap.get('hosts') or []
        online = [h['ip'] for h in hosts if h.get('pldmgr') or h.get('elfldr')]
        if online:
            return online[0]
        if self.files.host:
            return self.files.host
        if hosts:
            return hosts[0]['ip']
        known = list(self.ps5.discovery.known)
        return known[0] if known else ''

    _TERMINAL_STATES = frozenset(('done', 'done_with_warnings', 'failed', 'fail', 'canceled', 'cancelled', 'idle'))

    def _transfer_busy(self):
        return any(job.get('state') not in self._TERMINAL_STATES for job in self.transfers.snapshot())

    def _get_ps5_services(self, handler):
        ip = self._primary_host(self._arg(handler, 'ip'))
        if not ip:
            handler.send_body(200, {'host': '', 'online': False, 'services': [], 'scanned_ports': 0, 'cached': False})
            return
        force = self._arg(handler, 'force') in ('1', 'true', 'yes')
        if not force and self._transfer_busy():
            with self.port_scanner.lock:
                cached = self.port_scanner.cache.get(ip)
            payload = dict(cached['data']) if cached else {'host': ip, 'online': False, 'services': [], 'scanned_ports': 0}
            payload.update(cached=True, skipped_busy=True)
            handler.send_body(200, payload)
            return
        running = None
        try:
            host_snap = self.ps5.cached_host(ip) if hasattr(self.ps5, 'cached_host') else None
            if isinstance(host_snap, dict) and isinstance(host_snap.get('running'), list):
                running = host_snap['running']
        except Exception:
            running = None
        handler.send_body(200, self.port_scanner.scan(ip, force=force, running_processes=running))

    def _get_ps5_telemetry(self, handler):
        ip = self._primary_host(self._arg(handler, 'ip'))
        if not ip:
            handler.send_body(200, {'host': '', 'usbnet_available': False, 'has_hw': False,
                                    'cpu': {}, 'memory': {}, 'volumes': [], 'game': {'running': False}})
            return
        force = self._arg(handler, 'force') in ('1', 'true', 'yes')
        if not force and self._transfer_busy():
            with self.telemetry.lock:
                cached = self.telemetry.cache.get(ip)
            payload = dict(cached['data']) if cached else {
                'host': ip, 'usbnet_available': True, 'has_hw': False,
                'cpu': {}, 'memory': {}, 'volumes': [], 'game': {'running': False},
            }
            payload.update(cached=True, skipped_busy=True)
            handler.send_body(200, payload)
            return
        power_info = None
        for host in self.ps5.discovery.snapshot().get('hosts') or []:
            if host.get('ip') == ip:
                power_info = host.get('power')
                break
        handler.send_body(200, self.telemetry.collect(ip, validate_ip=self.ps5.validate_ip,
                                                      power_info=power_info, force=force))

    def _get_ps5_telemetry_cover(self, handler):
        try:
            data, etag, ctype = self.telemetry.cover(self._arg(handler, 'title'))
        except (ValueError, FileNotFoundError) as exc:
            handler.send_body(404, {'error': str(exc)})
            return
        if _etag_matches(handler.headers.get('If-None-Match'), etag):
            handler.send_body(304, b'', ctype=ctype, cache='private, max-age=86400', etag=etag)
            return
        handler.send_body(200, data, ctype=ctype, cache='private, max-age=86400', etag=etag)

    def _get_ps5_profile(self, handler):
        ip = self._primary_host(self._arg(handler, 'ip'))
        if not ip:
            handler.send_body(200, {'ok': False, 'host': '', 'slots': [], 'users': [],
                                    'payload': self.profile.payload_status(),
                                    'error': '请先选择一台在线的 PS5 主机'})
            return
        handler.send_body(200, self.profile.inspect(ip))

    def _get_files_info(self, handler):
        handler.send_body(200, {**self.files.info(), 'enabled': True, 'hosts': self._known_hosts()})

    def _get_download(self, handler):
        target = self._arg(handler, 'path')
        return self._stream(handler, lambda: self.files.stream(target),
                            _basename(target, 'download.bin'), 'application/octet-stream')

    def _get_tar(self, handler):
        target = self._arg(handler, 'path')
        return self._stream(handler, lambda: self.files.stream_folder(target),
                            _basename(target, 'folder') + '.tar', 'application/x-tar')

    def _get_volumes(self, handler):
        handler.send_body(200, self.files.volumes())

    def _get_list(self, handler):
        handler.send_body(200, self.files.list(self._arg(handler, 'path', '/data')))

    def _get_size(self, handler):
        handler.send_body(200, self.files.folder_size(self._arg(handler, 'path', '/data')))

    def _get_job(self, handler):
        handler.send_body(200, self.files.job())

    def _get_nas(self, handler):
        connections = self.nas.list_public()
        self._queue_unchecked_nas_probes(connections)
        handler.send_body(200, {'connections': connections,
                                'protocols': {'webdav': True, 'smb': smb_available(), 'ftp': True},
                                'encryption': SecretBox.available(),
                                'archive': archive.available() or unrar_engine_available(),
                                'unrar': unrar_engine_available(),
                                # [ps5] backup_roots: read-only extra sources offered in the backup dialog.
                                'backup_roots': list(getattr(self.files, 'read_roots', ()))})

    def _queue_unchecked_nas_probes(self, connections):
        """Start one background write probe per connection that has none yet."""
        import time
        now = time.monotonic()
        for item in connections:
            if item.get('write_checked'):
                continue
            ident = item.get('id')
            if not ident:
                continue
            with self.nas_probe_lock:
                if ident in self.nas_probing or now < self.nas_probe_after.get(ident, 0.0):
                    continue
                self.nas_probing.add(ident)

            def run(nas_id=ident):
                try:
                    result = self._probe_nas(nas_id)
                    if not result or result.get('write') == 'failed':
                        with self.nas_probe_lock:
                            self.nas_probe_after[nas_id] = time.monotonic() + 60.0
                    else:
                        with self.nas_probe_lock:
                            self.nas_probe_after.pop(nas_id, None)
                finally:
                    with self.nas_probe_lock:
                        self.nas_probing.discard(nas_id)

            threading.Thread(target=run, name='nas-write-probe', daemon=True).start()

    def _probe_nas(self, nas_id):
        """Probe one saved connection and remember whether the NAS allows writing."""
        try:
            config = self.nas.get(nas_id)
        except NasError:
            return None
        try:
            result = check_connection(config)
        except NasError as exc:
            self.nas.record_write(nas_id, False, f'无法连接 NAS：{exc}'[:300], checked=False)
            return {'ok': False, 'write': 'failed', 'write_error': str(exc)[:300]}
        writable = result.get('write') == 'ok'
        self.nas.record_write(nas_id, writable, result.get('write_error') or '', checked=True)
        return result

    def _get_nas_archive(self, handler):
        handler.send_body(200, self.transfers.inspect_archive(
            self._arg(handler, 'id'), self._arg(handler, 'path', '')))

    def _plan(self, nas_id, paths):
        config = self.nas.get(nas_id)
        if not isinstance(paths, list) or not 0 < len(paths) <= 200:
            raise ValueError('请选择 1–200 个 NAS 文件或文件夹')
        client = client_for(config)
        try:
            return plan_sources(client, paths)
        finally:
            client.close()

    def _get_nas_plan(self, handler):
        query = self._query(handler)
        plan = self._plan((query.get('id') or [''])[0], query.get('paths') or [])
        plan['engine'] = {'package': self.pkg_host.enabled}
        handler.send_body(200, plan)

    def _get_nas_list(self, handler):
        config = self.nas.get(self._arg(handler, 'id'))
        target = clean_path(self._arg(handler, 'path', '/'))
        client = client_for(config)
        try:
            entries = client.list(target)
        finally:
            client.close()
        entries.sort(key=lambda item: (not item['dir'], item['name'].lower()))
        handler.send_body(200, {'path': target, 'entries': entries})

    def _get_nas_size(self, handler):
        config = self.nas.get(self._arg(handler, 'id'))
        target = clean_path(self._arg(handler, 'path', '/'))
        client = client_for(config)
        try:
            info = client.stat(target)
            if info.get('dir'):
                result = folder_size(client, target)
            else:
                result = {'path': target, 'size': int(info.get('size') or 0), 'files': 1, 'folders': 0}
        finally:
            client.close()
        handler.send_body(200, result)

    def _get_nas_download(self, handler):
        config = self.nas.get(self._arg(handler, 'id'))
        target = clean_path(self._arg(handler, 'path'))
        client = client_for(config)
        try:
            info = client.stat(target)
            if info.get('dir'):
                raise ValueError('只能下载文件，不能下载文件夹')
            reader = client.open(target)
        except Exception:
            client.close()
            raise
        known = int(info.get('size') or 0)
        filename = _basename(target, 'download.bin')
        headers_sent = False
        try:
            handler.send_response(200)
            handler.send_header('Content-Type', 'application/octet-stream')
            handler.send_header('Content-Disposition', _disposition(filename))
            handler.send_header('Cache-Control', 'no-store')
            handler.send_header('X-Content-Type-Options', 'nosniff')
            handler.send_header('Content-Length', str(known))
            handler.end_headers()
            headers_sent = True
            sent = 0
            while True:
                chunk = reader.read(CHUNK)
                if not chunk:
                    break
                handler.wfile.write(chunk)
                sent += len(chunk)
            if sent != known:
                handler.close_connection = True
        except Exception as exc:
            if not headers_sent:
                raise
            logging.info('NAS download interrupted: %s', exc)
            handler.close_connection = True
        finally:
            try:
                reader.close()
            except Exception:
                pass
            client.close()
        return True

    def _get_library(self, handler):
        refresh = self._arg(handler, 'refresh') in ('1', 'true', 'yes')
        handler.send_body(200, self.library.scan(refresh=refresh))

    def _get_library_apps(self, handler):
        """What the console's tom-ps5-usbnet says is installed; never fails the page when it is away."""
        host = self._arg(handler, 'host') or self.files.host
        if not host:
            handler.send_body(200, {'available': False, 'error': '还没有选择 PS5 主机', 'titles': []})
            return
        try:
            result = self.game_services.installed(self.ps5.validate_ip(host))
            handler.send_body(200, {'available': True, 'error': '', **result})
        except Exception as exc:
            handler.send_body(200, {'available': False, 'error': str(exc)[:300], 'titles': []})

    def _get_library_size(self, handler):
        handler.send_body(200, self.library.size(self._arg(handler, 'path')))

    def _get_library_icon(self, handler):
        try:
            data, etag, ctype = self.library.icon(self._arg(handler, 'path'))
        except LibraryError as exc:
            handler.send_body(404, {'error': str(exc)})
            return
        if _etag_matches(handler.headers.get('If-None-Match'), etag):
            handler.send_body(304, b'', ctype=ctype, cache='private, max-age=86400', etag=etag)
            return
        handler.send_body(200, data, ctype=ctype, cache='private, max-age=86400', etag=etag)

    def _get_library_nas(self, handler):
        nas_id = self._arg(handler, 'id')
        if not nas_id:
            raise ValueError('请选择 NAS 连接')
        refresh = self._arg(handler, 'refresh') in ('1', 'true', 'yes')
        handler.send_body(200, self.nas_library.scan(
            nas_id, self._arg(handler, 'path', ''), refresh=refresh))

    def _get_library_nas_size(self, handler):
        nas_id = self._arg(handler, 'id')
        if not nas_id:
            raise ValueError('请选择 NAS 连接')
        handler.send_body(200, self.nas_library.size(nas_id, self._arg(handler, 'path')))

    def _get_library_nas_icon(self, handler):
        try:
            data, etag, ctype = self.nas_library.icon(
                self._arg(handler, 'id'), self._arg(handler, 'path'))
        except (LibraryError, NasError) as exc:
            handler.send_body(404, {'error': str(exc)})
            return
        if _etag_matches(handler.headers.get('If-None-Match'), etag):
            handler.send_body(304, b'', ctype=ctype, cache='private, max-age=86400', etag=etag)
            return
        handler.send_body(200, data, ctype=ctype, cache='private, max-age=86400', etag=etag)

    def _get_transfers(self, handler):
        handler.send_body(200, {'jobs': self.transfers.snapshot()})

    def _get_file_transfers(self, handler):
        handler.send_body(200, self.files.transfers())

    def _save_host(self, requested, required=True):
        raw = str(requested or '').strip()
        if raw:
            return self.ps5.validate_ip(raw)
        host = self.files.host or self._primary_host()
        if not host:
            if required:
                raise ValueError('请先选择或配置 PS5 主机地址')
            return ''
        return self.ps5.validate_ip(host)

    def _probe_save_game(self, host):
        return probe_running_game(self.usbnet, host)

    def _auto_status(self):
        scheduler = getattr(self, 'saves_auto', None)
        if scheduler is None:
            return {
                'enabled': False, 'host': '', 'probe_ok': False, 'host_state': '',
                'game_running': '', 'pending': 0, 'last': None, 'next_run': None,
                'next_run_due': False,
            }
        return scheduler.status()

    def _installed_title_ids(self):
        """Best-effort set of installed title IDs on the console for filtering online cheats."""
        titles = set()
        if self.files.host:
            try:
                scan = self.library.scan()
                for game in scan.get('games') or []:
                    tid = str(game.get('title') or '').upper()
                    if tid:
                        titles.add(tid)
            except Exception:
                pass
        host = self._save_host('', required=False)
        if host:
            try:
                installed = self.game_services.installed(host) or {}
                items = installed.get('titles') if isinstance(installed, dict) else installed
                for app in items or []:
                    if not isinstance(app, dict):
                        continue
                    tid = str(app.get('title') or app.get('title_id') or '').upper()
                    if tid:
                        titles.add(tid)
            except Exception:
                pass
        return titles

    def _send_attachment_bytes(self, handler, data, filename, ctype='application/zip'):
        handler.send_response(200)
        handler.send_header('Content-Type', ctype)
        handler.send_header('Content-Disposition', _disposition(filename))
        handler.send_header('Cache-Control', 'no-store')
        handler.send_header('X-Content-Type-Options', 'nosniff')
        handler.send_header('Content-Length', str(len(data)))
        handler.end_headers()
        try:
            handler.wfile.write(data)
        except OSError:
            handler.close_connection = True
        return True

    def _send_attachment_file(self, handler, file_path, filename, ctype='application/zip'):
        length = os.path.getsize(file_path)
        handler.send_response(200)
        handler.send_header('Content-Type', ctype)
        handler.send_header('Content-Disposition', _disposition(filename))
        handler.send_header('Cache-Control', 'no-store')
        handler.send_header('X-Content-Type-Options', 'nosniff')
        handler.send_header('Content-Length', str(length))
        handler.end_headers()
        sent = 0
        try:
            with open(file_path, 'rb') as stream:
                while True:
                    chunk = stream.read(CHUNK)
                    if not chunk:
                        break
                    handler.wfile.write(chunk)
                    sent += len(chunk)
        except OSError:
            handler.close_connection = True
        if sent != length:
            handler.close_connection = True
        return True

    def _get_cheats(self, handler):
        if not self.files.host:
            handler.send_body(200, {
                'configured': False, 'host': '', 'hosts': self._known_hosts(),
                'root': '/data/etaHEN/cheats', 'games': [],
                'total_files': 0, 'total_bytes': 0, 'config': self.cheats.get_config(),
            })
            return
        handler.send_body(200, {'configured': True, 'hosts': self._known_hosts(),
                                **self.cheats.list_console()})

    def _get_cheats_detail(self, handler):
        handler.send_body(200, self.cheats.detail(self._arg(handler, 'path')))

    def _get_cheats_repos(self, handler):
        installed_only = self._arg(handler, 'installed_only').lower() in ('1', 'true', 'yes')
        refresh = self._arg(handler, 'refresh').lower() in ('1', 'true', 'yes')
        installed = self._installed_title_ids() if installed_only else None
        try:
            limit = max(1, min(500, int(self._arg(handler, 'limit', '150') or '150')))
        except ValueError:
            limit = 150
        handler.send_body(200, self.cheats.search_repos(
            query=self._arg(handler, 'q'),
            title_id=self._arg(handler, 'title_id'),
            fmt=self._arg(handler, 'format'),
            repo_id=self._arg(handler, 'repo'),
            installed_titles=installed,
            refresh=refresh,
            limit=limit,
        ))

    def _get_cheats_nas_backups(self, handler):
        nas_id = self._arg(handler, 'nas_id')
        cfg = self.cheats.get_config()
        nas_id = nas_id or cfg['nas_id']
        path = self._arg(handler, 'path') or cfg['dest_path']
        if not nas_id:
            handler.send_body(200, {'nas_id': '', 'nas_name': '', 'path': path,
                                    'backups': [], 'has_mirror': False, 'mirror_formats': []})
            return
        handler.send_body(200, self.cheats.list_nas_backups(nas_id, path))

    def _get_cheats_download(self, handler):
        tid = self._arg(handler, 'title_id')
        blob, filename, _count = self.cheats.build_zip([tid] if tid else None)
        return self._send_attachment_bytes(handler, blob, filename)

    def _get_cheats_config(self, handler):
        handler.send_body(200, self.cheats.get_config())

    def _get_saves(self, handler):
        host = self._save_host(self._arg(handler, 'host'), required=False)
        if not host:
            handler.send_body(200, {
                'configured': False, 'host': '', 'hosts': self._known_hosts(),
                'source': '', 'ftp_available': False, 'ftp_port': None,
                'users': [], 'saves': [], 'total_bytes': 0, 'truncated': False,
                'config': self.saves.get_config(),
                'auto_status': self._auto_status(),
            })
            return
        handler.send_body(200, {'configured': True, 'hosts': self._known_hosts(),
                                'auto_status': self._auto_status(),
                                **self.saves.list_console(host)})

    def _get_saves_files(self, handler):
        host = self._save_host(self._arg(handler, 'host'), required=True)
        handler.send_body(200, self.saves.list_save_files(host, self._arg(handler, 'path')))

    def _get_saves_download(self, handler):
        host = self._save_host(self._arg(handler, 'host'), required=True)
        temp_dir, zip_path, filename = self.saves.download_zip(host, self._arg(handler, 'path'))
        try:
            return self._send_attachment_file(handler, zip_path, filename)
        finally:
            shutil.rmtree(temp_dir, ignore_errors=True)

    def _get_saves_nas_backups(self, handler):
        cfg = self.saves.get_config()
        nas_id = self._arg(handler, 'nas_id') or cfg['nas_id']
        path = self._arg(handler, 'path') or cfg['dest_path']
        if not nas_id:
            handler.send_body(200, {'nas_id': '', 'nas_name': '', 'path': path, 'backups': []})
            return
        handler.send_body(200, self.saves.list_nas_backups(nas_id, path, title_id=self._arg(handler, 'title_id')))

    def _get_saves_jobs(self, handler):
        handler.send_body(200, {'jobs': self.saves.snapshot(), 'auto_status': self._auto_status()})

    def _get_saves_config(self, handler):
        handler.send_body(200, self.saves.get_config())

    def _get_saves_auto(self, handler):
        handler.send_body(200, self._auto_status())

    def _stream(self, handler, opener, filename, ctype):
        try:
            response = opener()
        except (ValueError, FileServiceError) as exc:
            self._fail(handler, exc)
            return True
        length = response.headers.get('Content-Length')
        known = bool(length and length.isdigit())
        headers_sent = False
        sent = 0
        try:
            with response:
                handler.send_response(200)
                handler.send_header('Content-Type', ctype)
                handler.send_header('Content-Disposition', _disposition(filename))
                handler.send_header('Cache-Control', 'no-store')
                handler.send_header('X-Content-Type-Options', 'nosniff')
                if known:
                    handler.send_header('Content-Length', length)
                else:
                    # Without a length the end of the body is the end of the connection.
                    handler.send_header('Connection', 'close')
                handler.end_headers()
                headers_sent = True
                while True:
                    chunk = response.read(CHUNK)
                    if not chunk:
                        break
                    handler.wfile.write(chunk)
                    sent += len(chunk)
        except Exception as exc:
            if not headers_sent:
                self._fail(handler, exc)
                return True
            logging.info('download interrupted: %s', exc)
            handler.close_connection = True
        if known and sent != int(length):
            # A short body cannot be followed by another response on this connection.
            handler.close_connection = True
        return True

    def _known_hosts(self):
        ordered = list(dict.fromkeys([host['ip'] for host in self.ps5.discovery.snapshot()['hosts']]
                                     + list(self.ps5.discovery.known)))
        return ordered

    # ---------- POST ----------
    POST_ROUTES = {
        '/api/ps5/scan': '_post_scan',
        '/api/ps5/add': '_post_add',
        '/api/ps5/forget': '_post_forget',
        '/api/ps5/attach': '_post_attach',
        '/api/ps5/install': '_post_install',
        '/api/ps5/upgrade': '_post_upgrade',
        '/api/ps5/run': '_post_run',
        '/api/ps5/kill': '_post_kill',
        '/api/ps5/autoload': '_post_autoload',
        '/api/ps5/power/pair': '_post_pair',
        '/api/ps5/power/wake': '_post_wake',
        '/api/ps5/power/standby': '_post_standby',
        '/api/ps5/shutdown': '_post_shutdown',
        '/api/ps5/profile/activate': '_post_profile_activate',
        '/api/ps5/profile/clear': '_post_profile_clear',
        '/api/ps5/profile/np/fetch': '_post_profile_np_fetch',
        '/api/ps5/profile/np/signin': '_post_profile_np_signin',
        '/api/ps5/profile/np/restore': '_post_profile_np_restore',
        '/api/files/configure': '_post_configure',
        '/api/files/mkdir': '_post_mkdir',
        '/api/files/rename': '_post_rename',
        '/api/files/delete': '_post_delete',
        '/api/files/copy': '_post_copy',
        '/api/files/move': '_post_copy',
        '/api/files/cancel': '_post_files_cancel',
        '/api/nas/save': '_post_nas_save',
        '/api/nas/delete': '_post_nas_delete',
        '/api/nas/test': '_post_nas_test',
        '/api/nas/mkdir': '_post_nas_mkdir',
        '/api/nas/rename': '_post_nas_rename',
        '/api/nas/remove': '_post_nas_remove',
        '/api/nas/copy': '_post_nas_copy',
        '/api/nas/move': '_post_nas_move',
        '/api/nas/transfer': '_post_nas_transfer',
        '/api/nas/extract': '_post_nas_extract',
        '/api/nas/install': '_post_nas_install',
        '/api/nas/cheats': '_post_nas_cheats',
        '/api/nas/backup': '_post_nas_backup',
        '/api/transfers/cancel': '_post_transfers_cancel',
        '/api/transfers/clear': '_post_transfers_clear',
        '/api/transfers/retry': '_post_transfers_retry',
        '/api/files/bench': '_post_bench',
        '/api/library/register': '_post_library_register',
        '/api/library/migrate': '_post_library_migrate',
        '/api/library/uninstall': '_post_library_uninstall',
        '/api/cheats/install': '_post_cheats_install',
        '/api/cheats/delete': '_post_cheats_delete',
        '/api/cheats/backup': '_post_cheats_backup',
        '/api/cheats/restore': '_post_cheats_restore',
        '/api/cheats/config': '_post_cheats_config',
        '/api/saves/backup': '_post_saves_backup',
        '/api/saves/restore': '_post_saves_restore',
        '/api/saves/delete': '_post_saves_delete',
        '/api/saves/copy-user': '_post_saves_copy_user',
        '/api/saves/cancel': '_post_saves_cancel',
        '/api/saves/config': '_post_saves_config',
    }
    # Raw request bodies: the handler checks session and CSRF itself.
    RAW_POST_ROUTES = {
        '/api/files/upload': '_upload',
        '/api/nas/upload': '_upload_nas',
        '/api/files/cheats': '_upload_cheats',
        '/api/cheats/upload': '_upload_cheat_file',
        '/api/ps5/profile/np/upload': '_upload_np_signin_payload',
    }

    def handle_post(self, handler, route):
        path = route.rstrip('/')
        if path in self.RAW_POST_ROUTES:
            return getattr(self, self.RAW_POST_ROUTES[path])(handler)
        if not handler.require_session(write=True):
            return True
        if self._disabled(handler, path):
            return True
        try:
            body = self._json_body(handler)
            name = self.POST_ROUTES.get(path)
            if name is None:
                handler.send_body(404, {'error': '未知操作'})
            else:
                getattr(self, name)(handler, body, path)
            return True
        except Exception as exc:
            self._fail(handler, exc)
            return True

    def _post_scan(self, handler, body, path):
        handler.send_body(200, self._with_power(self.ps5.scan()))

    def _post_add(self, handler, body, path):
        host = self.ps5.add_host(body.get('ip'))
        handler.send_body(200, {'ok': True, 'host': self._with_power({'hosts': [host]})['hosts'][0]})

    def _post_forget(self, handler, body, path):
        ip = self.ps5.validate_ip(body.get('ip'))
        removed = self.ps5.forget_host(ip)
        handler.send_body(200, {'ok': True, 'removed': removed, 'ip': ip})

    def _post_attach(self, handler, body, path):
        ip = self.ps5.validate_ip(body.get('ip'))
        self.ps5.discovery.remember_known(ip)
        handler.send_body(200, {'ok': True, 'host': self.ps5.attach(ip)})

    def _post_install(self, handler, body, path):
        handler.send_body(200, self.ps5.install(body.get('ip'), body.get('filename'),
                                                bool(body.get('run'))))

    def _post_upgrade(self, handler, body, path):
        run = body.get('run')
        handler.send_body(200, self.ps5.upgrade(body.get('ip'), body.get('filename'),
                                                run=None if run is None else bool(run)))

    def _post_run(self, handler, body, path):
        handler.send_body(200, self.ps5.run(body.get('ip'), body.get('filename')))

    def _post_kill(self, handler, body, path):
        handler.send_body(200, self.ps5.kill(body.get('ip'), body.get('pid')))

    def _post_autoload(self, handler, body, path):
        handler.send_body(200, self.ps5.autoload(
            body.get('ip'), bool(body.get('enabled')),
            items=body.get('items'), start_delay=body.get('start_delay'),
            lead_ms=body.get('lead_ms') or 0, files=body.get('files')))

    def _post_pair(self, handler, body, path):
        ip = body.get('ip')
        result = self.power.pair(ip, body.get('pin'), body.get('account_id'))
        self.ps5.discovery.remember_known(ip)
        handler.send_body(200, result)

    def _post_wake(self, handler, body, path):
        ip = body.get('ip')
        self.ps5.discovery.remember_known(ip)
        handler.send_body(200, {'ok': True, 'job': self.power.wake(ip)})

    def _post_standby(self, handler, body, path):
        ip = body.get('ip')
        self.ps5.discovery.remember_known(ip)
        handler.send_body(200, self.power.standby(ip))

    def _post_shutdown(self, handler, body, path):
        handler.send_body(200, self.ps5.shutdown(body.get('ip')))

    def _post_profile_activate(self, handler, body, path):
        handler.send_body(200, self.profile.activate(
            body.get('ip'), body.get('slot'), account_id=body.get('id') or ''))

    def _post_profile_clear(self, handler, body, path):
        handler.send_body(200, self.profile.clear_slot(body.get('ip'), body.get('slot')))

    def _post_profile_np_fetch(self, handler, body, path):
        handler.send_body(200, self.profile.fetch_signin_payload())

    def _post_profile_np_signin(self, handler, body, path):
        handler.send_body(200, self.profile.fake_signin(
            body.get('ip'), slot=body.get('slot') or 0, uid=body.get('uid') or 0,
            region=body.get('region') or ''))

    def _post_profile_np_restore(self, handler, body, path):
        handler.send_body(200, self.profile.undo_signin(
            body.get('ip'), uid=body.get('uid') or 0))

    def _post_configure(self, handler, body, path):
        info = self.files.configure(body.get('host'))
        if info.get('configured'):
            self.ps5.discovery.remember_known(self.files.host)
            self._sync_files_host()
            self._remember()
        handler.send_body(200, {**info, 'hosts': self._known_hosts()})

    def _post_mkdir(self, handler, body, path):
        self._ok(handler, self.files.mkdir(body.get('path')))

    def _post_rename(self, handler, body, path):
        self._ok(handler, self.files.rename(body.get('from'), body.get('to')))

    def _post_delete(self, handler, body, path):
        self._ok(handler, self.files.delete(body.get('path')))
        self.library.forget()

    def _post_copy(self, handler, body, path):
        result = self.files.copy(body.get('from'), body.get('to'), move=path.endswith('move'))
        self.library.forget()
        instant = isinstance(result, dict) and result.get('instant') is True
        handler.send_body(200, {'ok': True, 'result': result, 'instant': instant})

    def _post_files_cancel(self, handler, body, path):
        self._ok(handler, self.files.cancel())

    def _post_nas_save(self, handler, body, path):
        saved = self.nas.save(body)
        self.nas_library.forget(saved['id'])
        with self.nas_probe_lock:
            if saved['id'] not in self.nas_probing:
                self.nas_probing.add(saved['id'])

                def run(nas_id=saved['id']):
                    try:
                        self._probe_nas(nas_id)
                    finally:
                        with self.nas_probe_lock:
                            self.nas_probing.discard(nas_id)

                threading.Thread(target=run, name='nas-write-probe', daemon=True).start()
        handler.send_body(200, {'ok': True, 'connection': saved})

    def _post_nas_delete(self, handler, body, path):
        self.nas.delete(body.get('id'))
        self.nas_library.forget(body.get('id'))
        handler.send_body(200, {'ok': True})

    def _post_nas_test(self, handler, body, path):
        existing = self.nas.get(body['id']) if body.get('id') else None
        config = self.nas.validate(body, existing)
        result = check_connection(config)
        if body.get('id'):
            self.nas.record_write(body['id'], result.get('write') == 'ok',
                                  result.get('write_error') or '', checked=True)
        handler.send_body(200, result)

    def _nas_file_client(self, nas_id):
        config = self.nas.get(nas_id)
        return config, client_for(config)

    def _post_nas_mkdir(self, handler, body, path):
        nas_id = body.get('id')
        _, client = self._nas_file_client(nas_id)
        try:
            result = make_dir(client, body.get('path'))
        finally:
            client.close()
        self.nas_library.forget(nas_id)
        self._ok(handler, result)

    def _post_nas_rename(self, handler, body, path):
        nas_id = body.get('id')
        _, client = self._nas_file_client(nas_id)
        try:
            result = move_path(client, body.get('from'), body.get('to'))
        finally:
            client.close()
        self.nas_library.forget(nas_id)
        self._ok(handler, result)

    def _post_nas_move(self, handler, body, path):
        self._post_nas_rename(handler, body, path)

    def _post_nas_remove(self, handler, body, path):
        nas_id = body.get('id')
        _, client = self._nas_file_client(nas_id)
        try:
            result = remove_path(client, body.get('path'))
        finally:
            client.close()
        self.nas_library.forget(nas_id)
        self._ok(handler, result)

    def _post_nas_copy(self, handler, body, path):
        nas_id = body.get('id')
        _, client = self._nas_file_client(nas_id)
        try:
            result = copy_path(client, body.get('from'), body.get('to'))
        finally:
            client.close()
        self.nas_library.forget(nas_id)
        self._ok(handler, result)

    def _post_nas_transfer(self, handler, body, path):
        host = self._resolve_host(body.get('host'))
        auto_register = bool(body.get('auto_register', False))
        if auto_register:
            self.game_services.preflight(host)
        handler.send_body(200, {'ok': True, 'job': self.transfers.start(
            body.get('id'), body.get('paths'), body.get('dest'),
            body.get('overwrite') or 'skip', auto_register=auto_register,
            host=host, title=body.get('title') or '')})

    def _post_nas_extract(self, handler, body, path):
        auto_register = bool(body.get('auto_register', True))
        host = self._resolve_host(body.get('host'))
        raw_items = body.get('items')
        config = self.nas.get(body.get('id'))
        if isinstance(raw_items, list) and raw_items:
            if len(raw_items) > self.transfers.EXTRACT_BATCH_LIMIT:
                raise ValueError(f'一次最多选择 {self.transfers.EXTRACT_BATCH_LIMIT} 个要解压安装的压缩包')
            source_client = client_for(config)
            planned = []
            try:
                for entry in raw_items:
                    if isinstance(entry, str):
                        entry = {'path': entry}
                    if not isinstance(entry, dict):
                        raise ValueError('压缩包项格式不正确')
                    selected = entry.get('paths') or ([entry.get('path')] if entry.get('path') else [])
                    plan = plan_sources(source_client, selected)
                    if plan.get('kind') != 'archive':
                        raise ValueError('所选源不是 RAR 分卷；PKG 和已解压的游戏文件夹请用「安装」（/api/nas/install）')
                    planned.append({
                        'path': plan['path'],
                        'title': entry.get('title') or plan.get('title_hint') or '',
                        'cheats': self._chosen_cheats(entry, plan),
                    })
            finally:
                source_client.close()
            if auto_register:
                self.game_services.preflight(host)
            jobs = self.transfers.start_extracts(
                body.get('id'), planned, body.get('dest'), body.get('mode') or 'install',
                auto_register=auto_register, host=host,
            )
            handler.send_body(200, {'ok': True, 'job': jobs[0], 'jobs': jobs})
            return
        selected = body.get('paths') or ([body.get('path')] if body.get('path') else [])
        source_client = client_for(config)
        try:
            plan = plan_sources(source_client, selected)
        finally:
            source_client.close()
        if plan.get('kind') != 'archive':
            raise ValueError('所选源不是 RAR 分卷；PKG 和已解压的游戏文件夹请用「安装」（/api/nas/install）')
        if auto_register:
            self.game_services.preflight(host)
        job = self.transfers.start_extract(
            body.get('id'), plan['path'], body.get('dest'), body.get('mode') or 'install',
            auto_register=auto_register, host=host,
            title=body.get('title') or plan.get('title_hint') or '',
            cheats=self._chosen_cheats(body, plan))
        handler.send_body(200, {'ok': True, 'job': job, 'jobs': [job]})

    @staticmethod
    def _chosen_cheats(body, plan):
        """Cheat ZIPs to import after extraction: only ones the plan found next to the game."""
        wanted = body.get('cheats')
        if wanted is True:
            return list(plan.get('cheats') or [])
        if not wanted:
            return []
        if not isinstance(wanted, list):
            raise ValueError('cheats 必须是 ZIP 路径列表')
        known = set(plan.get('cheats') or [])
        cleaned = [clean_path(item) for item in wanted]
        if any(item not in known for item in cleaned):
            raise ValueError('只能导入与游戏同目录、名字含「金手指 / cheat / trainer」的 ZIP')
        return cleaned

    def _post_nas_install(self, handler, body, path):
        """One entry for every game source: RAR -> extract, folder -> copy + register, PKG -> usbnet."""
        host = self._resolve_host(body.get('host'))
        selected = body.get('paths') or ([body.get('path')] if body.get('path') else [])
        plan = self._plan(body.get('id'), selected)
        kind = plan.get('kind')
        title = body.get('title') or plan.get('title_hint') or ''
        auto_register = bool(body.get('auto_register', True))
        if kind == 'package':
            self.game_services.preflight(host, 'pkg_url')
            items = plan.get('items') or [{'path': plan['path'], 'title_hint': title}]
            if len(items) > 1:
                jobs = self.transfers.start_packages(
                    body.get('id'),
                    [(item['path'], item.get('title_hint') or '') for item in items],
                    host=host,
                )
                job = jobs[0]
            else:
                job = self.transfers.start_package(body.get('id'), plan['path'], host=host, title=title)
                jobs = [job]
        elif kind == 'archive':
            if auto_register:
                self.game_services.preflight(host)
            job = self.transfers.start_extract(body.get('id'), plan['path'], body.get('dest'),
                                               body.get('mode') or 'install', auto_register=auto_register,
                                               host=host, title=title, cheats=self._chosen_cheats(body, plan))
            jobs = [job]
        elif kind == 'folder':
            if auto_register:
                self.game_services.preflight(host)
            job = self.transfers.start(body.get('id'), [plan['path']], body.get('dest'),
                                       body.get('overwrite') or 'skip', auto_register=auto_register,
                                       host=host, title=title)
            jobs = [job]
        else:
            raise ValueError('未识别到可安装的游戏')
        handler.send_body(200, {'ok': True, 'kind': kind, 'job': job, 'jobs': jobs})

    def _post_nas_backup(self, handler, body, path):
        host = self._resolve_host(body.get('host'))
        handler.send_body(200, {'ok': True, 'job': self.transfers.start_backup(
            body.get('id'), body.get('paths'), body.get('dest'), body.get('mode') or 'mirror',
            host=host)})

    def _post_nas_cheats(self, handler, body, path):
        raw_paths = body.get('paths')
        if raw_paths is not None:
            if not isinstance(raw_paths, list) or not 0 < len(raw_paths) <= 50:
                raise ValueError('请选择 1–50 个金手指 ZIP 文件')
            paths = [clean_path(item) for item in raw_paths]
            if len(set(paths)) != len(paths):
                raise ValueError('不能重复选择同一个金手指 ZIP 文件')
        else:
            paths = [body.get('path')]
        config = self.nas.get(body.get('id'))
        client = client_for(config)
        try:
            result = self.transfers.import_cheats(client, paths, title=body.get('title'),
                                                  version=body.get('version') or None)
        finally:
            client.close()
        handler.send_body(200, {'ok': bool(result['written']), **result})

    def _post_transfers_cancel(self, handler, body, path):
        handler.send_body(200, self.transfers.cancel(body.get('id')))

    def _post_transfers_clear(self, handler, body, path):
        handler.send_body(200, self.transfers.clear())

    def _post_transfers_retry(self, handler, body, path):
        handler.send_body(200, {'ok': True, 'job': self.transfers.retry(body.get('id'))})

    def _post_library_register(self, handler, body, path):
        game = self.library.known(body.get('path'))
        if game['kind'] != 'folder' or not game['title'] or game['folder'] != game['title']:
            raise ValueError('只有以游戏编号命名的文件夹可以注册主屏幕图标（例如 …/CUSA12345）')
        host = self._resolve_host(body.get('host'), required=True)
        handler.send_body(200, {'ok': True, 'result': self.game_services.register(
            host, {'title': game['title'], 'path': game['path'], 'name': game['name']})})

    def _post_library_migrate(self, handler, body, path):
        """Queue moving library games to another ShadowMount+ scan path: one 'migrate' job per game."""
        paths = body.get('paths')
        if not isinstance(paths, list) or not 0 < len(paths) <= MIGRATE_LIMIT or len(set(map(str, paths))) != len(paths):
            raise ValueError(f'请选择 1–{MIGRATE_LIMIT} 个要迁移的游戏')
        target = body.get('target')
        if not isinstance(target, str) or not target:
            raise ValueError('请选择目标路径')
        target = self.library.scan_path(target)['path']
        host = self._resolve_host(body.get('host'))
        register = bool(body.get('register', True))
        planned = []      # validate everything before queueing anything
        for item in paths:
            game = self.library.known(item)
            destination = migration_target(game, target)
            # Registration needs a folder named after the title (…/CUSA12345).
            title = game['title'] if game['kind'] == 'folder' and game['title'] and game['folder'] == game['title'] else ''
            planned.append((game, destination, title))
        jobs = [self.transfers.start_migrate(game['path'], destination, register=register and bool(title),
                                             keep_source=bool(body.get('keep_source')), host=host,
                                             title=title, name=game['name'], kind=game['kind'])
                for game, destination, title in planned]
        handler.send_body(200, {'ok': True, 'jobs': jobs})

    def _post_library_uninstall(self, handler, body, path):
        """Queue uninstalls: library folders by path, PKG installs by title ID."""
        items = body.get('items')
        if not isinstance(items, list) or not 0 < len(items) <= UNINSTALL_LIMIT:
            raise ValueError(f'请选择 1–{UNINSTALL_LIMIT} 个要卸载的游戏')
        host = self._resolve_host(body.get('host'))
        planned, seen = [], set()
        for item in items:
            if not isinstance(item, dict):
                raise ValueError('卸载项格式不正确')
            if item.get('origin') == 'pkg':
                title = item.get('title')
                planned.append({'title': title, 'origin': 'pkg', 'name': str(item.get('name') or title)[:120]})
                key = title
            else:
                game = self.library.known(item.get('path'))
                planned.append({'path': game['path'], 'title': game['title'], 'origin': game['kind'],
                                'name': game['name']})
                key = game['path']
            if key in seen:
                raise ValueError('同一个游戏选了两次')
            seen.add(key)
        jobs = [self.transfers.start_uninstall(delete_saves=bool(body.get('delete_saves', False)),
                                               delete_cheats=bool(body.get('delete_cheats', True)),
                                               host=host, **item) for item in planned]
        handler.send_body(200, {'ok': True, 'jobs': jobs})

    def _migrated(self, job):
        if job.get('kind') in ('migrate', 'uninstall'):
            self.library.forget()

    def _post_bench(self, handler, body, path):
        handler.send_body(200, {'ok': True, 'result': self.files.bench(body.get('path'))})

    def _post_cheats_install(self, handler, body, path):
        handler.send_body(200, self.cheats.install_from_repo(
            body.get('repo_id'), body.get('format') or '', body.get('filename')))

    def _post_cheats_delete(self, handler, body, path):
        handler.send_body(200, self.cheats.delete(
            path=body.get('path') or '', title_id=body.get('title_id') or ''))

    def _post_cheats_backup(self, handler, body, path):
        cfg = self.cheats.get_config()
        nas_id = body.get('nas_id') or cfg['nas_id']
        dest_path = body.get('dest_path') or cfg['dest_path']
        mode = body.get('mode') or cfg['mode']
        title_ids = body.get('title_ids')
        if title_ids is not None and not isinstance(title_ids, list):
            raise ValueError('title_ids 必须是游戏编号列表')
        handler.send_body(200, self.cheats.backup_to_nas(nas_id, dest_path, title_ids=title_ids, mode=mode))

    def _post_cheats_restore(self, handler, body, path):
        cfg = self.cheats.get_config()
        nas_id = body.get('nas_id') or cfg['nas_id']
        nas_path = body.get('path') or cfg['dest_path']
        kind = body.get('kind') or ('zip' if str(nas_path).lower().endswith('.zip') else 'mirror')
        handler.send_body(200, self.cheats.restore_from_nas(nas_id, nas_path, kind=kind))

    def _post_cheats_config(self, handler, body, path):
        handler.send_body(200, {'ok': True, 'config': self.cheats.save_config(
            nas_id=body.get('nas_id') or '',
            dest_path=body.get('dest_path') or '/ps5-cheats-backup',
            mode=body.get('mode') or 'zip',
        )})

    def _post_saves_backup(self, handler, body, path):
        host = self._save_host(body.get('host'), required=True)
        cfg = self.saves.get_config()
        nas_id = body.get('nas_id') or cfg['nas_id']
        dest_path = body.get('dest_path') or cfg['dest_path']
        job = self.saves.start_backup(
            host, nas_id, dest_path, body.get('paths'),
            keep=body.get('keep'), layout=body.get('layout'),
        )
        handler.send_body(200, {'ok': True, 'job': job})

    def _post_saves_restore(self, handler, body, path):
        host = self._save_host(body.get('host'), required=True)
        cfg = self.saves.get_config()
        nas_id = body.get('nas_id') or cfg['nas_id']
        job = self.saves.start_restore(
            host, nas_id, body.get('path'),
            target_user=body.get('target_user') or '',
            safety_backup=bool(body.get('safety_backup', True)),
        )
        handler.send_body(200, {'ok': True, 'job': job})

    def _post_saves_delete(self, handler, body, path):
        host = self._save_host(body.get('host'), required=True)
        handler.send_body(200, self.saves.delete_save(host, body.get('path')))

    def _post_saves_copy_user(self, handler, body, path):
        host = self._save_host(body.get('host'), required=True)
        job = self.saves.start_copy_user(host, body.get('path'), body.get('target_user'))
        handler.send_body(200, {'ok': True, 'job': job})

    def _post_saves_cancel(self, handler, body, path):
        handler.send_body(200, self.saves.cancel(body.get('id')))

    def _post_saves_config(self, handler, body, path):
        auto = body.get('auto')
        if not isinstance(auto, dict):
            auto = body.get('auto_backup') if isinstance(body.get('auto_backup'), dict) else None
        config = self.saves.save_config(
            nas_id=body.get('nas_id') or '',
            dest_path=body.get('dest_path') or '/ps5-saves-backup',
            layout=body.get('layout') or 'by_game',
            keep=body.get('keep', 5),
            auto=auto,
        )
        scheduler = getattr(self, 'saves_auto', None)
        if scheduler is not None:
            scheduler.config_changed()
        handler.send_body(200, {'ok': True, 'config': config, 'auto_status': self._auto_status()})

    def _with_power(self, overview):
        """Add pairing / wake progress to each host; cheap local calls only."""
        paired = self.power.store.hosts()
        with self.power.lock:
            jobs = {ip: dict(job) for ip, job in self.power.jobs.items()}
        for host in overview.get('hosts', []):
            power = host.setdefault('power', {})
            power['paired'] = host['ip'] in paired
            power['job'] = jobs.get(host['ip'])
        return overview

    def _ok(self, handler, result):
        handler.send_body(200, {'ok': True, 'result': result})

    def _upload(self, handler):
        if not handler.require_session(write=True):
            return True
        if self._disabled(handler, '/api/files'):
            return True
        directory = self._arg(handler, 'path', '/data')
        overwrite = self._arg(handler, 'overwrite', '').lower() in ('1', 'true', 'yes')
        name = urllib.parse.unquote(handler.headers.get('X-Filename', ''))
        if handler.headers.get('Transfer-Encoding'):
            handler.send_body(400, {'error': '不支持分块上传'})
            return True
        try:
            length = int(handler.headers.get('Content-Length', '0'))
        except ValueError:
            length = 0
        if length <= 0:
            handler.send_body(400, {'error': '文件为空'})
            return True
        limit = getattr(self.settings, 'max_file_upload', 0)
        if limit and length > limit:
            handler.send_body(413, {'error': f'文件超过上传上限（{limit // (1024 * 1024)} MB）'})
            return True

        def chunks():
            remaining = length
            while remaining > 0:
                data = handler.rfile.read(min(CHUNK, remaining))
                if not data:
                    break
                remaining -= len(data)
                yield data

        try:
            handler.send_body(200, self.files.upload(directory, name, chunks(), length,
                                                     overwrite=overwrite))
        except Exception as exc:
            self._fail(handler, exc)
        return True

    def _upload_nas(self, handler):
        """Stream an uploaded file straight into the NAS connection."""
        if not handler.require_session(write=True):
            return True
        if self._disabled(handler, '/api/nas'):
            return True
        if handler.headers.get('Transfer-Encoding'):
            handler.send_body(400, {'error': '不支持分块上传'})
            return True
        try:
            length = int(handler.headers.get('Content-Length', '0'))
        except ValueError:
            length = 0
        if length <= 0:
            handler.send_body(400, {'error': '文件为空'})
            return True
        limit = getattr(self.settings, 'max_file_upload', 0)
        if limit and length > limit:
            handler.close_connection = True
            handler.send_body(413, {'error': f'文件超过上传上限（{limit // (1024 * 1024)} MB）'})
            return True
        directory = clean_path(self._arg(handler, 'path', '/'))
        overwrite = self._arg(handler, 'overwrite', '').lower() in ('1', 'true', 'yes')
        name = urllib.parse.unquote(handler.headers.get('X-Filename', ''))

        def chunks():
            remaining = length
            while remaining > 0:
                data = handler.rfile.read(min(CHUNK, remaining))
                if not data:
                    break
                remaining -= len(data)
                yield data

        try:
            name = check_file_name(name)
            nas_id = self._arg(handler, 'id')
            config = self.nas.get(nas_id)
            target = clean_path(posixpath.join(directory, name))
            client = client_for(config)
            try:
                try:
                    existing = client.stat(target)
                except NasError as exc:
                    if exc.status != 404:
                        raise
                    existing = None
                if existing is not None:
                    if existing.get('dir'):
                        raise NasError('同名文件夹已存在，不能用文件覆盖', status=409)
                    if not overwrite:
                        handler.send_body(409, {'error': '同名文件已存在', 'code': 'exists'})
                        return True
                put_file(client, target, chunks(), length)
            finally:
                client.close()
            self.nas_library.forget(nas_id)
            handler.send_body(200, {'ok': True, 'path': target})
        except Exception as exc:
            self._fail(handler, exc)
        return True


    CHEAT_UPLOAD_LIMIT = 16 << 20

    def _upload_cheats(self, handler):
        """A cheat ZIP straight from the browser (raw body), written into etaHEN's folders."""
        if not handler.require_session(write=True):
            return True
        if self._disabled(handler, '/api/files'):
            return True
        if handler.headers.get('Transfer-Encoding'):
            handler.send_body(400, {'error': '不支持分块上传'})
            return True
        try:
            length = int(handler.headers.get('Content-Length', '0'))
        except ValueError:
            length = 0
        if length <= 0:
            handler.send_body(400, {'error': '文件为空'})
            return True
        if length > self.CHEAT_UPLOAD_LIMIT:
            handler.close_connection = True
            handler.send_body(413, {'error': '金手指 ZIP 超过 16 MiB 上限'})
            return True
        data = handler.rfile.read(length)
        if len(data) != length:
            handler.close_connection = True
            handler.send_body(400, {'error': '上传中断：请求内容不完整'})
            return True
        try:
            title = self._arg(handler, 'title') or None
            parsed = parse_cheat_zip(data, title=title, version=self._arg(handler, 'version') or None)
            result = write_cheats(self.files, parsed)
            if not result['written']:
                result['warnings'].append('没有写入任何金手指文件')
            handler.send_body(200, {'ok': bool(result['written']), **result})
        except Exception as exc:
            self._fail(handler, exc)
        return True

    def _upload_cheat_file(self, handler):
        """Upload one .json/.shn/.mc4 cheat file or a .zip cheat pack to PS5."""
        if not handler.require_session(write=True):
            return True
        if self._disabled(handler, '/api/cheats'):
            return True
        if handler.headers.get('Transfer-Encoding'):
            handler.send_body(400, {'error': '不支持分块上传'})
            return True
        try:
            length = int(handler.headers.get('Content-Length', '0'))
        except ValueError:
            length = 0
        if length <= 0:
            handler.send_body(400, {'error': '文件为空'})
            return True
        if length > CHEAT_ZIP_MAX:
            handler.close_connection = True
            handler.send_body(413, {'error': '上传文件超过 32 MiB 上限'})
            return True
        filename = urllib.parse.unquote(handler.headers.get('X-Filename', '')) or self._arg(handler, 'filename')
        data = handler.rfile.read(length)
        if len(data) != length:
            handler.close_connection = True
            handler.send_body(400, {'error': '上传中断：请求内容不完整'})
            return True
        try:
            handler.send_body(200, self.cheats.upload_bytes(filename, data))
        except Exception as exc:
            self._fail(handler, exc)
        return True

    def _upload_np_signin_payload(self, handler):
        """Upload np-fake-signin-ps5.elf straight from the browser."""
        if not handler.require_session(write=True):
            return True
        if self._disabled(handler, '/api/ps5'):
            return True
        if handler.headers.get('Transfer-Encoding'):
            handler.send_body(400, {'error': '不支持分块上传'})
            return True
        try:
            length = int(handler.headers.get('Content-Length', '0'))
        except ValueError:
            length = 0
        if length <= 0:
            handler.send_body(400, {'error': '文件为空'})
            return True
        if length > NP_PAYLOAD_MAX:
            handler.close_connection = True
            handler.send_body(413, {'error': '载荷文件超过 4 MiB 上限'})
            return True
        filename = urllib.parse.unquote(handler.headers.get('X-Filename', '')) or self._arg(handler, 'filename')
        data = handler.rfile.read(length)
        if len(data) != length:
            handler.close_connection = True
            handler.send_body(400, {'error': '上传中断：请求内容不完整'})
            return True
        try:
            handler.send_body(200, self.profile.save_signin_payload(data, filename=filename or 'np-fake-signin-ps5.elf'))
        except Exception as exc:
            self._fail(handler, exc)
        return True


def _etag_matches(header, etag):
    if not header or not etag:
        return False
    target = etag.strip().removeprefix('W/')
    for raw in header.split(','):
        token = raw.strip()
        if token == '*' or token.removeprefix('W/') == target:
            return True
    return False


def _basename(path, fallback):
    name = str(path or '').rstrip('/').rsplit('/', 1)[-1]
    return name or fallback


def _disposition(filename):
    """attachment with an ASCII fallback plus the exact UTF-8 name (RFC 6266/5987)."""
    ascii_name = ''.join(c if 32 <= ord(c) < 127 and c not in '"\\' else '_' for c in filename)
    quoted = urllib.parse.quote(filename, safe='')
    return f'attachment; filename="{ascii_name}"; filename*=UTF-8\'\'{quoted}'
