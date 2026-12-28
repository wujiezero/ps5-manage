"""Outbound HTTP(S) through the proxy configured for the service.

The admin page can save an HTTP or SOCKS5 proxy in ``<data>/proxy.json``;
when nothing is saved there the usual environment variables still apply as
before (the first non-empty one wins).  ``urllib`` has no SOCKS transport, so
this module implements the small SOCKS5 CONNECT handshake itself and plugs it
into HTTP(S) connections for the internet fetches that call :func:`opener`.

Only explicit internet downloads use :func:`opener` (release check and assets,
plugin upstream index and builds, notifications).  :func:`seal_direct` pins the
process-wide default ``urlopen`` opener to a direct connection, which keeps the
console file managers, the NAS, the local payload repository and the health
checks off the proxy even when the environment sets one for the whole service.
"""
import http.client
import ipaddress
import json
import os
import re
import socket
import struct
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

#: Read in this order; the first non-empty value wins.  ``PS5_MANAGE_PROXY`` (or
#: legacy ``PS5JB_PROXY``) lets one service be pointed at a proxy without
#: touching anything else; the remaining names are the de-facto standard ones, in
#: both spellings because ``urllib`` only honours the lower-case form.
VARIABLES = ('PS5_MANAGE_PROXY', 'PS5JB_PROXY', 'HTTPS_PROXY', 'https_proxy',
             'HTTP_PROXY', 'http_proxy', 'ALL_PROXY', 'all_proxy')
#: One address serves both schemes: GitHub and the plugin mirror are HTTPS, and
#: a plain HTTP proxy tunnels those with CONNECT.
SCHEMES = ('http', 'https')
SOCKS_SCHEMES = ('socks5', 'socks5h')
MODES = ('env', 'direct', 'http', 'socks5')
DEFAULT_PORTS = {'http': 8080, 'socks5': 1080}
TEST_URL = 'https://github.com/robots.txt'
_HOSTNAME = re.compile(r'[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?\Z')
_SOCKS_ERRORS = {
    1: '代理服务器内部错误',
    2: '代理规则不允许连接',
    3: '网络不可达',
    4: '目标主机不可达',
    5: '目标拒绝连接',
    6: 'TTL 过期',
    7: '不支持的命令',
    8: '不支持的地址类型',
}

_lock = threading.RLock()
_configured = None


class ProxyError(ValueError):
    """A proxy setting the admin page can show word for word."""


class _Socks5Error(OSError):
    pass


# ---------------------------------------------------------------- settings --

def configure(config=None):
    """Set the page-configured proxy (a ``ProxyStore.get()`` dict), or clear it."""
    global _configured
    with _lock:
        _configured = dict(config) if isinstance(config, dict) else None


def configured():
    with _lock:
        return dict(_configured) if isinstance(_configured, dict) else None


def _atomic_json(path, document):
    path = Path(path)
    temporary = path.with_name('.' + path.name + '.tmp')
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, 'w', encoding='utf-8') as stream:
        json.dump(document, stream, ensure_ascii=False, indent=1)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, path)


def _parse_port(value, default):
    if value in (None, ''):
        return default
    try:
        port = int(value)
    except (TypeError, ValueError) as exc:
        raise ProxyError('代理端口必须是数字') from exc
    if not 0 < port < 65536:
        raise ProxyError('代理端口必须在 1–65535 之间')
    return port


def _clean_host(value):
    host = str(value or '').strip()
    if host.startswith('[') and host.endswith(']'):
        host = host[1:-1]
    if not host:
        raise ProxyError('请填写代理服务器地址')
    if '://' in host or any(char in host for char in '/\\@ \t\r\n'):
        raise ProxyError('代理服务器地址只填主机名或 IP，不要带 http:// 或路径')
    try:
        ipaddress.ip_address(host)
    except ValueError:
        if not _HOSTNAME.fullmatch(host):
            raise ProxyError('代理服务器地址格式不正确')
    return host


def _compose_url(mode, host, port, username='', password=''):
    scheme = 'socks5' if mode == 'socks5' else 'http'
    authority = f'[{host}]' if ':' in host and not host.startswith('[') else host
    if username or password:
        credentials = (urllib.parse.quote(username, safe='') + ':' +
                       urllib.parse.quote(password, safe='') + '@')
    else:
        credentials = ''
    return f'{scheme}://{credentials}{authority}:{int(port)}'


