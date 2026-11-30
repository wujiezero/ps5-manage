"""The privileged half of the manuals-host update: replace, restart, roll back."""
import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'server'))
import host_update_worker as worker  # noqa: E402
from host_update_worker import UpdateError  # noqa: E402

IDENT = 'b' * 32
NEW_VERSION = '0.9.0'
OLD_VERSION = '0.8.1'


def host_script(version=NEW_VERSION, cert=True):
    lines = ['#!/usr/bin/env python3', 'import argparse', f'VERSION = "{version}"',
             'parser = argparse.ArgumentParser()',
             'parser.add_argument("--ip")', 'parser.add_argument("--no-dns", action="store_true")',
             'parser.add_argument("--http-port")']
    if cert:
        lines += ['parser.add_argument("--cert")', 'parser.add_argument("--key")']
    lines += ['parser.add_argument("--no-color", action="store_true")',
              'parser.add_argument("--verbose", action="store_true")',
              'parser.parse_args()', 'print("ok")', '']
    return '\n'.join(lines)


class WorkerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.data = self.root / 'data'
        self.deploy = self.root / 'deploy'
        self.deploy.mkdir()
        self.target = self.deploy / 'host.py'
        self.target.write_text(host_script(OLD_VERSION))
        self.source = self.data / 'host-updates' / IDENT / 'host.py'
        self.source.parent.mkdir(parents=True)
        self.source.write_text(host_script(NEW_VERSION))
        self.status_path = self.data / 'host-updates' / 'status.json'
        self.calls = []
        self.systemctl = mock.patch.object(worker, '_systemctl', side_effect=self.fake_systemctl)
        self.systemctl.start()
        self.addCleanup(self.systemctl.stop)
        self.wait = mock.patch.object(worker, '_wait_active', return_value=None)
        self.wait_mock = self.wait.start()
        self.addCleanup(self.wait.stop)

    def fake_systemctl(self, *args, timeout=30):
        self.calls.append(args)
        return SimpleNamespace(returncode=0, stdout='', stderr='')

    def spec(self, **overrides):
        value = {'schema': 1, 'id': IDENT, 'version': NEW_VERSION, 'previous': OLD_VERSION,
                 'source': str(self.source), 'sha256': hashlib.sha256(self.source.read_bytes()).hexdigest(),
                 'size': self.source.stat().st_size, 'target': str(self.target),
                 'unit': 'ps5-host.service', 'status_path': str(self.status_path),
                 'data_dir': str(self.data)}
        value.update(overrides)
        return self.write_spec(value)

    def write_spec(self, value):
        path = self.source.parent / 'spec.json'
        path.write_text(json.dumps(value))
        return path

    def status(self):
        return json.loads(self.status_path.read_text())

    def test_successful_update_backs_up_replaces_and_restarts(self):
        self.assertEqual(worker.run(self.spec()), 0)
        self.assertEqual(self.target.read_text(), host_script(NEW_VERSION))
        self.assertEqual(self.status()['state'], 'done')
        self.assertIn(('restart', 'ps5-host.service'), self.calls)
        backups = list((self.data / 'host-updates' / 'backup').iterdir())
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_text(), host_script(OLD_VERSION))
        self.assertFalse(self.source.exists(), 'staged file is cleaned up')

    def test_failed_restart_restores_the_old_file(self):
        self.wait_mock.side_effect = [UpdateError('service exited'), None]
        self.assertEqual(worker.run(self.spec()), 1)
        self.assertEqual(self.target.read_text(), host_script(OLD_VERSION))
        status = self.status()
        self.assertEqual(status['state'], 'rolled_back')
        self.assertIn('service exited', status['error'])
        self.assertEqual(sum(1 for call in self.calls if call[:1] == ('restart',)), 2)

    def test_failed_rollback_is_reported(self):
        self.wait_mock.side_effect = [UpdateError('service exited'), UpdateError('rollback failed')]
        self.assertEqual(worker.run(self.spec()), 1)
        self.assertEqual(self.status()['state'], 'failed')
        self.assertIn('回滚失败', self.status()['error'])

    def test_incompatible_cli_is_rejected_before_the_target_changes(self):
        self.source.write_text(host_script(NEW_VERSION, cert=False))
        spec = self.spec(sha256=hashlib.sha256(self.source.read_bytes()).hexdigest(),
                         size=self.source.stat().st_size)
        self.assertEqual(worker.run(spec), 1)
        self.assertEqual(self.target.read_text(), host_script(OLD_VERSION))
        status = self.status()
        self.assertEqual(status['state'], 'failed')
        self.assertIn('--cert', status['error'])
        self.assertEqual(self.calls, [], 'no restart when the smoke test fails')

    def test_checksum_and_path_traversal_are_rejected_before_any_status_write(self):
        bad = self.spec(sha256='0' * 64)
        with self.assertRaisesRegex(UpdateError, 'SHA-256'):
            worker.run(bad)
        outside = self.deploy / '..' / 'host.py'
        with self.assertRaisesRegex(UpdateError, '绝对路径'):
            worker.run(self.spec(target=str(outside)))

    def test_staged_file_must_be_inside_the_data_directory(self):
        elsewhere = self.root / 'elsewhere.py'
        elsewhere.write_text(host_script(NEW_VERSION))
        spec = self.spec(source=str(elsewhere),
                         sha256=hashlib.sha256(elsewhere.read_bytes()).hexdigest(),
                         size=elsewhere.stat().st_size)
        with self.assertRaisesRegex(UpdateError, '数据目录'):
            worker.run(spec)


if __name__ == '__main__':
    unittest.main()
