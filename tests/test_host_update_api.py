"""HTTP boundaries for the manuals-host (WebKit loader) update API."""
import sys
from pathlib import Path
import unittest

sys.path[:0] = [str(Path(__file__).resolve().parents[1] / 'server'), str(Path(__file__).resolve().parent)]
from test_server import HTTPTests
from host_updates import HostUpdateError


class FakeHostUpdates:
    def __init__(self):
        self.checked = 0
        self.applied = []

    def status(self):
        return {'supported': True, 'current': '0.8.1', 'latest': '0.8.4', 'available': True,
                'unit': 'ps5-host.service', 'host_path': '/opt/ps5-host/host.py',
                'job': {'state': 'installing'}}

    def check(self):
        self.checked += 1
        return self.status()

    def apply(self, version):
        if version != '0.8.4':
            raise HostUpdateError('请先检查上游更新')
        self.applied.append(version)
        return self.status()


class FakeServiceUpdates:
    def __init__(self, state='done'):
        self.state = state

    def status(self):
        return {'job': {'state': self.state}}


class HostUpdateHTTPTests(HTTPTests):
    def setUp(self):
        super().setUp()
        self.app.host_updates = FakeHostUpdates()
        self.app.updates = FakeServiceUpdates()

    def test_status_needs_a_session(self):
        self.assertEqual(self.request('GET', '/api/host/updates')[0], 401)
        cookie, _ = self.login()
        code, _, body = self.request('GET', '/api/host/updates', cookie=cookie)
        self.assertEqual(code, 200)
        self.assertEqual(body['unit'], 'ps5-host.service')

    def test_check_and_apply_need_csrf_and_accept_only_a_version(self):
        cookie, csrf = self.login()
        self.assertEqual(self.request('POST', '/api/host/updates/check', {}, cookie)[0], 403)
        code, _, _ = self.request('POST', '/api/host/updates/check', {}, cookie, csrf)
        self.assertEqual(code, 200)
        self.assertEqual(self.app.host_updates.checked, 1)
        code, _, body = self.request('POST', '/api/host/updates/apply', {'version': '0.8.4'}, cookie, csrf)
        self.assertEqual(code, 200)
        self.assertEqual(self.app.host_updates.applied, ['0.8.4'])
        code, _, body = self.request('POST', '/api/host/updates/apply', {'url': 'https://evil.invalid/a'},
                                     cookie, csrf)
        self.assertEqual(code, 400)
        self.assertIn('版本', body['error'])

    def test_host_update_is_refused_while_the_service_upgrades(self):
        self.app.updates.state = 'installing'
        cookie, csrf = self.login()
        code, _, body = self.request('POST', '/api/host/updates/apply', {'version': '0.8.4'}, cookie, csrf)
        self.assertEqual(code, 409)
        self.assertIn('升级', body['error'])
        self.assertEqual(self.app.host_updates.applied, [])

    def test_missing_manager_reports_503(self):
        self.app.host_updates = None
        cookie, _ = self.login()
        self.assertEqual(self.request('GET', '/api/host/updates', cookie=cookie)[0], 503)


if __name__ == '__main__':
    unittest.main()
