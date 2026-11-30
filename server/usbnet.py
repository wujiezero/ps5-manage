"""Client and locator for the tom-ps5-usbnet management API on the PS5.

The console has two addresses. In USB mode usbnet answers only on the USB
adapter's own IP:80 (the console's native IP:9190 is loopback-only then);
without an adapter it answers on the native IP:9190. Callers pass whichever
IP they have: discovery hosts are native IPs (DDP/elfldr), FileProxy's host
is often the adapter IP. locate() finds the working base URL and caches it.
"""
import concurrent.futures
import json
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

OUTDATED = 'PS5 上的 tom-ps5-usbnet 版本太旧：管理功能需要 0.4.0 或更新版本'

# Chinese messages for the contract's generic error codes; endpoint-specific
# codes fall back to the detail text or the code itself.
_MESSAGES = {
    'bad_request': '请求参数不正确',
    'not_found': '主机上找不到请求的内容',
    'busy': 'PS5 上的 tom-ps5-usbnet 正在执行另一个任务',
    'unavailable': '当前固件不支持这个功能',
    'failed': '主机操作失败',
}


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

    # -- locating --
    def _probe(self, ip, port, timeout=2.0):
        url = f'http://{ip}:{port}/api/info'
        try:
            with urllib.request.urlopen(url, timeout=timeout) as response:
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
        return {'base': base, 'mode': str(info.get('mode') or ''), 'usb_ip': str(info.get('usb_ip') or ''),
                'native_ip': str(info.get('native_ip') or ''), 'version': str(info.get('version') or ''),
                'api': api, 'features': list(features) if isinstance(features, list) else []}

    def _locate(self, ip):
        # Every target is probed concurrently: an offline remembered console
        # must not cost a sequential timeout per address. Each probe is
        # bounded to 2 s, so the whole locate finishes in about that time.
        targets = [(ip, port, False) for port in self.ports]
        seen = set()
        port = self.ports[0] if self.ports else 80
        for candidate in list(self.candidates() or ())[:16]:
            candidate = str(candidate or '')
            if not candidate or candidate == ip or candidate in seen:
                continue
            seen.add(candidate)
            targets.append((candidate, port, True))
        results = {}
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(8, max(1, len(targets)))) as pool:
            futures = {pool.submit(self._probe, tip, tport): (tip, tport) for tip, tport, _ in targets}
            for future in concurrent.futures.as_completed(futures):
                results[futures[future]] = future.result()
        for tip, tport, is_candidate in targets:
            info = results.get((tip, tport))
            if info is None:
                continue
            if not is_candidate:
                return self._check(ip, info, f'http://{tip}:{tport}')
            if ip in (str(info.get('native_ip') or ''), str(info.get('usb_ip') or '')):
                return self._check(ip, info, f'http://{tip}:{tport}')
        return None

    def locate(self, ip):
        ip = str(ip)
        now = self.clock()
        with self.lock:
            entry = self.cache.get(ip)
            if entry and entry[0] > now:
                if entry[1] is not None:
                    return dict(entry[1])
                raise UsbnetError(unreachable_message(ip), code='unreachable')
        try:
            found = self._locate(ip)
        except UsbnetError:
            with self.lock:
                self.cache.pop(ip, None)
            raise
        with self.lock:
            if found is not None:
                self.cache[ip] = (now + self.ttl, found)
            else:
                self.cache[ip] = (now + 10.0, None)
        if found is None:
            raise UsbnetError(unreachable_message(ip), code='unreachable')
        return dict(found)

    def cached(self, ip):
        """The cached location without any network traffic, else None."""
        with self.lock:
            entry = self.cache.get(str(ip))
            if entry and entry[0] > self.clock() and entry[1] is not None:
                return dict(entry[1])
        return None

    def forget(self, ip):
        with self.lock:
            self.cache.pop(str(ip), None)

    def require(self, ip, feature):
        info = self.locate(ip)
        if feature not in info['features']:
            raise UsbnetError(OUTDATED, code='outdated')
        return info

    # -- requests --
    def request(self, ip, method, path, query=None, form=None, timeout=None, raw=False, limit=1 << 20):
        info = self.locate(ip)
        url = info['base'] + path
        if query:
            url += ('&' if '?' in url else '?') + urllib.parse.urlencode(query)
        data = None
        headers = {'Accept': 'application/json'}
        if form is not None:
            data = urllib.parse.urlencode(form).encode()
            headers['Content-Type'] = 'application/x-www-form-urlencoded'
        # Never an Origin header: usbnet's same-origin POST check passes requests without one.
        request = urllib.request.Request(url, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=timeout or self.timeout) as response:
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
