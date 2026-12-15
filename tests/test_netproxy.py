"""Proxy selection from the environment, with a direct connection as the default."""
import base64
import http.server
import json
import os
import socket
import struct
import tempfile
from pathlib import Path
import sys
import threading
import unittest
from unittest import mock
import urllib.request

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'server'))
import netproxy


class _Handler(http.server.BaseHTTPRequestHandler):
    """Answers any GET with the payload its server was created with."""

    def do_GET(self):
        body = self.server.payload
        self.send_response(200)
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class NetProxyTests(unittest.TestCase):
    def setUp(self):
        self.direct = self.serve(b'direct')
        self.proxy = self.serve(b'proxied')

    def serve(self, payload):
        server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), _Handler)
        server.payload = payload
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        self.addCleanup(server.server_close)
        return f'http://127.0.0.1:{server.server_address[1]}'

    def get(self, url, env):
        """Fetch through the opener the service would build for ``env``."""
        with mock.patch.dict(os.environ, env, clear=True):
            with netproxy.opener(environ=env).open(url, timeout=5) as response:
                return response.read()

    def test_no_variable_means_a_direct_connection(self):
        self.assertEqual(netproxy.lookup({}), ('', '', ''))
        self.assertEqual(netproxy.proxies({}), {})
        self.assertEqual(netproxy.status({})['configured'], False)
        self.assertEqual(self.get(self.direct, {}), b'direct')

    def test_first_variable_wins_and_credentials_are_masked(self):
        env = {'http_proxy': 'http://127.0.0.1:1',
               'https_proxy': 'http://192.0.2.50:6152',
               'PS5JB_PROXY': 'http://user:token@192.0.2.51:6152'}
        url, name, error = netproxy.lookup(env)
        self.assertEqual((url, name, error), ('http://user:token@192.0.2.51:6152', 'PS5JB_PROXY', ''))
        state = netproxy.status(env)
        self.assertEqual((state['configured'], state['variable']), (True, 'PS5JB_PROXY'))
        self.assertEqual(state['url'], 'http://***@192.0.2.51:6152')

    def test_bare_host_and_port_gain_a_scheme(self):
        self.assertEqual(netproxy.lookup({'HTTPS_PROXY': '192.0.2.50:6152'}),
                         ('http://192.0.2.50:6152', 'HTTPS_PROXY', ''))

    def test_socks_is_supported_from_the_environment(self):
        env = {'https_proxy': 'socks5://192.0.2.50:1080'}
        state = netproxy.status(env)
        self.assertTrue(state['configured'])
        self.assertEqual(state['effective_mode'], 'socks5')
        self.assertEqual(state['variable'], 'https_proxy')
        self.assertEqual(state['url'], 'socks5://192.0.2.50:1080')
        self.assertEqual(state['error'], '')
        self.assertEqual(netproxy.proxies(env), {})
        self.assertEqual(netproxy.lookup(env),
                         ('socks5://192.0.2.50:1080', 'https_proxy', ''))
        self.assertEqual(netproxy.hint({'https_proxy': 'ftp://192.0.2.50:21'}).count('不可用'), 1)

    def test_requests_use_the_proxy_unless_no_proxy_bypasses_it(self):
        proxied = {'http_proxy': self.proxy}
        self.assertEqual(self.get(self.direct, proxied), b'proxied')
        bypassed = {'http_proxy': self.proxy, 'no_proxy': '127.0.0.1'}
        self.assertEqual(self.get(self.direct, bypassed), b'direct')

    def test_seal_direct_pins_the_default_opener(self):
        env = {'http_proxy': self.proxy}
        self.addCleanup(urllib.request.install_opener, None)
        with mock.patch.dict(os.environ, env, clear=True):
            netproxy.seal_direct()
            with urllib.request.urlopen(self.direct, timeout=5) as response:
                self.assertEqual(response.read(), b'direct', 'LAN clients must stay direct')
            with netproxy.opener().open(self.direct, timeout=5) as response:
                self.assertEqual(response.read(), b'proxied', 'internet fetches still use the proxy')


def _recv_exact(sock, size):
    data = b''
    while len(data) < size:
        chunk = sock.recv(size - len(data))
        if not chunk:
            raise OSError('closed')
        data += chunk
    return data


