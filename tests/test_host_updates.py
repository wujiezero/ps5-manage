"""Upstream ps5-webkit-autoloader checks and staging for the local manuals host."""
import hashlib
import json
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'server'))
from host_updates import (HostUpdates, HostUpdateError, RELEASES, LATEST,  # noqa: E402
                          discover_host_path, newer, read_version, release_from_document)

VERSION = '0.8.4'
PAYLOAD = b'#!/usr/bin/env python3\nVERSION = "0.8.4"\nBUILD_TIME = "2026-11-23"\n'
ASSET = f'webkit-autoloader-host_v{VERSION}.py'
URL = f'{RELEASES}/download/v{VERSION}/{ASSET}'


def sha(data):
    return hashlib.sha256(data).hexdigest()


def release_document(**overrides):
    document = {'tag_name': f'v{VERSION}', 'draft': False, 'prerelease': False,
                'published_at': '2026-11-23T01:00:21Z', 'body': 'release notes',
                'assets': [{'name': ASSET, 'browser_download_url': URL, 'size': len(PAYLOAD),
                            'digest': 'sha256:' + sha(PAYLOAD)}]}
    document.update(overrides)
    return document


class ReleaseDocumentTests(unittest.TestCase):
    def test_release_with_linux_asset_and_digest_is_accepted(self):
        release = release_from_document(release_document())
        self.assertEqual(release['latest'], '0.8.4')
        self.assertEqual(release['asset'], URL)
        self.assertEqual(release['checksum'], sha(PAYLOAD))
        self.assertEqual(release['notes'], 'release notes')

    def test_missing_digest_or_wrong_url_is_rejected(self):
        document = release_document()
        document['assets'][0].pop('digest')
        with self.assertRaisesRegex(HostUpdateError, '摘要'):
            release_from_document(document)
        document = release_document()
        document['assets'][0]['browser_download_url'] = 'https://evil.example/host.py'
        with self.assertRaisesRegex(HostUpdateError, '地址'):
            release_from_document(document)

    def test_draft_and_unversioned_tag_are_rejected(self):
        with self.assertRaises(HostUpdateError):
            release_from_document(release_document(draft=True))
        with self.assertRaises(HostUpdateError):
            release_from_document(release_document(prerelease=True))
        with self.assertRaises(HostUpdateError):
            release_from_document(release_document(tag_name='latest'))

    def test_versions_compare_numerically_and_read_from_header(self):
        self.assertTrue(newer('0.8.4', '0.8.1'))
        self.assertTrue(newer('0.10.0', '0.9.9'))
        self.assertFalse(newer('0.8.1', '0.8.1'))
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'host.py'
            path.write_text(PAYLOAD.decode())
            self.assertEqual(read_version(path), '0.8.4')
            path.write_text('print("no version")\n')
            self.assertEqual(read_version(path), '')
            self.assertEqual(read_version(Path(directory) / 'missing.py'), '')


class HostUpdatesTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.data = self.root / 'data'
        self.program = self.root / 'program'
        self.program.mkdir()
        (self.program / 'host_update_worker.py').write_text('# worker placeholder\n')
        self.host = self.root / 'deploy' / 'host.py'
        self.host.parent.mkdir()
        self.host.write_text('#!/usr/bin/env python3\nVERSION = "0.8.1"\n')
        self.launched = []
        self.manager = HostUpdates(self.data, host_path=self.host, unit='ps5-host.service',
                                   program_dir=self.program, fetch=self.fetch,
                                   launcher=lambda spec: self.launched.append(Path(spec)))

    def fetch(self, url, limit):
        if url == LATEST:
            return json.dumps(release_document()).encode()
        if url == URL:
            return PAYLOAD
        raise AssertionError(url)

    def test_check_reports_the_newer_upstream_without_starting_a_job(self):
        status = self.manager.check()
        self.assertEqual((status['current'], status['latest'], status['available']),
                         ('0.8.1', '0.8.4', True))
        self.assertEqual(status['job'], None)
        self.assertEqual(self.launched, [])

    def test_apply_stages_verified_bytes_and_hands_off_to_the_privileged_worker(self):
        self.manager.check()
        status = self.manager.apply('0.8.4')
        self.assertEqual(status['job']['state'], 'installing')
        self.assertEqual(len(self.launched), 1)
        spec = json.loads(self.launched[0].read_text())
        self.assertEqual((spec['version'], spec['previous'], spec['target'], spec['unit']),
                         ('0.8.4', '0.8.1', str(self.host.resolve()), 'ps5-host.service'))
        staged = Path(spec['source'])
        self.assertEqual(staged.read_bytes(), PAYLOAD)
        self.assertEqual(spec['sha256'], sha(PAYLOAD))
        self.assertTrue(staged.is_relative_to(self.manager.data_dir))

    def test_checksum_mismatch_fails_without_launching(self):
        self.manager.check()
        original = self.manager.fetch
        self.manager.fetch = lambda url, limit: b'x' * len(PAYLOAD) if url == URL else original(url, limit)
        status = self.manager.apply('0.8.4')
        self.assertEqual(status['job']['state'], 'failed')
        self.assertIn('SHA-256', status['job']['error'])
        self.assertEqual(self.launched, [])

    def test_apply_requires_a_fresh_checked_release(self):
        with self.assertRaisesRegex(HostUpdateError, '先检查'):
            self.manager.apply('0.8.4')
        self.manager.check()
        with self.assertRaisesRegex(HostUpdateError, '最新版本'):
            self.manager.apply('0.8.3')

    def test_installed_newer_than_upstream_is_not_offered(self):
        self.host.write_text('#!/usr/bin/env python3\nVERSION = "0.9.0"\n')
        status = self.manager.check()
        self.assertFalse(status['available'])
        self.assertEqual(status['current'], '0.9.0')

    def test_missing_host_or_worker_is_unsupported(self):
        self.host.unlink()
        status = self.manager.check()
        self.assertFalse(status['supported'])
        self.assertIn('host.py', status['unsupported_reason'])
        with self.assertRaises(HostUpdateError):
            self.manager.apply('0.8.4')

    def test_network_failure_is_reported_and_keeps_the_last_release(self):
        self.manager.check()
        self.manager.fetch = mock.Mock(side_effect=urllib.error.HTTPError(URL, 503, 'busy', {}, None))
        status = self.manager.check()
        self.assertIn('HTTP 503', status['check_error'])
        self.assertEqual(status['latest'], '0.8.4')
        self.assertFalse(status['available'])

    def test_stale_job_is_recovered_from_the_installed_version(self):
        directory = self.data / 'host-updates'
        directory.mkdir(parents=True)
        self.host.write_text(PAYLOAD.decode())
        job = {'id': 'a' * 32, 'state': 'restarting', 'version': '0.8.4',
               'previous': '0.8.1', 'updated_at': 0, 'error': ''}
        (directory / 'status.json').write_text(json.dumps(job))
        with mock.patch('host_updates._systemctl',
                        return_value=type('R', (), {'returncode': 1, 'stdout': ''})()):
            status = self.manager.status()
        self.assertEqual(status['job']['state'], 'done')

    def test_discovery_prefers_the_script_the_unit_actually_runs(self):
        output = ('{ path=/usr/bin/python3 ; '
                  f'argv[]=/usr/bin/python3 {self.host} --ip 192.0.2.1 ; '
                  'ignore_errors=no ; start_time=[n/a] ; stop_time=[n/a] ; pid=0 ; '
                  'code=(null) ; status=0/0 }')
        with mock.patch('host_updates._systemctl',
                        return_value=type('R', (), {'stdout': output, 'returncode': 0})()):
            self.assertEqual(discover_host_path('ps5-host.service', self.program), self.host)
        with mock.patch('host_updates._systemctl',
                        return_value=type('R', (), {'stdout': '', 'returncode': 1})()):
            fallback = (self.program / 'host.py',)
            self.assertEqual(discover_host_path('ps5-host.service', self.program, fallback),
                             self.program / 'host.py')


if __name__ == '__main__':
    unittest.main()
