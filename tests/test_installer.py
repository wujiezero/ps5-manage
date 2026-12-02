"""Installer safety: dry-run must print a plan and touch nothing."""
import ast
import importlib.util
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
INSTALLER = REPO / 'installer' / '__main__.py'
# Programs started by the systemd units (host.py is downloaded, not ours), and the
# unrar worker that ps5-manage starts through systemd-run.
ENTRY_POINTS = ('server.py', 'payload_repo.py', 'extract_worker.py')


def local_imports(entry):
    """Every server/*.py reachable from an entry point, including function-level imports."""
    server = REPO / 'server'
    seen, todo = set(), [entry]
    while todo:
        name = todo.pop()
        if name in seen:
            continue
        seen.add(name)
        tree = ast.parse((server / name).read_text(encoding='utf-8'))
        for node in ast.walk(tree):
            modules = []
            if isinstance(node, ast.Import):
                modules = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
                modules = [node.module]
            for module in modules:
                candidate = module.split('.')[0] + '.py'
                if (server / candidate).is_file():
                    todo.append(candidate)
    return seen


def load_installer():
    spec = importlib.util.spec_from_file_location('ps5jb_installer', INSTALLER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class ComponentVersionTests(unittest.TestCase):
    def test_web_updated_component_version_is_read_from_header(self):
        module = load_installer()
        self.assertEqual(module.component_version(b'#!/usr/bin/env python3\nVERSION = "0.8.5"\n'),
                         (0, 8, 5))
        self.assertEqual(module.component_version(b'#!/usr/bin/env python3\n'), ())


class InstallerDryRunTests(unittest.TestCase):
    def run_installer(self, *args):
        return subprocess.run([sys.executable, str(INSTALLER), *args],
                              capture_output=True, text=True, timeout=120)

    def test_dry_run_plans_without_writing(self):
        with tempfile.TemporaryDirectory() as tmp:
            prefix = Path(tmp) / 'root'
            result = self.run_installer('--prefix', str(prefix), '--host-ip', '192.0.2.10',
                                        '--dry-run', '--no-payloads', '--no-manuals-host',
                                        '--no-firewall', '--no-services')
            self.assertEqual(result.returncode, 0, result.stderr)
            for marker in ('[1/9]', '[2/9]', '[5/9]', '[9/9]', '管理页面'):
                self.assertIn(marker, result.stdout)
            self.assertFalse(prefix.exists(), 'dry-run must not create the install prefix')

    def test_every_imported_server_module_is_installed(self):
        installed = set(load_installer().server_modules())
        for entry in ENTRY_POINTS:
            needed = local_imports(entry)
            self.assertIn('settings.py', local_imports('server.py'))
            self.assertFalse(needed - installed, f'{entry} imports modules the installer skips')
        # The modules that were once forgotten.
        self.assertTrue({'ftp_files.py', 'nas.py', 'power.py', 'titles.py', 'archive.py', 'unrar.py',
                         'extract_worker.py'} <= installed)

    def test_dry_run_copies_all_modules_and_data(self):
        with tempfile.TemporaryDirectory() as tmp:
            prefix = Path(tmp) / 'root'
            result = self.run_installer('--prefix', str(prefix), '--host-ip', '192.0.2.10',
                                        '--dry-run', '--no-payloads', '--no-manuals-host',
                                        '--no-firewall', '--no-services')
            self.assertEqual(result.returncode, 0, result.stderr)
            for name in sorted(local_imports('server.py') | local_imports('payload_repo.py')):
                self.assertRegex(result.stdout, rf'copy \S*/server/{name} -> \S*/{name}\n')
            self.assertRegex(result.stdout, r'copy \S*/titledb/titles\.json -> \S*/titledb/titles\.json')

    def test_dry_run_reports_no_bad_port(self):
        result = self.run_installer('--dry-run', 'doctor', '--host-ip', '192.0.2.10')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('doctor', result.stdout)
        self.assertIn('解压引擎', result.stdout)

    def test_with_extract_plans_the_packages(self):
        from unittest import mock
        installer = load_installer()
        for candidate, expected in (('  Candidate: 1:6.2.6-1+deb12u1\n', installer.EXTRACT_PACKAGES),
                                    ('  Candidate: (none)\n', tuple(p for p in installer.EXTRACT_PACKAGES
                                                                    if p != 'libunrar5'))):
            with tempfile.TemporaryDirectory() as tmp:
                layout = installer.Layout(prefix=Path(tmp), host_ip='192.0.2.10', dry_run=True, extract=True)
                runner = installer.Runner(layout)
                policy = subprocess.CompletedProcess([], 0, 'libunrar5:\n' + candidate, '')
                with mock.patch.object(installer.shutil, 'which', return_value='/usr/bin/apt-get'), \
                        mock.patch.object(installer.subprocess, 'run', return_value=policy):
                    installer.install_extract(layout, runner)
                self.assertEqual(runner.actions[-1][:4], ['apt-get', 'install', '-y', '--no-install-recommends'])
                self.assertEqual(tuple(runner.actions[-1][4:]), tuple(expected))
            layout = installer.Layout(prefix=Path(tmp), host_ip='192.0.2.10', dry_run=True)
            runner = installer.Runner(layout)
            installer.install_extract(layout, runner)
            self.assertEqual(runner.actions, [], 'nothing without --with-extract')

    def test_uninstall_removes_recovery_units(self):
        installer = load_installer()
        with tempfile.TemporaryDirectory() as tmp:
            layout = installer.Layout(prefix=Path(tmp).resolve(), dry_run=True)
            for name in ('ps5-manage-update-recovery.service',
                         'ps5-manage.service.d/update-recovery.conf',
                         'ps5-manage-repo.service.d/update-recovery.conf',
                         'ps5-manage.service.d/proxy.conf',
                         'ps5-jb-server-update-recovery.service'):
                path = layout.systemd_dir / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text('stale')
            runner = installer.Runner(layout)
            installer.cmd_uninstall(layout, runner=runner)
            self.assertTrue(any(action and action[0:2] == ['rm', '-f']
                                and action[-1].endswith('ps5-manage-update-recovery.service')
                                for action in runner.actions))
            self.assertTrue(any(action and action[0:2] == ['rm', '-f']
                                and action[-1].endswith('ps5-manage.service.d/proxy.conf')
                                for action in runner.actions), runner.actions)
            self.assertTrue(any(action and action[0:2] == ['rm', '-f']
                                and action[-1].endswith('ps5-jb-server-update-recovery.service')
                                for action in runner.actions))

    def test_proxy_writes_a_dropin_for_the_configured_service(self):
        installer = load_installer()
        with tempfile.TemporaryDirectory() as tmp:
            layout = installer.Layout(prefix=Path(tmp).resolve(), host_ip='192.0.2.10',
                                      dry_run=True, proxy='http://192.0.2.50:6152')
            runner = installer.Runner(layout)
            installer.install_units(layout, runner)
            written = [action for action in runner.actions
                       if action[:2] == ['write', str(layout.proxy_dropin)]]
            self.assertEqual(len(written), 1, runner.actions)
            self.assertEqual(layout.proxy_dropin,
                             layout.systemd_dir / 'ps5-manage.service.d/proxy.conf')
            body = installer.proxy_dropin_text('http://192.0.2.50:6152')
            self.assertIn('Environment="https_proxy=http://192.0.2.50:6152"', body)
            self.assertEqual(runner.actions[-1][:1], ['systemctl'])

    def test_proxy_rejects_non_http_schemes(self):
        result = self.run_installer('--proxy', 'socks5://192.0.2.50:1080', '--dry-run')
        self.assertEqual(result.returncode, 2)
        self.assertIn('SOCKS', result.stderr)
        bad = self.run_installer('--proxy', 'http://192.0.2.50:8080\nExecStart=/bin/sh', '--dry-run')
        self.assertEqual(bad.returncode, 2)
        unit_text = (REPO / 'systemd' / 'ps5-manage.service').read_text()
        self.assertIn('@ETC@', unit_text)
        repo_unit = (REPO / 'systemd' / 'ps5-manage-repo.service').read_text()
        self.assertNotIn('User=root', repo_unit)

    def test_unknown_flag_fails(self):
        result = self.run_installer('--nope')
        self.assertNotEqual(result.returncode, 0)


if __name__ == '__main__':
    unittest.main()


class DependencyInstallTests(unittest.TestCase):
    """install.sh brings missing system packages in instead of stopping."""

    def plan(self, missing_probes, manager='apt-get', **layout_args):
        import io
        from contextlib import redirect_stdout
        installer = load_installer()
        layout = installer.Layout(prefix=Path('/'), dry_run=True, **layout_args)
        runner = installer.Runner(layout)
        present = lambda probe: probe[1] not in missing_probes  # noqa: E731
        which = lambda name: '/usr/bin/' + name if name == manager else None  # noqa: E731
        output = io.StringIO()
        with redirect_stdout(output):
            installer.install_dependencies(layout, runner, present=present, which=which)
        return runner.actions, output.getvalue()

    def test_missing_required_packages_are_installed_with_apt(self):
        actions, _ = self.plan({'import dns.message', 'nft', 'conntrack'})
        self.assertEqual(actions, [['apt-get', 'install', '-y', '--no-install-recommends',
                                    'python3-dnspython', 'nftables', 'conntrack']])

    def test_optional_smb_is_a_separate_best_effort_install(self):
        actions, _ = self.plan({'openssl', 'import smbc'})
        self.assertEqual(actions[0][-1], 'openssl')
        self.assertEqual(actions[1][-1], 'python3-smbc')

    def test_package_names_follow_the_distribution(self):
        actions, _ = self.plan({'import dns.message', 'conntrack'}, manager='dnf')
        self.assertEqual(actions, [['dnf', 'install', '-y', 'python3-dns', 'conntrack-tools']])

    def test_no_firewall_skips_gateway_tools_and_no_deps_installs_nothing(self):
        actions, _ = self.plan({'nft', 'conntrack'}, no_firewall=True)
        self.assertEqual(actions, [])
        actions, text = self.plan({'openssl'}, no_deps=True)
        self.assertEqual(actions, [])
        self.assertIn('openssl', text)

    def test_nothing_missing_runs_nothing(self):
        actions, text = self.plan(set())
        self.assertEqual(actions, [])
        self.assertIn('依赖齐全', text)


class WebFilesTests(unittest.TestCase):
    def test_installer_copies_every_shipped_web_file(self):
        installer = load_installer()
        names = installer.web_files()
        self.assertTrue({'index.html', 'app.js', 'style.css'} <= set(names))
        sys.path.insert(0, str(REPO / 'scripts'))
        import build_release
        self.assertEqual(names, [path.name for path in build_release.web_files(REPO)])


class InterfaceTests(unittest.TestCase):
    def test_installer_shares_the_service_detection(self):
        from unittest import mock
        installer = load_installer()
        sys.path.insert(0, str(REPO / 'server'))
        import settings
        with mock.patch.object(settings, 'detect_interface', return_value='ens18') as detect:
            self.assertEqual(installer.interface_name('192.0.2.10'), 'ens18')
            detect.assert_called_once_with('192.0.2.10')
            self.assertEqual(installer.interface_name('192.0.2.10', 'vmbr0'), 'vmbr0')
            self.assertEqual(installer.interface_name('192.0.2.10', 'bad"name'), 'ens18')

    def test_configured_interface_survives_upgrades(self):
        installer = load_installer()
        with tempfile.TemporaryDirectory() as tmp:
            layout = installer.Layout(prefix=Path(tmp), host_ip='192.0.2.10', dry_run=True)
            self.assertEqual(installer.configured_interface(layout), '')
            layout.config.parent.mkdir(parents=True)
            layout.config.write_text('[network]\ninterface = "ens18"\n')
            self.assertEqual(installer.configured_interface(layout), 'ens18')

    def test_doctor_prints_the_interface(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / 'etc/ps5-manage/config.toml'
            config.parent.mkdir(parents=True)
            config.write_text('[network]\nhost_ip = "192.0.2.10"\nsubnet = "192.0.2.0/24"\n'
                              'upstream_dns = "192.0.2.1"\ninterface = "ens18"\n')
            result = subprocess.run([sys.executable, str(INSTALLER), '--dry-run', 'doctor',
                                     '--prefix', tmp], capture_output=True, text=True, timeout=120)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn('网关网卡     ens18（配置）', result.stdout)

    def test_migrates_legacy_ps5_jb_server_layout_on_upgrade(self):
        installer = load_installer()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            (root / 'etc/ps5-jb-server').mkdir(parents=True)
            (root / 'etc/ps5-jb-server/config.toml').write_text(
                '[network]\nhost_ip = "192.0.2.10"\nsubnet = "192.0.2.0/24"\n'
                '[paths]\ndata = "/var/lib/ps5-jb-server"\nrepo = "/srv/ps5-jb-server"\n'
                'static = "/opt/ps5-jb-server/web"\ncerts = "/etc/ps5-jb-server/tls"\n'
            )
            (root / 'var/lib/ps5-jb-server').mkdir(parents=True)
            (root / 'var/lib/ps5-jb-server/hosts.json').write_text('{"192.0.2.20":{}}')
            (root / 'srv/ps5-jb-server/payloads').mkdir(parents=True)
            layout = installer.Layout(prefix=root, host_ip='192.0.2.10', no_services=True)
            installer.migrate_legacy_layout(layout, installer.Runner(layout))
            self.assertTrue((layout.data / 'hosts.json').exists())
            self.assertTrue((layout.repo / 'payloads').exists())
            migrated = layout.config.read_text()
            self.assertIn('/var/lib/ps5-manage', migrated)
            self.assertIn('/etc/ps5-manage/tls', migrated)
            self.assertNotIn('ps5-jb-server', migrated)
