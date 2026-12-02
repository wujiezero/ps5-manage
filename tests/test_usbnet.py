"""UsbnetClient: locating the console's tom-ps5-usbnet and its error mapping."""
import json
import sys
import threading
import time
import unittest
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'server'))
from usbnet import UsbnetClient, UsbnetError


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        self.server.requests.append(('GET', self.path, dict(self.headers), None))
        self._answer()

    def do_POST(self):
        body = self.rfile.read(int(self.headers.get('Content-Length') or 0))
        self.server.requests.append(('POST', self.path, dict(self.headers), body))
        self._answer()

    def _answer(self):
        path = urllib.parse.urlsplit(self.path).path
        route = self.server.routes.get(path)
        if route is None:
            self.send_error(404)
            return
        status, payload = route(self) if callable(route) else route
        data = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def make_server(routes):
    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    server.routes = routes
    server.requests = []
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def info_payload(**overrides):
    payload = {'name': 'tom-ps5-usbnet', 'version': '0.4.0', 'api': 1, 'mode': 'usb',
               'usb_ip': '192.168.0.5', 'native_ip': '192.168.1.5',
               'features': ['apps', 'saves', 'standby', 'pkg_url', 'hw', 'rp_pin']}
    payload.update(overrides)
    return payload


class UsbnetTests(unittest.TestCase):
    def setUp(self):
        self.servers = []
        self.addCleanup(self._stop)

    def _stop(self):
        for server in self.servers:
            server.shutdown()
            server.server_close()

    def server(self, routes):
        server = make_server(routes)
        self.servers.append(server)
        return server

    def client(self, ports, candidates=lambda: (), ttl=60, clock=None):
        return UsbnetClient(candidates=candidates, ports=ports, timeout=5, ttl=ttl,
                            clock=clock or __import__('time').monotonic)

    def test_direct_port_80(self):
        server = self.server({'/api/info': (200, info_payload())})
        client = self.client((server.server_port, 1))
        found = client.locate('127.0.0.1')
        self.assertEqual(found['base'], f'http://127.0.0.1:{server.server_port}')
        self.assertEqual(found['usb_ip'], '192.168.0.5')
        self.assertIn('apps', found['features'])

    def test_fallback_port(self):
        server = self.server({'/api/info': (200, info_payload())})
        client = self.client((1, server.server_port))
        found = client.locate('127.0.0.1')
        self.assertEqual(found['base'], f'http://127.0.0.1:{server.server_port}')

    def test_locate_via_candidate_native_ip(self):
        # Nothing on the asked IP; a candidate answers and names that IP as its native_ip.
        server = self.server({'/api/info': (200, info_payload(native_ip='127.0.0.1', usb_ip='192.0.2.9'))})
        port_holder = [server.server_port]
        client = self.client((1, 2), candidates=lambda: ['127.0.0.1'])
        # The candidate probe uses ports[0]; point it at the server.
        client.ports = (server.server_port, 2)
        found = client.locate('127.0.0.1')
        self.assertTrue(found['base'].endswith(str(port_holder[0])))
        self.assertEqual(found['native_ip'], '127.0.0.1')

    def test_candidate_wrong_console_not_accepted(self):
        server = self.server({'/api/info': (200, info_payload(native_ip='192.0.2.99', usb_ip='192.0.2.98'))})
        client = self.client((1, 2), candidates=lambda: ['127.0.0.1'])
        client.ports = (server.server_port, 2)
        with self.assertRaises(UsbnetError) as ctx:
            client.locate('192.0.2.5')
        self.assertEqual(ctx.exception.code, 'unreachable')

    def test_outdated_api(self):
        server = self.server({'/api/info': (200, info_payload(api=0))})
        client = self.client((server.server_port, 1))
        with self.assertRaises(UsbnetError) as ctx:
            client.locate('127.0.0.1')
        self.assertEqual(ctx.exception.code, 'outdated')
        self.assertIn('0.4.0', str(ctx.exception))

    def test_require_feature(self):
        server = self.server({'/api/info': (200, info_payload(features=['apps']))})
        client = self.client((server.server_port, 1))
        client.require('127.0.0.1', 'apps')
        with self.assertRaises(UsbnetError) as ctx:
            client.require('127.0.0.1', 'hw')
        self.assertEqual(ctx.exception.code, 'outdated')

    def test_failure_cached_briefly(self):
        ticks = [100.0]
        client = self.client((1, 2), clock=lambda: ticks[0])
        for _ in range(2):
            with self.assertRaises(UsbnetError):
                client.locate('127.0.0.1')
        ticks[0] += 11.0      # failure cache is 10 s
        with self.assertRaises(UsbnetError):
            client.locate('127.0.0.1')
        self.assertIsNone(client.cached('127.0.0.1'))

    def test_success_cached_and_cached_getter(self):
        server = self.server({'/api/info': (200, info_payload())})
        client = self.client((server.server_port, 1), ttl=60)
        client.locate('127.0.0.1')
        first = len(server.requests)
        client.locate('127.0.0.1')
        self.assertEqual(len(server.requests), first)
        self.assertIsNotNone(client.cached('127.0.0.1'))
        client.forget('127.0.0.1')
        self.assertIsNone(client.cached('127.0.0.1'))

    def test_error_mapping(self):
        server = self.server({'/api/info': (200, info_payload()),
                              '/mgmt/x': (409, {'error': 'busy', 'detail': ''})})
        client = self.client((server.server_port, 1))
        with self.assertRaises(UsbnetError) as ctx:
            client.request('127.0.0.1', 'POST', '/mgmt/x')
        self.assertEqual(ctx.exception.code, 'busy')
        self.assertEqual(ctx.exception.status, 409)
        self.assertIn('另一个任务', str(ctx.exception))

    def test_error_detail_passthrough(self):
        server = self.server({'/api/info': (200, info_payload()),
                              '/mgmt/x': (502, {'error': 'install_refused', 'detail': '0x80990015'})})
        client = self.client((server.server_port, 1))
        with self.assertRaises(UsbnetError) as ctx:
            client.request('127.0.0.1', 'POST', '/mgmt/x')
        self.assertEqual(ctx.exception.detail, '0x80990015')
        self.assertIn('0x80990015', str(ctx.exception))

    def test_form_post_without_origin(self):
        server = self.server({'/api/info': (200, info_payload()),
                              '/mgmt/pkg/install': (200, {'ok': True})})
        client = self.client((server.server_port, 1))
        client.request('127.0.0.1', 'POST', '/mgmt/pkg/install', form={'url': 'http://192.0.2.1:8090/p/x.pkg'})
        method, path, headers, body = server.requests[-1]
        self.assertEqual(method, 'POST')
        self.assertNotIn('Origin', headers)
        self.assertEqual(headers.get('Content-Type'), 'application/x-www-form-urlencoded')
        self.assertEqual(urllib.parse.parse_qs(body.decode())['url'], ['http://192.0.2.1:8090/p/x.pkg'])

    def test_query_encoding_and_raw(self):
        server = self.server({'/api/info': (200, info_payload()),
                              '/mgmt/apps': (200, {'titles': []}),
                              '/mgmt/appdb': (200, b'\x00\x01rawbytes')})
        client = self.client((server.server_port, 1))
        client.request('127.0.0.1', 'GET', '/mgmt/apps', query={'title_id': 'CUSA0000 1'})
        self.assertIn('title_id=CUSA0000+1', server.requests[-1][1])
        blob = client.request('127.0.0.1', 'GET', '/mgmt/appdb', raw=True)
        self.assertEqual(blob, b'\x00\x01rawbytes')

    def blackhole(self):
        """A listener that accepts but never answers: every probe costs the full timeout."""
        import socket
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(('127.0.0.1', 0))
        listener.listen(8)
        self.addCleanup(listener.close)
        return listener.getsockname()[1]

    def test_probes_run_in_parallel(self):
        # Two blackhole ports plus blackhole candidates before the live port:
        # sequential probing would cost 2s per dead target, parallel about 2s total.
        good = self.server({'/api/info': (200, info_payload())})
        dead1, dead2 = self.blackhole(), self.blackhole()
        client = self.client((dead1, dead2, good.server_port), candidates=lambda: [])
        start = time.monotonic()
        info = client.locate('127.0.0.1')
        elapsed = time.monotonic() - start
        self.assertEqual(info['base'], f'http://127.0.0.1:{good.server_port}')
        self.assertLess(elapsed, 3.5, f'locate took {elapsed:.1f}s — probes are not parallel')

    def test_parallel_priority_order(self):
        # ip:first-port beats ip:second-port when both answer.
        first = self.server({'/api/info': (200, info_payload())})
        second = self.server({'/api/info': (200, info_payload())})
        client = self.client((first.server_port, second.server_port))
        info = client.locate('127.0.0.1')
        self.assertEqual(info['base'], f'http://127.0.0.1:{first.server_port}')

    def test_unreachable_error_forget(self):
        client = self.client((1, 2))
        with self.assertRaises(UsbnetError) as ctx:
            client.request('127.0.0.1', 'GET', '/mgmt/apps')
        self.assertEqual(ctx.exception.code, 'unreachable')

    def test_rejects_invalid_ip_and_maps_job_running(self):
        client = self.client((1, 2))
        for bad in ('', '127.0.0.1:80@evil', 'example.com'):
            with self.assertRaises(UsbnetError) as ctx:
                client.locate(bad)
            self.assertEqual(ctx.exception.code, 'bad_request')
        server = self.server({'/api/info': (200, info_payload(native_ip='192.0.2.50', usb_ip='127.0.0.1')),
                              '/mgmt/x': (409, {'error': 'job_running', 'detail': ''})})
        c2 = self.client((1, server.server_port), candidates=lambda: ['127.0.0.1'])
        with self.assertRaises(UsbnetError) as ctx:
            c2.request('192.0.2.50', 'POST', '/mgmt/x')
        self.assertEqual(ctx.exception.code, 'job_running')
        self.assertIn('正在执行', str(ctx.exception))


if __name__ == '__main__':
    unittest.main()