class Socks5Proxy:
    """Minimal SOCKS5 CONNECT proxy for the tests (no auth or user/password)."""

    def __init__(self, username='', password=''):
        self.username, self.password = username, password
        self.requests = []
        self.failures = []
        self.sock = socket.socket()
        self.sock.bind(('127.0.0.1', 0))
        self.sock.listen(8)
        self.port = self.sock.getsockname()[1]
        self.closed = False
        threading.Thread(target=self._accept, daemon=True).start()

    def close(self):
        self.closed = True
        try:
            self.sock.close()
        except OSError:
            pass

    def _accept(self):
        while not self.closed:
            try:
                client, _ = self.sock.accept()
            except OSError:
                return
            threading.Thread(target=self._handle, args=(client,), daemon=True).start()

    @staticmethod
    def _pipe(src, dst):
        try:
            while True:
                data = src.recv(65536)
                if not data:
                    break
                dst.sendall(data)
        except OSError:
            pass
        finally:
            try:
                dst.shutdown(socket.SHUT_WR)
            except OSError:
                pass

    def _handle(self, client):
        target = None
        try:
            version, count = _recv_exact(client, 2)
            methods = _recv_exact(client, count)
            if self.username:
                if 0x02 not in methods:
                    client.sendall(b'\x05\xff')
                    return
                client.sendall(b'\x05\x02')
                _, user_len = _recv_exact(client, 2)
                user = _recv_exact(client, user_len).decode()
                pass_len = _recv_exact(client, 1)[0]
                password = _recv_exact(client, pass_len).decode()
                if (user, password) != (self.username, self.password):
                    client.sendall(b'\x01\x01')
                    return
                client.sendall(b'\x01\x00')
            else:
                if 0x00 not in methods:
                    client.sendall(b'\x05\xff')
                    return
                client.sendall(b'\x05\x00')
            version, command, _, family = _recv_exact(client, 4)
            if family == 1:
                host = socket.inet_ntoa(_recv_exact(client, 4))
            elif family == 4:
                host = socket.inet_ntop(socket.AF_INET6, _recv_exact(client, 16))
            else:
                host = _recv_exact(client, _recv_exact(client, 1)[0]).decode('idna')
            port = struct.unpack('!H', _recv_exact(client, 2))[0]
            self.requests.append((host, port))
            try:
                target = socket.create_connection((host, port), timeout=5)
            except OSError as exc:
                self.failures.append(str(exc))
                client.sendall(b'\x05\x05\x00\x01\x00\x00\x00\x00\x00\x00')
                return
            client.sendall(b'\x05\x00\x00\x01\x7f\x00\x00\x01\x00\x00')
            back = threading.Thread(target=self._pipe, args=(client, target), daemon=True)
            back.start()
            self._pipe(target, client)
            back.join(timeout=3)
        except OSError:
            pass
        finally:
            for item in (target, client):
                if item is not None:
                    try:
                        item.close()
                    except OSError:
                        pass


class FakeBox:
    """Reversible test cipher; enough to prove the password is not stored plainly."""

    def seal(self, ident, username, password):
        payload = base64.urlsafe_b64encode(
            json.dumps([ident, username, password]).encode()).decode()
        return 'sealed:' + payload

    def open(self, ident, blob):
        if not blob.startswith('sealed:'):
            raise ValueError('bad blob')
        got, username, password = json.loads(base64.urlsafe_b64decode(blob[7:]))
        if got != ident:
            raise ValueError('wrong id')
        return username, password


class ProxyStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(netproxy.configure, None)
        self.path = Path(self.tmp.name) / 'proxy.json'
        self.store = netproxy.ProxyStore(self.path, FakeBox())

    def test_saves_http_and_socks5_with_sealed_credentials(self):
        public = self.store.save({'mode': 'http', 'host': '192.0.2.50', 'port': 3128,
                                  'username': 'alice', 'password': '{{PASSWORD_px6k2n9d}}'})
        self.assertEqual((public['mode'], public['host'], public['port']),
                         ('http', '192.0.2.50', 3128))
        self.assertTrue(public['has_password'])
        self.assertNotIn('{{PASSWORD_px6k2n9d}}', self.path.read_text())
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.store.get()['password'], '{{PASSWORD_px6k2n9d}}')

        self.store.save({'mode': 'socks5', 'host': 'proxy.lan', 'port': 1080,
                         'username': 'alice', 'password': '', 'keep_password': True})
        self.assertEqual(self.store.get()['password'], '{{PASSWORD_px6k2n9d}}')
        reopened = netproxy.ProxyStore(self.path, FakeBox())
        self.assertEqual(reopened.public()['mode'], 'socks5')
        self.assertEqual(reopened.get()['port'], 1080)

    def test_defaults_to_environment_and_validates_inputs(self):
        self.assertEqual(self.store.public()['mode'], 'env')
        self.assertEqual(self.store.save({'mode': 'direct'})['mode'], 'direct')
        for bad in ({'mode': 'bogus'},
                    {'mode': 'http', 'host': '', 'port': 8080},
                    {'mode': 'http', 'host': 'http://192.0.2.1:8080', 'port': 8080},
                    {'mode': 'http', 'host': '192.0.2.1', 'port': 70000},
                    {'mode': 'socks5', 'host': '192.0.2.1', 'port': 'abc'}):
            with self.subTest(bad=bad), self.assertRaises(netproxy.ProxyError):
                self.store.save(bad)
        # Defaults: 8080 for HTTP, 1080 for SOCKS5.
        self.assertEqual(self.store.save({'mode': 'http', 'host': '192.0.2.1'})['port'], 8080)
        self.assertEqual(self.store.save({'mode': 'socks5', 'host': '192.0.2.1'})['port'], 1080)

    def test_configured_proxy_overrides_the_environment_and_can_be_cleared(self):
        target = self.serve(b'direct')
        proxy = self.serve(b'from-config')
        host, port = proxy.removeprefix('http://').split(':')
        with mock.patch.dict(os.environ, {'https_proxy': 'http://192.0.2.99:1'}, clear=True):
            netproxy.configure({'mode': 'http', 'host': host, 'port': int(port),
                                'username': '', 'password': '', 'credentials_ok': True})
            state = netproxy.status()
            self.assertEqual((state['configured'], state['source'], state['effective_mode']),
                             (True, 'settings', 'http'))
            self.assertEqual(state['variable'], 'proxy.json')
            with netproxy.opener().open(target, timeout=5) as response:
                self.assertEqual(response.read(), b'from-config')
            netproxy.configure({'mode': 'direct', 'host': '', 'port': 0,
                                'username': '', 'password': '', 'credentials_ok': True})
            self.assertFalse(netproxy.status()['configured'])
            with netproxy.opener().open(target, timeout=5) as response:
                self.assertEqual(response.read(), b'direct')

    def serve(self, payload):
        server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), _Handler)
        server.payload = payload
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        self.addCleanup(server.server_close)
        return f'http://127.0.0.1:{server.server_address[1]}'


class SocksTransportTests(unittest.TestCase):
    def setUp(self):
        self.addCleanup(netproxy.configure, None)
        self.direct = http.server.ThreadingHTTPServer(('127.0.0.1', 0), _Handler)
        self.direct.payload = b'through-socks'
        threading.Thread(target=self.direct.serve_forever, daemon=True).start()
        self.addCleanup(self.direct.shutdown)
        self.addCleanup(self.direct.server_close)
        self.url = f'http://127.0.0.1:{self.direct.server_address[1]}/'

    def config(self, proxy, mode='socks5', username='', password=''):
        return {'mode': mode, 'host': '127.0.0.1', 'port': proxy.port,
                'username': username, 'password': password, 'credentials_ok': True}

    def test_http_request_goes_through_socks5(self):
        proxy = Socks5Proxy()
        self.addCleanup(proxy.close)
        request = urllib.request.Request(self.url)
        with netproxy.opener(config=self.config(proxy)).open(request, timeout=5) as response:
            self.assertEqual(response.read(), b'through-socks')
        self.assertEqual(proxy.requests, [('127.0.0.1', self.direct.server_address[1])])

    def test_socks5_username_and_password(self):
        proxy = Socks5Proxy('alice', '{{PASSWORD_px6k2n9d}}')
        self.addCleanup(proxy.close)
        cred = '{{PASSWORD_px6k2n9d}}'
        good = self.config(proxy, username='alice', password=cred)
        with netproxy.opener(config=good).open(urllib.request.Request(self.url), timeout=5) as response:
            self.assertEqual(response.read(), b'through-socks')
        bad = self.config(proxy, username='alice', password='wrong')
        with self.assertRaises(OSError) as ctx:
            netproxy.opener(config=bad).open(urllib.request.Request(self.url), timeout=5)
        self.assertIn('用户名或密码不正确', str(ctx.exception))


if __name__ == '__main__':
    unittest.main()