def validate(raw, existing=None):
    """Validate one settings payload; returns the full config with the password."""
    if not isinstance(raw, dict):
        raise ProxyError('代理配置格式不正确')
    mode = str(raw.get('mode') or 'env').lower()
    if mode not in MODES:
        raise ProxyError('代理类型只能是 HTTP、SOCKS5、直连或跟随环境变量')
    if mode in ('env', 'direct'):
        return {'mode': mode, 'host': '', 'port': 0, 'username': '', 'password': ''}
    host = _clean_host(raw.get('host'))
    port = _parse_port(raw.get('port'), DEFAULT_PORTS[mode])
    username = str(raw.get('username') or '')[:128]
    password = raw.get('password')
    if password in (None, '') and raw.get('keep_password', True) and existing:
        password = existing.get('password', '')
    password = str(password or '')[:256]
    if any(ord(char) < 32 for char in username + password):
        raise ProxyError('代理用户名或密码包含控制字符')
    return {'mode': mode, 'host': host, 'port': port, 'username': username,
            'password': password}


class ProxyStore:
    """Persist the page-configured proxy in ``<data>/proxy.json`` (0600).

    The password is sealed with the service's shared SecretBox under the
    identifier ``proxy``; the API never returns it, only ``has_password``.
    """

    def __init__(self, path, box=None):
        self.path = Path(path)
        self.box = box
        self.lock = threading.RLock()
        self.data = self._defaults()
        try:
            document = json.loads(self.path.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            document = {}
        if isinstance(document, dict):
            mode = str(document.get('mode') or 'env').lower()
            self.data = {
                'mode': mode if mode in MODES else 'env',
                'host': str(document.get('host') or ''),
                'port': int(document.get('port') or 0) if str(document.get('port') or '').isdigit() else 0,
                'username': str(document.get('username') or ''),
                'secret': str(document.get('secret') or ''),
            }

    @staticmethod
    def _defaults():
        return {'mode': 'env', 'host': '', 'port': 0, 'username': '', 'secret': ''}

    def _write(self, document):
        _atomic_json(self.path, document)

    def get(self):
        """Full settings with the proxy password decrypted, for the runtime."""
        with self.lock:
            data = self.data
            result = {'mode': data['mode'], 'host': data['host'], 'port': data['port'],
                      'username': data['username'], 'password': '', 'credentials_ok': True}
            if data.get('secret'):
                if self.box is None:
                    result['credentials_ok'] = False
                    return result
                try:
                    username, password = self.box.open('proxy', data['secret'])
                    result['username'] = username or result['username']
                    result['password'] = password or ''
                except Exception:
                    result['credentials_ok'] = False
            return result

    def public(self):
        with self.lock:
            result = {'mode': self.data['mode'], 'host': self.data['host'],
                      'port': self.data['port'], 'username': self.data['username'],
                      'has_password': bool(self.data.get('secret'))}
            if result['has_password']:
                result['credentials_ok'] = self.get()['credentials_ok']
            return result

    def validate(self, raw, existing=None):
        return validate(raw, existing)

    def save(self, raw):
        with self.lock:
            existing = self.get()
            config = validate(raw, existing)
            secret = ''
            if config['username'] or config['password']:
                if self.box is None:
                    raise ProxyError('服务器缺少加密组件，无法保存带账号的代理')
                try:
                    secret = self.box.seal('proxy', config['username'], config['password'])
                except Exception as exc:
                    raise ProxyError(f'无法保存代理账号：{exc}') from exc
            document = {'version': 1, 'mode': config['mode'], 'host': config['host'],
                        'port': config['port'], 'username': config['username'], 'secret': secret}
            self._write(document)
            self.data = document
            return self.public()


# ---------------------------------------------------------------- resolving --

def _entry(mode, url, host, port, username, password, variable, source, error=''):
    return {'mode': mode, 'url': url, 'host': host, 'port': port, 'username': username,
            'password': password, 'variable': variable, 'source': source, 'error': error}


def _from_env(environ):
    for name in VARIABLES:
        raw = (environ.get(name) or '').strip()
        if not raw:
            continue
        url = raw if '://' in raw else 'http://' + raw
        try:
            parsed = urllib.parse.urlsplit(url)
            scheme = parsed.scheme.lower()
            host = parsed.hostname
            port = parsed.port
            username = urllib.parse.unquote(parsed.username or '')
            password = urllib.parse.unquote(parsed.password or '')
        except ValueError:
            return _entry('', '', '', 0, '', '', name, 'environment',
                          f'{name} 不是可用的代理地址')
        if scheme in SCHEMES and host:
            return _entry('http', url, host, port or 0, username, password, name, 'environment')
        if scheme in SOCKS_SCHEMES and host:
            return _entry('socks5', url, host, port or 1080, username, password, name, 'environment')
        return _entry('', '', '', 0, '', '', name, 'environment',
                      f'{name} 不是可用的 HTTP / SOCKS5 代理（只支持 http://、https://、socks5://）')
    return _entry('direct', '', '', 0, '', '', '', 'none')


def _from_config(raw, environ):
    mode = str((raw or {}).get('mode') or 'env').lower()
    if mode == 'env':
        return _from_env(environ)
    if mode == 'direct':
        return _entry('direct', '', '', 0, '', '', '', 'settings')
    if mode not in ('http', 'socks5'):
        return _entry('', '', '', 0, '', '', 'proxy.json', 'settings', '代理类型不正确')
    host = str(raw.get('host') or '')
    try:
        port = int(raw.get('port') or 0)
    except (TypeError, ValueError):
        port = 0
    username = str(raw.get('username') or '')
    password = str(raw.get('password') or '')
    if not host or not 0 < port < 65536:
        return _entry('', '', host, port, username, password, 'proxy.json', 'settings',
                      '代理配置不完整，请在设置页重新保存')
    url = _compose_url(mode, host, port, username, password)
    return _entry(mode, url, host, port, username, password, 'proxy.json', 'settings')


def _resolve(environ=None, config=None):
    if environ is not None:
        return _from_env(environ)
    raw = config if isinstance(config, dict) else configured()
    if raw is None:
        return _from_env(os.environ)
    if not raw.get('credentials_ok', True):
        return _entry('', '', str(raw.get('host') or ''), int(raw.get('port') or 0),
                      str(raw.get('username') or ''), '', 'proxy.json', 'settings',
                      '已保存的代理账号无法解密，请在设置页重新填写密码')
    return _from_config(raw, os.environ)


def lookup(environ=None):
    """Return ``(url, variable, error)`` for the proxy the service would use."""
    effective = _resolve(environ=environ)
    return effective['url'], effective['variable'], effective['error']


def proxies(environ=None):
    """Mapping for ``urllib``'s ProxyHandler; empty means "connect directly"."""
    effective = _resolve(environ=environ)
    if effective['error'] or not effective['url'] or effective['mode'] != 'http':
        return {}
    return {'http': effective['url'], 'https': effective['url']}


def masked(url):
    """The address with any credentials removed, for the admin page."""
    try:
        parsed = urllib.parse.urlsplit(url)
        port = f':{parsed.port}' if parsed.port else ''
    except ValueError:
        return '格式不正确'
    if not parsed.hostname:
        return '格式不正确'
    host = f'[{parsed.hostname}]' if ':' in parsed.hostname else parsed.hostname
    credentials = '***@' if parsed.username or parsed.password else ''
    return f'{parsed.scheme}://{credentials}{host}{port}'


def status(environ=None):
    """What the admin page shows and edits: saved fields plus the effective proxy."""
    raw = None if environ is not None else configured()
    form = raw if raw is not None else {'mode': 'env', 'host': '', 'port': 0,
                                        'username': '', 'password': ''}
    effective = _resolve(environ=environ)
    return {
        'configured': bool(effective['url']) and not effective['error'] and effective['mode'] != 'direct',
        'url': masked(effective['url']) if effective['url'] else '',
        'variable': effective['variable'],
        'source': effective['source'],
        'mode': str(form.get('mode') or 'env'),
        'effective_mode': effective['mode'],
        'host': str(form.get('host') or ''),
        'port': int(form.get('port') or 0),
        'username': str(form.get('username') or ''),
        'has_password': bool(form.get('password')) or not form.get('credentials_ok', True),
        'credentials_ok': bool(form.get('credentials_ok', True)),
        'error': effective['error'],
    }


def hint(environ=None):
    """Advice for a failed internet fetch on a network that cannot reach out.

    Appended to the error the admin page already shows, so the next step is
    readable where the failure appears instead of in a log file.
    """
    state = status(environ)
    if state['error']:
        return f'；代理配置不可用：{state["error"]}'
    if not state['configured']:
        return '；若本机无法直连外网，可在「设置 → 网络代理」配置 HTTP / SOCKS5 代理，或给服务设置 HTTPS_PROXY 后重启'
    return ''


# ------------------------------------------------------------------ SOCKS5 --

def _recv_exact(sock, size, deadline=None):
    data = b''
    while len(data) < size:
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise _Socks5Error('SOCKS5 代理握手超时')
            sock.settimeout(remaining)
        chunk = sock.recv(size - len(data))
        if not chunk:
            raise _Socks5Error('SOCKS5 代理提前关闭了连接')
        data += chunk
    return data


def _socks5_connect(proxy_host, proxy_port, target_host, target_port, username='', password='',
                    timeout=None):
    """Open a TCP tunnel to target_host:target_port through a SOCKS5 proxy."""
    if timeout is socket._GLOBAL_DEFAULT_TIMEOUT:
        timeout = None
    deadline = (time.monotonic() + float(timeout)) if timeout is not None else None
    sock = socket.create_connection((proxy_host, int(proxy_port)), timeout=timeout)
    try:
        has_auth = bool(username or password)
        methods = [0x00, 0x02] if has_auth else [0x00]
        sock.sendall(bytes([0x05, len(methods), *methods]))
        version, method = _recv_exact(sock, 2, deadline)
        if version != 5:
            raise _Socks5Error('SOCKS5 代理返回了不识别的版本')
        if method == 0x02 and has_auth:
            user = username.encode('utf-8')
            secret = password.encode('utf-8')
            if len(user) > 255 or len(secret) > 255:
                raise _Socks5Error('SOCKS5 用户名或密码过长')
            sock.sendall(bytes([0x01, len(user)]) + user + bytes([len(secret)]) + secret)
            reply = _recv_exact(sock, 2, deadline)
            if reply[0] != 0x01 or reply[1] != 0:
                raise _Socks5Error('SOCKS5 用户名或密码不正确')
        elif method != 0x00:
            raise _Socks5Error('SOCKS5 代理要求认证，但未填写用户名和密码'
                               if method == 0x02 else 'SOCKS5 代理不接受当前的认证方式')
        try:
            address = ipaddress.ip_address(target_host)
            if address.version == 4:
                encoded = b'\x01' + address.packed
            else:
                encoded = b'\x04' + address.packed
        except ValueError:
            try:
                host = target_host.encode('idna')
            except UnicodeError as exc:
                raise _Socks5Error('目标主机名格式不正确') from exc
            if len(host) > 255:
                raise _Socks5Error('目标主机名过长')
            encoded = b'\x03' + bytes([len(host)]) + host
        sock.sendall(b'\x05\x01\x00' + encoded + struct.pack('!H', int(target_port)))
        version, reply, _, family = _recv_exact(sock, 4, deadline)
        if version != 5:
            raise _Socks5Error('SOCKS5 代理返回了不识别的版本')
        if reply != 0:
            raise _Socks5Error(f'SOCKS5 代理无法连接 {target_host}:{target_port}'
                               f'（{_SOCKS_ERRORS.get(reply, f"错误 {reply}")}）')
        if family == 1:
            _recv_exact(sock, 4, deadline)
        elif family == 4:
            _recv_exact(sock, 16, deadline)
        elif family == 3:
            length = _recv_exact(sock, 1, deadline)[0]
            _recv_exact(sock, length, deadline)
        else:
            raise _Socks5Error('SOCKS5 代理返回了不支持的地址类型')
        _recv_exact(sock, 2, deadline)
        if timeout is not None:
            sock.settimeout(timeout)
        return sock
    except Exception:
        try:
            sock.close()
        except OSError:
            pass
        raise


class _SocksHTTPConnection(http.client.HTTPConnection):
    def __init__(self, host, port=None, timeout=socket._GLOBAL_DEFAULT_TIMEOUT,
                 proxy=None, **kwargs):
        super().__init__(host, port=port, timeout=timeout, **kwargs)
        self._proxy = proxy or {}

    def connect(self):
        self.sock = _socks5_connect(
            self._proxy.get('host'), self._proxy.get('port'), self.host, self.port,
            username=self._proxy.get('username', ''), password=self._proxy.get('password', ''),
            timeout=self.timeout)


class _SocksHTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, host, port=None, timeout=socket._GLOBAL_DEFAULT_TIMEOUT,
                 proxy=None, context=None, **kwargs):
        super().__init__(host, port=port, timeout=timeout, context=context, **kwargs)
        self._proxy = proxy or {}

    def connect(self):
        raw = _socks5_connect(
            self._proxy.get('host'), self._proxy.get('port'), self.host, self.port,
            username=self._proxy.get('username', ''), password=self._proxy.get('password', ''),
            timeout=self.timeout)
        try:
            self.sock = self._context.wrap_socket(raw, server_hostname=self.host)
        except Exception:
            try:
                raw.close()
            except OSError:
                pass
            raise


