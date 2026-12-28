"""Client and locator for the tom-ps5-usbnet management API on the PS5.

The console has two addresses. In USB mode usbnet answers only on the USB
adapter's own IP:80 (the console's native IP:9190 is loopback-only then);
without an adapter it answers on the native IP:9190. Callers pass whichever
IP they have: discovery hosts are native IPs (DDP/elfldr), FileProxy's host
is often the adapter IP. locate() finds the working base URL and caches it.
"""
import concurrent.futures
import ipaddress
import json
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

OUTDATED = 'PS5 上的 tom-ps5-usbnet 版本太旧：管理功能需要 0.4.0 或更新版本'

# Chinese messages for the contract's generic and endpoint-specific error codes;
# unknown codes fall back to the detail text or the generic failure message.
_MESSAGES = {
    'bad_request': '请求参数不正确',
    'not_found': '主机上找不到请求的内容',
    'busy': 'PS5 上的 tom-ps5-usbnet 正在执行另一个任务',
    'job_running': 'PS5 上的 tom-ps5-usbnet 正在执行文件或安装任务，请稍后再试',
    'unavailable': '当前固件不支持这个功能',
    'installed': '主机上已经通过系统安装器安装过该游戏',
    'mounted': '游戏当前已挂载或正在运行，请先退出游戏',
    'not_game': '该目录不是有效的游戏文件夹（缺少 eboot.bin 或 param 文件）',
    'title_mismatch': '目录名与游戏元数据里的标题 ID 不一致',
    'system_title': '系统应用受保护，不允许操作',
    'stage_failed': '主机准备游戏图标元数据失败',
    'nullfs_failed': '主机挂载游戏目录（nullfs）失败',
    'no_space': 'PS5 存储空间不足',
    'bad_pkg': '安装包不是有效的 PKG 文件或已损坏',
    'source_unreachable': 'PS5 无法访问本服务提供的安装包地址',
    'source_failed': '读取安装包数据失败',
    'source_changed': '安装过程中安装包文件被修改',
    'install_refused': '主机系统安装器拒绝安装',
    'uninstall_refused': '主机系统拒绝卸载该应用',
    'already_active': '遥控游玩配对会话已在运行，请稍后重试',
    'no_user': '主机上没有已登录且已激活的 PSN 用户',
    'not_activated': '主机当前用户尚未离线激活账号，请先在「账号与假登录」完成离线激活',
    'np_no_backup': '主机上没有找到假登录前的备份记录',
    'registry_error': '读取或写入主机系统注册表失败',
    'pin_failed': '主机生成遥控游玩配对码失败',
    'failed': '主机操作失败',
}


def _valid_ipv4(value):
    try:
        return str(ipaddress.IPv4Address(str(value or '').strip()))
    except ValueError:
        return ''


class UsbnetError(RuntimeError):
    def __init__(self, message, code='', detail='', status=None):
        super().__init__(message)
        self.code = code
        self.detail = detail
        self.status = status


def unreachable_message(ip):
    return f'PS5（{ip}）上没有运行 tom-ps5-usbnet（端口 80 / 9190 都连不上）'