class _SocksHTTPHandler(urllib.request.HTTPHandler):
    def __init__(self, proxy):
        super().__init__()
        self.proxy = proxy

    def http_open(self, req):
        return self.do_open(lambda host, **kwargs: _SocksHTTPConnection(host, proxy=self.proxy, **kwargs), req)


class _SocksHTTPSHandler(urllib.request.HTTPSHandler):
    def __init__(self, proxy):
        super().__init__()
        self.proxy = proxy

    def https_open(self, req):
        return self.do_open(
            lambda host, **kwargs: _SocksHTTPSConnection(host, proxy=self.proxy, **kwargs),
            req, context=self._context)


# ------------------------------------------------------------------- opener --

def opener(redirect=None, environ=None, config=None):
    """Opener for internet fetches: the configured proxy, or a direct link."""
    effective = _resolve(environ=environ, config=config)
    if effective['error']:
        raise ProxyError(f'代理配置不可用：{effective["error"]}')
    if not effective['url'] or effective['mode'] in ('direct', ''):
        handlers = [urllib.request.ProxyHandler({})]
    elif effective['mode'] == 'http':
        handlers = [urllib.request.ProxyHandler({'http': effective['url'], 'https': effective['url']})]
    else:
        handlers = [urllib.request.ProxyHandler({}),
                    _SocksHTTPHandler(effective), _SocksHTTPSHandler(effective)]
    if redirect is not None:
        handlers.append(redirect())
    return urllib.request.build_opener(*handlers)