class UsbnetClient:
    def __init__(self, candidates=lambda: (), ports=(80, 9190), timeout=20, ttl=60, clock=time.monotonic):
        self.candidates = candidates
        self.ports = tuple(ports)
        self.timeout = timeout
        self.ttl = ttl
        self.clock = clock
        self.lock = threading.Lock()
        self.cache = {}         # ip -> (expires, info dict or None for a failure)
        self._direct_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    # -- locating --
    def _probe(self, ip, port, timeout=2.0):
        clean_ip = _valid_ipv4(ip)
        if not clean_ip or not isinstance(port, int) or not 1 <= port <= 65535:
            return None
        url = f'http://{clean_ip}:{port}/api/info'
        try:
            with self._direct_opener.open(url, timeout=timeout) as response:
                body = response.read(1 << 20)
        except (urllib.error.URLError, OSError, ValueError):
            return None
        try:
            info = json.loads(body)
        except ValueError:
            return None
        if not isinstance(info, dict) or info.get('name') != 'tom-ps5-usbnet':
            return None
        return info

    def _check(self, ip, info, base):
        api = info.get('api')
        if not isinstance(api, int) or api < 1:
            raise UsbnetError(OUTDATED, code='outdated')
        features = info.get('features')
        try:
            link_mbps = int(info.get('link_mbps') or 0)
        except (TypeError, ValueError):
            link_mbps = 0
        try:
            max_mbps = int(info.get('max_mbps') or 0)
        except (TypeError, ValueError):
            max_mbps = 0
        parsed = urllib.parse.urlsplit(base)
        host = _valid_ipv4(parsed.hostname) or ip
        port = parsed.port or (self.ports[0] if self.ports else 80)
        return {'base': base, 'host': host, 'port': int(port),
                'mode': str(info.get('mode') or ''), 'usb_ip': _valid_ipv4(info.get('usb_ip')),
                'native_ip': _valid_ipv4(info.get('native_ip')), 'version': str(info.get('version') or ''),
                'adapter': str(info.get('adapter') or ''), 'link_mbps': link_mbps, 'max_mbps': max_mbps,
                'api': api, 'features': list(features) if isinstance(features, list) else []}

    def _probe_batch(self, targets, match_fn):
        """Probe (host, port, is_candidate) concurrently, honoring target priority order."""
        if not targets:
            return None
        pool = concurrent.futures.ThreadPoolExecutor(max_workers=min(12, len(targets)))
        futures = {pool.submit(self._probe, tip, tport): (idx, tip, tport, is_cand)
                   for idx, (tip, tport, is_cand) in enumerate(targets)}
        matches = {}
        done = set()
        try:
            for future in concurrent.futures.as_completed(futures):
                idx, tip, tport, is_cand = futures[future]
                done.add(idx)
                info = future.result()
                if info is not None and match_fn(info, is_cand):
                    matches[idx] = (tip, tport, info)
                if matches:
                    best = min(matches)
                    if all(i in done for i in range(best)):
                        tip, tport, info = matches[best]
                        return self._check(tip, info, f'http://{tip}:{tport}')
        finally:
            pool.shutdown(wait=False, cancel_futures=True)
        return None

    def _locate(self, ip):
        # Fast path: probe the direct IP first so healthy hosts never wait on offline peers.
        direct = [(ip, port, False) for port in self.ports]
        found = self._probe_batch(direct, lambda info, is_cand: True)
        if found is not None:
            return found
        # Fallback: fan out to remembered peer candidates for USB-adapter IP discovery.
        targets = []
        seen = set()
        for candidate in list(self.candidates() or ())[:16]:
            candidate = _valid_ipv4(candidate)
            if not candidate or candidate == ip or candidate in seen:
                continue
            seen.add(candidate)
            for port in self.ports:
                targets.append((candidate, port, True))
        return self._probe_batch(
            targets,
            lambda info, is_cand: ip in (_valid_ipv4(info.get('native_ip')), _valid_ipv4(info.get('usb_ip'))),
        )

    def locate(self, ip):
        ip = _valid_ipv4(ip)
        if not ip:
            raise UsbnetError('主机地址无效', code='bad_request')
        now = self.clock()
        inflight = getattr(self, '_inflight', None)
        if inflight is None:
            inflight = self._inflight = {}
        waiter = None
        leader = None
        with self.lock:
            entry = self.cache.get(ip)
            if entry and entry[0] > now:
                if entry[1] is not None:
                    return dict(entry[1])
                raise UsbnetError(unreachable_message(ip), code='unreachable')
            waiter = inflight.get(ip)
            if waiter is None:
                leader = inflight[ip] = threading.Event()
        if waiter is not None:
            waiter.wait(timeout=5.0)
            with self.lock:
                entry = self.cache.get(ip)
                if entry and entry[0] > self.clock() and entry[1] is not None:
                    return dict(entry[1])
            raise UsbnetError(unreachable_message(ip), code='unreachable')
        try:
            found = self._locate(ip)
        except UsbnetError:
            with self.lock:
                self.cache.pop(ip, None)
            raise
        finally:
            with self.lock:
                if inflight.get(ip) is leader:
                    del inflight[ip]
            leader.set()
        now = self.clock()
        with self.lock:
            if found is not None:
                expires = now + self.ttl
                self.cache[ip] = (expires, found)
                for alias in (found.get('usb_ip'), found.get('native_ip')):
                    if alias and alias != ip:
                        self.cache[alias] = (expires, found)
            else:
                self.cache[ip] = (now + 10.0, None)
        if found is None:
            raise UsbnetError(unreachable_message(ip), code='unreachable')
        return dict(found)

    def native_host(self, ip, locate=False):
        """Return the console's native IP when known, else the given IP."""
        clean = _valid_ipv4(ip)
        if not clean:
            return ip
        try:
            ep = self.locate(clean) if locate else self.cached(clean)
        except UsbnetError:
            ep = None
        if isinstance(ep, dict) and ep.get('native_ip'):
            return ep['native_ip']
        return clean

    def cached(self, ip):
        """The cached location without any network traffic, else None."""
        clean = _valid_ipv4(ip)
        if not clean:
            return None
        with self.lock:
            entry = self.cache.get(clean)
            if entry and entry[0] > self.clock() and entry[1] is not None:
                return dict(entry[1])
        return None

    def forget(self, ip=None):
        with self.lock:
            if ip is None:
                self.cache.clear()
                return
            key = str(ip)
            entry = self.cache.pop(key, None)
            if entry and entry[1]:
                for alias in (entry[1].get('usb_ip'), entry[1].get('native_ip')):
                    if alias and alias != key:
                        self.cache.pop(alias, None)

    def require(self, ip, feature):
        info = self.locate(ip)
        if feature not in info['features']:
            raise UsbnetError(OUTDATED, code='outdated')
        return info

    # -- requests --
    def request(self, ip, method, path, query=None, form=None, body=None, content_type=None,
                timeout=None, raw=False, limit=1 << 20):
        info = self.locate(ip)
        url = info['base'] + path
        if query:
            url += ('&' if '?' in url else '?') + urllib.parse.urlencode(query)
        data = None
        headers = {'Accept': 'application/json'}
        if form is not None:
            data = urllib.parse.urlencode(form).encode()
            headers['Content-Type'] = 'application/x-www-form-urlencoded'
        elif body is not None:
            data = bytes(body)
            headers['Content-Type'] = content_type or 'application/octet-stream'
        # Never an Origin header: usbnet's same-origin POST check passes requests without one.
        request = urllib.request.Request(url, data=data, method=method, headers=headers)
        try:
            with self._direct_opener.open(request, timeout=timeout or self.timeout) as response:
                body = response.read(limit + 1)
        except urllib.error.HTTPError as exc:
            payload = exc.read(4096)
            exc.close()
            code, detail = '', ''
            try:
                document = json.loads(payload)
                if isinstance(document, dict):
                    code = str(document.get('error') or '')
                    detail = str(document.get('detail') or '')
            except ValueError:
                pass
            message = _MESSAGES.get(code) or (detail if detail else '') or _MESSAGES['failed']
            if detail and message != detail and code in ('install_refused', 'uninstall_refused', 'pin_failed'):
                message = f'{message}（{detail}）'
            raise UsbnetError(message, code=code or 'failed', detail=detail, status=exc.code) from exc
        except (urllib.error.URLError, OSError) as exc:
            self.forget(ip)
            raise UsbnetError(unreachable_message(ip), code='unreachable') from exc
        if raw:
            if len(body) > limit:
                raise UsbnetError('主机返回的内容超过大小上限', code='failed')
            return body
        if len(body) > limit:
            raise UsbnetError('主机返回的内容超过大小上限', code='failed')
        try:
            return json.loads(body or b'{}')
        except ValueError as exc:
            raise UsbnetError('主机返回了无法解析的内容', code='failed') from exc