def probe(config=None, environ=None, timeout=15, url=None):
    """Try one explicit request through the proxy; never raises network errors."""
    target = url or TEST_URL
    started = time.monotonic()
    try:
        request = urllib.request.Request(target, headers={
            'User-Agent': 'ps5-manage-proxy-test', 'Accept': '*/*'})
        with opener(environ=environ, config=config).open(request, timeout=timeout) as response:
            response.read(4096)
            code = getattr(response, 'status', None) or response.getcode()
        return {'ok': True, 'status': int(code or 200), 'url': target,
                'elapsed_ms': int((time.monotonic() - started) * 1000)}
    except ProxyError as exc:
        return {'ok': False, 'error': str(exc),
                'elapsed_ms': int((time.monotonic() - started) * 1000)}
    except urllib.error.HTTPError as exc:
        code = exc.code
        exc.close()
        message = ('代理认证失败（HTTP 407），请检查用户名和密码' if code == 407
                   else f'目标返回 HTTP {code}')
        return {'ok': False, 'error': f'{message}（{target}）',
                'elapsed_ms': int((time.monotonic() - started) * 1000)}
    except (urllib.error.URLError, OSError, ValueError) as exc:
        reason = getattr(exc, 'reason', None) or exc
        return {'ok': False, 'error': f'无法访问 {target}：{reason}',
                'elapsed_ms': int((time.monotonic() - started) * 1000)}


def seal_direct():
    """Pin the default ``urlopen`` opener to a direct connection.

    The service runs with one environment for everything it does, so a proxy
    set for GitHub would otherwise also sit in front of the PS5, the NAS and
    the local repository.  Internet fetches build their own opener instead.
    """
    urllib.request.install_opener(
        urllib.request.build_opener(urllib.request.ProxyHandler({})))
