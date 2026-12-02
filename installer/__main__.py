#!/usr/bin/env python3
"""Install ps5-manage on a Debian/Ubuntu LXC or VM.

    sudo ./install.sh                 # install or upgrade
    sudo ./install.sh --dry-run       # print every action, change nothing
    sudo ./install.sh --uninstall     # stop services and remove installed files
    ./install.sh doctor               # report current state

Everything is parameterised: --prefix moves all paths under one directory, which
is how the installer is tested without touching a real deployment.
"""
import argparse
import base64
import hashlib
import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
UNIT_FILES = ('ps5-manage.service', 'ps5-manage-host.service', 'ps5-manage-repo.service')
LEGACY_UNIT_FILES = ('ps5-jb-server.service', 'ps5-jb-host.service', 'ps5-jb-repo.service')
NFT_FILE = '90-ps5-manage.nft'
SYSCTL_FILE = '90-ps5-manage.conf'
LEGACY_NFT_FILE = '90-ps5-jb-server.nft'
LEGACY_SYSCTL_FILE = '90-ps5-jb-server.conf'
PORT_NAMES = {'dns': 53, 'http': 80, 'https': 443, 'admin': 8443, 'repo': 8080}


class StepError(RuntimeError):
    pass


def valid_proxy(url):
    """Ensure --proxy is a clean http(s) URL without control chars or quotes."""
    if not url or not url.startswith(('http://', 'https://')):
        return False
    if any(ord(ch) <= 32 or ch in '"\'\\' for ch in url):
        return False
    parsed = urllib.parse.urlsplit(url)
    return bool(parsed.hostname)


def proxy_dropin_text(proxy):
    """systemd drop-in: the service reads the proxy from its environment."""
    if not valid_proxy(proxy):
        raise ValueError('无效的代理地址')
    return ('# Written by the ps5-manage installer; delete this file for a direct connection.\n'
            '[Service]\n'
            f'Environment="http_proxy={proxy}"\n'
            f'Environment="https_proxy={proxy}"\n')


def web_files():
    """Front-end files to install; same rule as the release builder and the web updater."""
    sys.path.insert(0, str(REPO / 'server'))
    from version import WEB_FILE_PATTERN
    pattern = re.compile(WEB_FILE_PATTERN + r'\Z')
    return sorted(path.name for path in (REPO / 'web').iterdir()
                  if path.is_file() and pattern.match(path.name))


def server_modules():
    """File names of all server modules that get installed into the program directory."""
    return sorted(path.name for path in (REPO / 'server').glob('*.py'))


@dataclass
class Layout:
    prefix: Path = Path('/')
    host_ip: str = ''
    subnet: str = ''
    upstream_dns: str = ''
    ports: dict = field(default_factory=lambda: dict(PORT_NAMES))
    systemd_dir: Path = Path('/etc/systemd/system')
    access_file: Path = Path('/root/ps5-manage-access.txt')
    dry_run: bool = False
    no_firewall: bool = False
    no_services: bool = False
    no_payloads: bool = False
    no_manuals_host: bool = False
    extract: bool = False
    no_deps: bool = False
    proxy: str = ''            # http(s) proxy for GitHub downloads; '' = direct
    upgrade: bool = False

    # derived
    opt: Path = field(init=False)
    etc: Path = field(init=False)
    data: Path = field(init=False)
    repo: Path = field(init=False)
    certs: Path = field(init=False)
    config: Path = field(init=False)
    nft: Path = field(init=False)
    nftables_conf: Path = field(init=False)
    sysctl: Path = field(init=False)

    def __post_init__(self):
        prefix = Path(self.prefix)
        self.opt = prefix / 'opt/ps5-manage'
        self.etc = prefix / 'etc/ps5-manage'
        self.data = prefix / 'var/lib/ps5-manage'
        self.repo = prefix / 'srv/ps5-manage'
        self.certs = self.etc / 'tls'
        self.config = self.etc / 'config.toml'
        self.nft = prefix / 'etc/nftables.d' / NFT_FILE
        self.nftables_conf = prefix / 'etc/nftables.conf'
        self.sysctl = prefix / 'etc/sysctl.d' / SYSCTL_FILE
        if prefix != Path('/'):
            self.systemd_dir = prefix / 'etc/systemd/system'
            self.access_file = prefix / 'root/ps5-manage-access.txt'

    @property
    def proxy_dropin(self):
        return self.systemd_dir / 'ps5-manage.service.d' / 'proxy.conf'


class Runner:
    def __init__(self, layout):
        self.layout = layout
        self.actions = []

    def run(self, argv, check=True, capture=True):
        self.actions.append(argv)
        line = '  $ ' + ' '.join(str(part) for part in argv)
        if self.layout.dry_run:
            print(line + '   (dry-run)')
            return subprocess.CompletedProcess(argv, 0, '', '')
        print(line)
        # Keep our own buffered lines ahead of a child that writes to the same log.
        sys.stdout.flush()
        return subprocess.run(argv, check=check, capture_output=capture, text=True)

    def note(self, text):
        print('  · ' + text)

    def mkdir(self, path, mode=0o755):
        self.actions.append(['mkdir', str(path)])
        if self.layout.dry_run:
            print(f'  + mkdir -p {path} ({oct(mode)})')
            return
        Path(path).mkdir(parents=True, exist_ok=True)
        os.chmod(path, mode)

    def write(self, path, content, mode=0o644):
        self.actions.append(['write', str(path)])
        if self.layout.dry_run:
            print(f'  + write {path} ({len(content)} bytes, {oct(mode)})')
            return
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + '.tmp')
        tmp.write_text(content)
        os.chmod(tmp, mode)
        os.replace(tmp, path)

    def copy_file(self, source, target):
        self.actions.append(['copy', str(source), str(target)])
        if self.layout.dry_run:
            print(f'  + copy {source} -> {target}')
            return
        target = Path(target)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target)

    def copy_tree(self, source, target):
        self.actions.append(['copy', str(source), str(target)])
        if self.layout.dry_run:
            print(f'  + copy {source} -> {target}')
            return
        if target.exists():
            shutil.rmtree(target)
        shutil.copytree(source, target)

    def move_path(self, source, target):
        self.actions.append(['move', str(source), str(target)])
        if self.layout.dry_run:
            print(f'  + move {source} -> {target}')
            return
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(source), str(target))


# ---------------------------------------------------------------- dependencies

# What the installer and the services need from the system, and how to tell
# whether each one is already there. Package names differ per distribution;
# None means "this manager has no package for it" (the probe then reports it).
DEPENDENCIES = (
    # key, required, probe, packages per manager
    ('openssl', True, ('bin', 'openssl'),
     {'apt': 'openssl', 'dnf': 'openssl', 'yum': 'openssl', 'apk': 'openssl',
      'pacman': 'openssl', 'zypper': 'openssl'}),
    ('ca-certificates', True, ('file', '/etc/ssl/certs/ca-certificates.crt', '/etc/pki/tls/certs/ca-bundle.crt',
                               '/etc/ssl/ca-bundle.pem', '/etc/ssl/cert.pem'),
     {'apt': 'ca-certificates', 'dnf': 'ca-certificates', 'yum': 'ca-certificates',
      'apk': 'ca-certificates', 'pacman': 'ca-certificates', 'zypper': 'ca-certificates'}),
    ('dnspython', True, ('py', 'import dns.message'),
     {'apt': 'python3-dnspython', 'dnf': 'python3-dns', 'yum': 'python3-dns', 'apk': 'py3-dnspython',
      'pacman': 'python-dnspython', 'zypper': 'python3-dnspython'}),
    ('cryptography', True, ('py', 'from cryptography.hazmat.primitives.ciphers.aead import AESGCM'),
     {'apt': 'python3-cryptography', 'dnf': 'python3-cryptography', 'yum': 'python3-cryptography',
      'apk': 'py3-cryptography', 'pacman': 'python-cryptography', 'zypper': 'python3-cryptography'}),
    ('nftables', 'firewall', ('bin', 'nft'),
     {'apt': 'nftables', 'dnf': 'nftables', 'yum': 'nftables', 'apk': 'nftables',
      'pacman': 'nftables', 'zypper': 'nftables'}),
    # sysctl switches IPv4 forwarding; ip reads interfaces and routes. Minimal
    # container images ship neither.
    ('sysctl', True, ('bin', 'sysctl'),
     {'apt': 'procps', 'dnf': 'procps-ng', 'yum': 'procps-ng', 'apk': 'procps',
      'pacman': 'procps-ng', 'zypper': 'procps'}),
    ('ip', True, ('bin', 'ip'),
     {'apt': 'iproute2', 'dnf': 'iproute', 'yum': 'iproute', 'apk': 'iproute2',
      'pacman': 'iproute2', 'zypper': 'iproute2'}),
    # Gateway connections on the activity page come from `conntrack -L`.
    ('conntrack', 'firewall', ('bin', 'conntrack'),
     {'apt': 'conntrack', 'dnf': 'conntrack-tools', 'yum': 'conntrack-tools', 'apk': 'conntrack-tools',
      'pacman': 'conntrack-tools', 'zypper': 'conntrack-tools'}),
    # SMB for NAS storage: useful, not required. A failure here never stops the install.
    ('smbc', False, ('py', 'import smbc'),
     {'apt': 'python3-smbc', 'dnf': 'python3-pysmbc', 'yum': None, 'apk': None,
      'pacman': None, 'zypper': 'python3-pysmbc'}),
)

PACKAGE_MANAGERS = (
    # name, executable, install command, refresh command (run once if the first install fails)
    ('apt', 'apt-get', ['apt-get', 'install', '-y', '--no-install-recommends'], ['apt-get', 'update']),
    ('dnf', 'dnf', ['dnf', 'install', '-y'], None),
    ('yum', 'yum', ['yum', 'install', '-y'], None),
    ('apk', 'apk', ['apk', 'add', '--no-cache'], ['apk', 'update']),
    ('pacman', 'pacman', ['pacman', '-S', '--noconfirm', '--needed'], ['pacman', '-Sy']),
    ('zypper', 'zypper', ['zypper', '--non-interactive', 'install'], ['zypper', '--non-interactive', 'refresh']),
)


def package_manager(which=shutil.which):
    for name, executable, install, refresh in PACKAGE_MANAGERS:
        if which(executable):
            return name, install, refresh
    return None, None, None


def dependency_present(probe, which=shutil.which, python=sys.executable):
    kind, *values = probe
    if kind == 'bin':
        return which(values[0]) is not None
    if kind == 'file':
        return any(Path(value).is_file() for value in values)
    return subprocess.run([python, '-c', values[0]], capture_output=True).returncode == 0


def missing_dependencies(layout, present=dependency_present):
    """(key, required, packages) for each dependency the system lacks."""
    missing = []
    for key, required, probe, packages in DEPENDENCIES:
        if required == 'firewall':
            if layout.no_firewall:
                continue
            required = True
        if not present(probe):
            missing.append((key, required, packages))
    return missing


def install_dependencies(layout, runner, present=dependency_present, which=shutil.which):
    """Install whatever system packages are missing before the real checks run.

    Only for a real install (prefix /) by root. --no-deps keeps the old
    behaviour: report what is missing and let preflight stop.
    """
    print('\n[0/9] 系统依赖')
    missing = missing_dependencies(layout, present)
    if not missing:
        runner.note('依赖齐全')
        return
    names = '、'.join(key for key, _, _ in missing)
    if layout.no_deps or layout.prefix != Path('/'):
        runner.note(f'缺少 {names}，按参数不自动安装')
        return
    manager, install, refresh = package_manager(which)
    if manager is None:
        runner.note(f'缺少 {names}，但没有识别到支持的包管理器（apt/dnf/yum/apk/pacman/zypper），请手动安装')
        return
    if os.geteuid() != 0 and not layout.dry_run:
        runner.note(f'缺少 {names}，需要 root 才能自动安装')
        return
    required = [packages[manager] for _, need, packages in missing if need and packages.get(manager)]
    optional = [packages[manager] for _, need, packages in missing if not need and packages.get(manager)]
    unavailable = [key for key, need, packages in missing if need and not packages.get(manager)]
    if unavailable:
        runner.note('当前发行版没有对应软件包，请手动安装：' + '、'.join(unavailable))
    if manager == 'apt':
        os.environ.setdefault('DEBIAN_FRONTEND', 'noninteractive')

    def attempt(packages):
        if not packages:
            return True
        result = runner.run([*install, *packages], check=False, capture=False)
        if result.returncode == 0:
            return True
        if refresh:
            runner.note('安装失败，刷新软件源后重试')
            runner.run(refresh, check=False, capture=False)
            return runner.run([*install, *packages], check=False, capture=False).returncode == 0
        return False

    if not attempt(required):
        runner.note('必需依赖安装失败，详见上方输出；下面的预检会指出缺少的项目')
    if optional and not attempt(optional):
        runner.note('可选依赖 ' + '、'.join(optional) + ' 安装失败（NAS 的 SMB 不可用），不影响其余功能')


# ---------------------------------------------------------------- preflight

PORT_OWNERS = {
    'dns': 'ps5-manage.service',
    'admin': 'ps5-manage.service',
    'http': 'ps5-manage-host.service',
    'https': 'ps5-manage-host.service',
    'repo': 'ps5-manage-repo.service',
}


def _unit_active(unit):
    if shutil.which('systemctl') is None:
        return False
    return subprocess.run(['systemctl', 'is-active', '--quiet', unit],
                          capture_output=True).returncode == 0


def preflight(layout, runner):
    if os.geteuid() != 0 and not layout.dry_run and layout.prefix == Path('/'):
        raise StepError('请用 root 运行（sudo ./install.sh）')
    if not (REPO / 'server/server.py').exists():
        raise StepError('安装包不完整：缺少 server/server.py')
    install_dependencies(layout, runner)
    if not str(layout.host_ip or ''):
        layout.host_ip = detect_ip()
    layout.subnet = layout.subnet or subnet_of(layout.host_ip)
    layout.upstream_dns = layout.upstream_dns or resolver()
    if layout.ports['admin'] == layout.ports['repo']:
        raise StepError('管理端口与仓库端口不能相同')
    if not layout.dry_run:
        for name in ('python3', 'openssl'):
            if shutil.which(name) is None:
                raise StepError(f'缺少依赖：{name}')
        check_dnspython()
        if not layout.no_firewall:
            if shutil.which('nft') is None:
                raise StepError('缺少 nftables（或用 --no-firewall 跳过网关功能）')
        if not layout.no_services and shutil.which('systemctl') is None:
            raise StepError('缺少 systemd（或用 --no-services 只安装文件）')
    upgrading = layout.upgrade or layout.config.exists()
    busy = []
    for name, port in layout.ports.items():
        if not port_in_use(port):
            continue
        owner = PORT_OWNERS.get(name)
        if upgrading and owner and _unit_active(owner):
            continue
        busy.append(name)
    if busy and not layout.dry_run:
        raise StepError('端口被占用：' + '、'.join(f'{name}:{layout.ports[name]}' for name in busy)
                        + '（可用 --admin-port 等改端口）')
    runner.note(f'主机地址 {layout.host_ip}，网段 {layout.subnet}，上游 DNS {layout.upstream_dns}')


def detect_ip():
    probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        probe.connect(('198.51.100.1', 9))
        return probe.getsockname()[0]
    except OSError:
        return ''
    finally:
        probe.close()


def subnet_of(host_ip):
    parts = host_ip.split('.')
    return '.'.join(parts[:3]) + '.0/24' if len(parts) == 4 else ''


def resolver():
    try:
        for line in Path('/etc/resolv.conf').read_text().splitlines():
            parts = line.split()
            if len(parts) == 2 and parts[0] == 'nameserver':
                return parts[1]
    except OSError:
        pass
    return '1.1.1.1'


def port_in_use(port, host='0.0.0.0'):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind((host, port))
            return False
        except OSError:
            return True


def check_dnspython():
    result = subprocess.run([sys.executable, '-c', 'import dns.message'], capture_output=True)
    if result.returncode != 0:
        raise StepError('缺少 python3-dnspython：apt-get install -y python3-dnspython')
    crypto = subprocess.run([sys.executable, '-c',
                             'from cryptography.hazmat.primitives.ciphers.aead import AESGCM'],
                            capture_output=True)
    if crypto.returncode != 0:
        raise StepError('缺少 python3-cryptography（用于加密保存 NAS 账号）：'
                        'apt-get install -y python3-cryptography')
    smb = subprocess.run([sys.executable, '-c', 'import smbc'], capture_output=True)
    if smb.returncode != 0:
        print('  提示：未安装 python3-smbc，NAS 存储将无法使用 SMB（WebDAV / FTP 不受影响）；'
              '需要时执行 apt-get install -y python3-smbc')
    engines = extract_engines()
    if not engines['libarchive'] and not engines['unrar']:
        print('  提示：未安装解压引擎，NAS 上的 .rar / .partNN.rar 游戏包无法解压安装；'
              '需要时加 --with-extract 重新运行安装')
    elif not engines['unrar']:
        print('  提示：unrar 解压引擎不完整（' + '、'.join(engines['missing']) + '），'
              '固实包和压缩字典超过 64 MB 的游戏包无法解压安装；需要时加 --with-extract 重新运行安装')


EXTRACT_PACKAGES = ('python3-libarchive-c', 'libunrar5', 'rclone', 'fuse3')


def _has_libunrar():
    import ctypes.util
    try:
        return ctypes.util.find_library('unrar') is not None
    except (OSError, subprocess.SubprocessError):
        return False


def memory_total():
    try:
        with open('/proc/meminfo', encoding='ascii') as stream:
            for line in stream:
                if line.startswith('MemTotal:'):
                    return int(line.split()[1]) * 1024
    except (OSError, ValueError):
        pass
    return 0


def extract_engines():
    """What the archive install feature can use on this host."""
    libarchive = subprocess.run([sys.executable, '-c', 'import libarchive'],
                                capture_output=True).returncode == 0
    needs = {'libunrar5': _has_libunrar(), 'rclone': shutil.which('rclone') is not None,
             'fuse3': shutil.which('fusermount3') is not None,
             '/dev/fuse': os.path.exists('/dev/fuse'),
             'systemd-run': shutil.which('systemd-run') is not None}
    missing = [name for name, ok in needs.items() if not ok]
    return {'libarchive': libarchive, 'unrar': not missing, 'missing': missing}


# ---------------------------------------------------------------- steps

def install_files(layout, runner):
    print('\n[1/9] 目录与程序文件')
    for path, mode in ((layout.opt, 0o755), (layout.opt / 'web', 0o755), (layout.opt / 'rulesets', 0o755),
                       (layout.opt / 'titledb', 0o755),
                       (layout.etc, 0o700), (layout.certs, 0o700), (layout.data, 0o700),
                       (layout.repo / 'payloads', 0o755)):
        runner.mkdir(path, mode)
    # Every module ships: a hand-kept list silently missed ftp_files/nas/power once.
    for name in server_modules():
        runner.copy_file(REPO / 'server' / name, layout.opt / name)
    for name in web_files():
        runner.copy_file(REPO / 'web' / name, layout.opt / 'web' / name)
    runner.copy_file(REPO / 'rulesets' / 'compiled.json', layout.opt / 'rulesets' / 'compiled.json')
    for name in ('titles.json', 'UPSTREAM_LICENSE'):
        runner.copy_file(REPO / 'titledb' / name, layout.opt / 'titledb' / name)


def write_config(layout, runner):
    print('\n[2/9] 配置文件')
    if layout.config.exists() and not layout.dry_run:
        runner.note(f'{layout.config} 已存在，保留现有配置（升级模式）')
        return
    runner.write(layout.config, f'''# Generated by install.sh on {time.strftime('%Y-%m-%d %H:%M:%S')}

[network]
host_ip = "{layout.host_ip}"
subnet = "{layout.subnet}"
upstream_dns = "{layout.upstream_dns}"
# Gateway interface; empty = the one holding host_ip, detected at every start.
interface = ""

[ports]
dns = {layout.ports['dns']}
http = {layout.ports['http']}
https = {layout.ports['https']}
admin = {layout.ports['admin']}
repo = {layout.ports['repo']}

[ps5]
pldmgr_port = 8084
elf_port = 9021
file_port = 80
ftp_port = 2120
control = true
file_manager = true

[limits]
max_upload = 67108864

[paths]
data = "{layout.data}"
repo = "{layout.repo}"
static = "{layout.opt / 'web'}"
certs = "{layout.certs}"
credentials = "{layout.data / 'credentials.json'}"
rulesets = "{layout.opt / 'rulesets/compiled.json'}"
titles = "{layout.opt / 'titledb/titles.json'}"
''', 0o644)


def write_update_descriptor(layout, runner):
    """Record real runtime paths; upgrades never rewrite the existing config."""
    sys.path.insert(0, str(REPO / 'scripts'))
    from enable_web_updates import deployment_descriptor
    if layout.config.exists():
        descriptor = deployment_descriptor(layout.opt.resolve(), layout.config.resolve(),
                                           'ps5-manage.service', 'ps5-manage-repo.service', 'ps5-manage-host.service')
    else:
        descriptor = {'schema': 1, 'program_dir': str(layout.opt.resolve()),
                      'static_dir': str((layout.opt / 'web').resolve()),
                      'data_dir': str(layout.data.resolve()), 'config_path': str(layout.config.resolve()),
                      'admin_unit': 'ps5-manage.service', 'repo_unit': 'ps5-manage-repo.service',
                      'host_unit': 'ps5-manage-host.service', 'health_url': f'https://{layout.host_ip}:{layout.ports["admin"]}/api/version'}
    runner.write(layout.opt / 'update-install.json', json.dumps(descriptor, indent=2), 0o644)


def make_certificates(layout, runner):
    print('\n[3/9] 自签证书')
    targets = (('admin', 'ps5-manage',
                f'IP:{layout.host_ip},DNS:localhost'),
               ('manuals', 'manuals.playstation.net',
                f'DNS:manuals.playstation.net,DNS:ena.net.playstation.net,'
                f'DNS:www.msftconnecttest.com,IP:{layout.host_ip}'))
    for prefix, subject, san in targets:
        key = layout.certs / f'{prefix}.key'
        cert = layout.certs / f'{prefix}.crt'
        if key.exists() and cert.exists() and not layout.dry_run:
            runner.note(f'{cert.name} 已存在，跳过')
            continue
        runner.run(['openssl', 'req', '-x509', '-newkey', 'rsa:2048', '-nodes', '-sha256',
                    '-days', '3650', '-subj', f'/CN={subject}', '-addext',
                    f'subjectAltName={san}', '-keyout', str(key), '-out', str(cert)])
        if not layout.dry_run:
            os.chmod(key, 0o600)


def make_credentials(layout, runner):
    print('\n[4/9] 管理密码')
    path = layout.data / 'credentials.json'
    if path.exists() and not layout.dry_run:
        runner.note('管理密码已存在，保留（忘记密码请看 --reset-password）')
        return
    password = secrets.token_urlsafe(12)
    salt = secrets.token_hex(16)
    iterations = 310000
    digest = hashlib.pbkdf2_hmac('sha256', password.encode(), bytes.fromhex(salt), iterations).hex()
    runner.write(path, json.dumps({'salt': salt, 'iterations': iterations,
                                   'password_hash': digest}), 0o600)
    runner.write(layout.access_file,
                 f'PS5 管理页面：https://{layout.host_ip}:{layout.ports["admin"]}\n'
                 f'仅需密码登录，没有用户名。\n初始管理密码：{password}\n'
                 f'（忘记后可用 ./install.sh --reset-password 重设）\n', 0o600)
    runner.note(f'初始密码已写入 {layout.access_file}（0600）')


def make_nas_key(layout, runner):
    """AES-256 key for NAS credentials, kept beside config.toml (not in the data dir)."""
    path = layout.etc / 'nas.key'
    if path.exists() and not layout.dry_run:
        runner.note(f'{path} 已存在，保留（更换会导致已保存的 NAS 账号无法解密）')
        return
    runner.write(path, base64.b64encode(secrets.token_bytes(32)).decode() + '\n', 0o600)
    runner.note(f'已生成 NAS 凭据加密密钥 {path}（0600）')


def fetch_components(layout, runner):
    print('\n[5/9] 第三方组件')
    manifest = json.loads((REPO / 'components.json').read_text())
    if layout.no_manuals_host:
        runner.note('跳过用户手册宿主（--no-manuals-host）')
    else:
        for item in manifest['components']:
            if item.get('optional'):
                continue          # installed by its own step when asked for
            target = layout.opt / item['filename']
            pinned_text = str(item.get('version') or '')
            pinned = (tuple(map(int, pinned_text.split('.')))
                      if re.fullmatch(r'[0-9]+(?:\.[0-9]+)+', pinned_text) else ())
            installed = component_version(read_header(target))
            if installed and pinned and installed > pinned:
                runner.note(f'{item["filename"]} 已是 v{".".join(map(str, installed))}'
                            f'（比安装清单的 v{".".join(map(str, pinned))} 新），保留网页更新的版本')
                continue
            if target.exists() and sha256(target) == item['sha256'] and not layout.dry_run:
                runner.note(f'{item["filename"]} 已是最新')
                continue
            if layout.dry_run:
                print(f'  + download {item["url"]} -> {target}')
                continue
            download(item['url'], target, item['sha256'], runner)

    catalog = layout.repo / 'repo.json'
    if layout.no_payloads:
        runner.note('跳过插件下载（--no-payloads）')
    else:
        base = f'http://{layout.host_ip}:{layout.ports["repo"]}/payloads/'
        # Stream the downloader's output: per-plugin failures are logged there and
        # must reach the install log, but they never abort the install.
        runner.run([sys.executable, str(REPO / 'scripts/fetch_payloads.py'),
                    '--repo-dir', str(layout.repo), '--base-url', base],
                   check=False, capture=False)
    if not catalog.exists() and not layout.dry_run:
        runner.write(catalog, json.dumps({'name': 'ps5-manage', 'payloads': []},
                                         ensure_ascii=False, indent=1) + '\n', 0o644)
    report_payloads(layout, runner)


def report_payloads(layout, runner):
    """Say how many plugins the repository really holds.

    Individual download failures are already logged by fetch_payloads.py and
    never abort the install; this only turns an empty repository into a clear
    warning instead of leaving the user to meet the PS5 error later.
    """
    catalog = layout.repo / 'repo.json'
    try:
        document = json.loads(catalog.read_text(encoding='utf-8'))
        items = [item for item in document.get('payloads', []) if isinstance(item, dict)]
    except (OSError, ValueError):
        if not layout.dry_run:
            runner.note('插件仓库不可读，PS5 接入前请运行 scripts/fetch_payloads.py 补下载')
        return
    if not items:
        print('  ! 插件仓库为空：PS5 接入本服务仓库会报 “No valid payloads found in source JSON”。')
        runner.note(f'稍后补下载：python3 {REPO / "scripts" / "fetch_payloads.py"} '
                    f'--repo-dir {layout.repo} '
                    f'--base-url http://{layout.host_ip}:{layout.ports["repo"]}/payloads/')
        return
    runner.note(f'插件仓库：{len(items)} 个插件')


def remove_power_engine(layout, runner):
    """Idempotent upgrade step: retire a previously installed ps5upload engine.

    Wake-and-sign-in and standby are done by ps5-manage itself now; the engine
    is no longer downloaded. Old installs keep their binaries on disk (they may
    be removed by hand), but the unit and its firewall table go.
    """
    unit = layout.systemd_dir / 'ps5upload-engine.service'
    guard = layout.etc / 'ps5upload-engine-guard.nft'
    if not unit.exists() and not guard.exists():
        return
    print('\n[+] 移除不再需要的 ps5upload 电源引擎')
    runner.run(['systemctl', 'disable', '--now', 'ps5upload-engine.service'], check=False)
    for path in (unit, guard):
        if path.exists() or layout.dry_run:
            runner.run(['rm', '-f', str(path)], check=False)
    runner.run(['nft', 'delete', 'table', 'inet', 'ps5upload_guard'], check=False)
    runner.run(['systemctl', 'daemon-reload'], check=False)
    runner.note('ps5upload 引擎已停用：唤醒、待机由 ps5-manage 自己完成。'
                '/opt/ps5upload-engine 与 /var/lib/ps5upload-engine 可手工删除；主机需要重新配对遥控游玩。')


def install_extract(layout, runner):
    """Optional: archive engines for NAS game packages (libarchive + unrar)."""
    if not layout.extract:
        return
    print('\n[+] 游戏压缩包解压引擎（libarchive、unrar + rclone + FUSE）')
    if shutil.which('apt-get') is None:
        runner.note('不是 Debian/Ubuntu：请自行安装 ' + ' '.join(EXTRACT_PACKAGES))
        return
    policy = subprocess.run(['apt-cache', 'policy', 'libunrar5'], capture_output=True, text=True).stdout
    packages = list(EXTRACT_PACKAGES)
    if 'Candidate:' not in policy or 'Candidate: (none)' in policy:
        packages.remove('libunrar5')
        runner.note('软件源里没有 libunrar5（在 Debian 的 non-free 组件里）：在 /etc/apt/sources.list(.d) 加上 '
                    'non-free 后 apt-get update 再重新运行；暂时只安装其余组件')
    runner.run(['apt-get', 'install', '-y', '--no-install-recommends', *packages],
               check=False, capture=False)
    if layout.dry_run:
        return
    engines = extract_engines()
    if not engines['unrar']:
        runner.note('unrar 引擎仍缺：' + '、'.join(engines['missing']))
    if '/dev/fuse' in engines['missing']:
        runner.note('没有 /dev/fuse：Proxmox LXC 需在「选项 → 功能」勾选 FUSE 后重启容器')
    total = memory_total()
    if total and total < 5 * 1024 ** 3:
        runner.note(f'本机内存 {total / 1024 ** 3:.1f} GB：压缩字典 4 GB 的游戏包需要约 5 GB 内存，'
                    '这类包会在开始前被拒绝')


def sha256(path):
    digest = hashlib.sha256()
    with Path(path).open('rb') as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b''):
            digest.update(chunk)
    return digest.hexdigest()


def read_header(path, size=262144):
    """The start of a downloaded component, or b'' when it is absent/unreadable."""
    try:
        with Path(path).open('rb') as handle:
            return handle.read(size)
    except OSError:
        return b''


def component_version(data):
    """(major, minor, ...) from a component's VERSION constant or manifest version."""
    if isinstance(data, str):
        data = data.encode('ascii', 'replace')
    match = re.search(rb'^VERSION\s*=\s*["\']([0-9]+(?:\.[0-9]+)+)["\']', data or b'', re.MULTILINE)
    return tuple(map(int, match.group(1).decode('ascii').split('.'))) if match else ()


def download(url, target, expected, runner):
    print(f'  downloading {url}')
    request = urllib.request.Request(url, headers={'User-Agent': 'ps5-manage-installer'})
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix('.part')
    try:
        with urllib.request.urlopen(request, timeout=180) as response, tmp.open('wb') as handle:
            for chunk in iter(lambda: response.read(1 << 20), b''):
                handle.write(chunk)
        if expected and sha256(tmp) != expected:
            raise StepError(f'{target.name} 校验失败（SHA-256 不匹配）')
        os.replace(tmp, target)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise


def write_firewall(layout, runner):
    print('\n[6/9] 基线防火墙与内核参数')
    if layout.no_firewall:
        runner.note('已跳过（--no-firewall）：不会有网关策略，仅保留 DNS 与界面')
        return
    sys.path.insert(0, str(layout.opt))
    from policy import Firewall
    interface = interface_name(layout.host_ip, configured_interface(layout))
    baseline = Firewall(host_ip=layout.host_ip, lan=layout.subnet, interface=interface).render(
        {'domains': [], 'networks': [], 'upstream_dns': layout.upstream_dns}, {})
    runner.write(layout.nft, baseline, 0o644)
    text = layout.nftables_conf.read_text() if layout.nftables_conf.exists() else '#!/usr/sbin/nft -f\n'
    include = f'include "{layout.nft}"'.replace(str(layout.prefix), '') if layout.prefix != Path('/') \
        else f'include "{layout.nft}"'
    if include not in text:
        text = text.rstrip('\n') + '\n\n# ps5-manage baseline: default-deny until the manager starts\n' + include + '\n'
        runner.write(layout.nftables_conf, text, 0o644)
    runner.write(layout.sysctl, f'''# ps5-manage: IPv4 gateway stays closed until a valid ruleset is loaded.
net.ipv4.ip_forward=0
net.ipv4.conf.all.send_redirects=0
net.ipv4.conf.default.send_redirects=0
net.ipv4.conf.{interface}.send_redirects=0
net.ipv6.conf.all.forwarding=0
''', 0o644)
    runner.run(['nft', '-c', '-f', str(layout.nftables_conf)], check=False)
    runner.run(['sysctl', '-w', 'net.ipv4.ip_forward=0'], check=False)


def interface_name(host_ip='', configured=''):
    """Same detection the service runs at start, so baseline and live rules agree."""
    sys.path.insert(0, str(REPO / 'server'))
    from settings import detect_interface, valid_interface
    if configured and valid_interface(configured):
        return configured
    return detect_interface(host_ip or detect_ip())


def configured_interface(layout):
    """[network] interface from an existing config.toml (upgrades keep it), else ''."""
    if not layout.config.exists():
        return ''
    try:
        import tomllib
        return str((tomllib.loads(layout.config.read_text()).get('network') or {}).get('interface') or '')
    except (OSError, ValueError):
        return ''


def install_units(layout, runner):
    print('\n[7/9] systemd 服务')
    if layout.no_services:
        runner.note('已跳过（--no-services）')
        return
    render = {
        '@OPT@': str(layout.opt), '@CONFIG@': str(layout.config),
        '@ETC@': str(layout.etc),
        '@DATA@': str(layout.data), '@REPO@': str(layout.repo),
        '@HOST_IP@': layout.host_ip, '@HTTP_PORT@': str(layout.ports['http']),
        '@REPO_PORT@': str(layout.ports['repo']), '@CERTS@': str(layout.certs),
    }
    for unit in UNIT_FILES:
        text = (REPO / 'systemd' / unit).read_text()
        for key, value in render.items():
            text = text.replace(key, value)
        runner.write(layout.systemd_dir / unit, text, 0o644)
    sys.path.insert(0, str(REPO / 'scripts'))
    from enable_web_updates import recovery_units
    descriptor_path = layout.opt / 'update-install.json'
    if descriptor_path.exists():
        descriptor = json.loads(descriptor_path.read_text())
    else:
        descriptor = {'program_dir': str(layout.opt), 'admin_unit': 'ps5-manage.service',
                      'repo_unit': 'ps5-manage-repo.service', 'host_unit': 'ps5-manage-host.service'}
    for name, text in recovery_units(descriptor).items():
        runner.write(layout.systemd_dir / name, text, 0o644)
    if layout.proxy:
        runner.mkdir(layout.proxy_dropin.parent)
        runner.write(layout.proxy_dropin, proxy_dropin_text(layout.proxy), 0o644)
        runner.note(f'代理：{layout.proxy}（服务更新与插件上游经由它；PS5/NAS 直连）')
    runner.run(['systemctl', 'daemon-reload'], check=False)
    for unit in UNIT_FILES:
        if not layout.dry_run and _unit_active(unit):
            runner.run(['systemctl', 'enable', unit], check=False)
            runner.run(['systemctl', 'restart', unit], check=False)
        else:
            runner.run(['systemctl', 'enable', '--now', unit], check=False)


def health(layout, runner):
    print('\n[8/9] 健康检查')
    if layout.dry_run or layout.no_services:
        runner.note('跳过（dry-run 或 --no-services）')
        return True
    checks = [
        ('管理页面', f'https://{layout.host_ip}:{layout.ports["admin"]}/', 401),
        ('插件仓库', f'http://{layout.host_ip}:{layout.ports["repo"]}/repo.json', 200),
        ('用户手册', f'https://{layout.host_ip}:{layout.ports["https"]}/document/ps5/index.html', 200),
    ]
    ok = True
    for name, url, expected in checks:
        code = http_code(url)
        good = code in (expected, 200) if expected != 401 else code in (200, 401)
        print(f'  {"OK " if good else "FAIL"} {name}: HTTP {code}')
        ok = ok and good
    if not ok:
        print('  某些检查未通过，请查看 journalctl -u ps5-manage -n 50')
    return ok


def http_code(url):
    import ssl
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({}),
        urllib.request.HTTPSHandler(context=ctx),
    )
    try:
        with opener.open(url, timeout=6) as response:
            return response.status
    except urllib.error.HTTPError as exc:
        exc.close()
        return exc.code
    except Exception as exc:
        print(f'  (请求失败: {exc})')
        return 0


def summary(layout):
    print(f'''
[9/9] 完成

  管理页面   https://{layout.host_ip}:{layout.ports['admin']}/
  用户手册   PS5 的 DNS 指向 {layout.host_ip} 后打开「用户手册」
  插件仓库   http://{layout.host_ip}:{layout.ports['repo']}/repo.json
  配置文件   {layout.config}
  初始密码   {layout.access_file}
  插件目录   {layout.repo / 'payloads'}

  PS5 设置：默认网关与首选 DNS 都填 {layout.host_ip}，本机 IP 保持自动获取。
  服务状态：systemctl status ps5-manage ps5-manage-host ps5-manage-repo
''')


# ---------------------------------------------------------------- commands

def _rewrite_legacy_config_paths(text):
    for old, new in (('/opt/ps5-jb-server', '/opt/ps5-manage'),
                     ('/etc/ps5-jb-server', '/etc/ps5-manage'),
                     ('/var/lib/ps5-jb-server', '/var/lib/ps5-manage'),
                     ('/srv/ps5-jb-server', '/srv/ps5-manage')):
        text = text.replace(old, new)
    return text


def migrate_legacy_layout(layout, runner):
    """Migrate an existing ps5-jb-server install on upgrade to ps5-manage paths & units."""
    prefix = Path(layout.prefix)
    legacy_etc = prefix / 'etc/ps5-jb-server'
    legacy_data = prefix / 'var/lib/ps5-jb-server'
    legacy_repo = prefix / 'srv/ps5-jb-server'
    legacy_opt = prefix / 'opt/ps5-jb-server'
    legacy_access = prefix / 'root/ps5-jb-server-access.txt'
    if not any(p.exists() for p in (legacy_etc, legacy_data, legacy_repo, legacy_opt)):
        return
    if any(p.exists() for p in (layout.etc, layout.data, layout.repo)):
        return
    print('\n[*] 迁移旧版 ps5-jb-server 部署到 ps5-manage')
    legacy_proxy = layout.systemd_dir / 'ps5-jb-server.service.d/proxy.conf'
    if legacy_proxy.exists() and not layout.proxy and not layout.proxy_dropin.exists():
        runner.move_path(legacy_proxy, layout.proxy_dropin)
    if not layout.no_services:
        for unit in LEGACY_UNIT_FILES:
            runner.run(['systemctl', 'disable', '--now', unit], check=False)
        for name in (*LEGACY_UNIT_FILES,
                     'ps5-jb-server-update-recovery.service',
                     'ps5-jb-server.service.d/update-recovery.conf',
                     'ps5-jb-repo.service.d/update-recovery.conf',
                     'ps5-jb-server.service.d/proxy.conf'):
            path = layout.systemd_dir / name
            if path.exists():
                runner.run(['rm', '-f', str(path)], check=False)
        runner.run(['systemctl', 'daemon-reload'], check=False)
    for src, dst in ((legacy_etc, layout.etc), (legacy_data, layout.data),
                     (legacy_repo, layout.repo), (legacy_access, layout.access_file)):
        if src.exists() and not dst.exists():
            runner.move_path(src, dst)
    if (layout.config).exists() and not layout.dry_run:
        updated = _rewrite_legacy_config_paths(layout.config.read_text())
        runner.write(layout.config, updated, 0o644)
    legacy_nft = prefix / 'etc/nftables.d' / LEGACY_NFT_FILE
    legacy_sysctl = prefix / 'etc/sysctl.d' / LEGACY_SYSCTL_FILE
    if layout.nftables_conf.exists() and not layout.dry_run:
        text = layout.nftables_conf.read_text()
        if LEGACY_NFT_FILE in text:
            runner.write(layout.nftables_conf,
                         '\n'.join(line for line in text.splitlines() if LEGACY_NFT_FILE not in line) + '\n')
    for old_file in (legacy_nft, legacy_sysctl):
        if old_file.exists():
            runner.run(['rm', '-f', str(old_file)], check=False)
    if (legacy_opt / 'host.py').is_file() and not (layout.opt / 'host.py').exists():
        runner.copy_file(legacy_opt / 'host.py', layout.opt / 'host.py')
    if legacy_opt.exists():
        runner.run(['rm', '-rf', str(legacy_opt)], check=False)


def cmd_install(layout):
    runner = Runner(layout)
    if layout.proxy:
        # fetch_payloads.py and the manuals host downloader run as children.
        os.environ['http_proxy'] = layout.proxy
        os.environ['https_proxy'] = layout.proxy
    migrate_legacy_layout(layout, runner)
    preflight(layout, runner)
    steps = [install_files, write_config, write_update_descriptor, make_certificates, make_credentials, make_nas_key,
             fetch_components, write_firewall, install_units, remove_power_engine, install_extract]
    for step in steps:
        step(layout, runner)
    health(layout, runner)
    summary(layout)


def cmd_uninstall(layout, purge=False, runner=None):
    runner = runner or Runner(layout)
    print('停止并禁用服务')
    for unit in (*UNIT_FILES, *LEGACY_UNIT_FILES, 'ps5upload-engine.service'):
        runner.run(['systemctl', 'disable', '--now', unit], check=False)
    for stale in (layout.systemd_dir / 'ps5upload-engine.service', layout.etc / 'ps5upload-engine-guard.nft'):
        if stale.exists() or layout.dry_run:
            runner.run(['rm', '-f', str(stale)], check=False)
    runner.run(['nft', 'delete', 'table', 'inet', 'ps5upload_guard'], check=False)
    extra_names = ('ps5-manage-update-recovery.service',
                   'ps5-manage.service.d/update-recovery.conf',
                   'ps5-manage-repo.service.d/update-recovery.conf',
                   'ps5-manage.service.d/proxy.conf',
                   'ps5-jb-server-update-recovery.service',
                   'ps5-jb-server.service.d/update-recovery.conf',
                   'ps5-jb-repo.service.d/update-recovery.conf',
                   'ps5-jb-server.service.d/proxy.conf')
    for unit in (*UNIT_FILES, *LEGACY_UNIT_FILES):
        path = layout.systemd_dir / unit
        if path.exists():
            runner.run(['rm', '-f', str(path)], check=False)
    for name in extra_names:
        path = layout.systemd_dir / name
        if path.exists():
            runner.run(['rm', '-f', str(path)], check=False)
    runner.run(['systemctl', 'daemon-reload'], check=False)
    if layout.nftables_conf.exists() and not layout.dry_run:
        text = layout.nftables_conf.read_text()
        include = f'include "{layout.nft}"'
        if include in text or LEGACY_NFT_FILE in text:
            runner.write(layout.nftables_conf,
                         '\n'.join(line for line in text.splitlines()
                                   if include not in line and LEGACY_NFT_FILE not in line) + '\n')
    legacy_nft = Path(layout.prefix) / 'etc/nftables.d' / LEGACY_NFT_FILE
    legacy_sysctl = Path(layout.prefix) / 'etc/sysctl.d' / LEGACY_SYSCTL_FILE
    for path in (layout.nft, layout.sysctl, legacy_nft, legacy_sysctl):
        if path.exists():
            runner.run(['rm', '-f', str(path)], check=False)
    runner.run(['sysctl', '-w', 'net.ipv4.ip_forward=0'], check=False)
    if purge:
        for path in (layout.opt, layout.data, layout.repo, layout.etc,
                     layout.access_file):
            if path.exists():
                runner.run(['rm', '-rf', str(path)], check=False)
        # Drop directories we created that are now empty (prefix installs).
        if layout.prefix != Path('/'):
            for parent in ('opt', 'var/lib', 'var', 'srv', 'etc/tls', 'etc', 'root'):
                target = layout.prefix / parent
                if target.is_dir() and not any(target.iterdir()):
                    runner.run(['rmdir', str(target)], check=False)
        print('数据目录已删除（--purge）')
    else:
        print(f'保留数据：{layout.data}、{layout.repo}、{layout.etc}（--purge 可一并删除）')


CHECK_LABEL = {'ok': '正常', 'warn': '注意', 'fail': '异常', 'skip': '跳过'}


def offline_checks(layout, probes=None):
    """The self-check items that work without the running service (same code as the admin page)."""
    sys.path.insert(0, str(REPO / 'server'))
    import selfcheck
    from types import SimpleNamespace
    settings = SimpleNamespace(data_dir=layout.data)
    if layout.config.exists():
        from settings import Settings
        settings = Settings.load(layout.config)
    context = selfcheck.Context(settings, probes=probes or selfcheck.Probes())
    try:
        return selfcheck.run(context, [check for check in selfcheck.CHECKS if check.offline])
    except Exception as exc:          # doctor must still print the rest
        return [{'id': 'selfcheck', 'title': '自检', 'status': 'fail', 'detail': str(exc), 'fix': ''}]


def cmd_doctor(layout):
    print('ps5-manage doctor\n')
    print(f'  仓库副本     {REPO}')
    print(f'  安装目录     {layout.opt} {"存在" if layout.opt.exists() else "缺失"}')
    print(f'  配置文件     {layout.config} {"存在" if layout.config.exists() else "缺失"}')
    if layout.config.exists():
        sys.path.insert(0, str(REPO / 'server'))
        from settings import Settings
        settings = Settings.load(layout.config)
        print(f'  主机/网段    {settings.host_ip} / {settings.subnet}')
        source = '配置' if settings.interface else '自动探测'
        print(f'  网关网卡     {interface_name(settings.host_ip, settings.interface)}（{source}）')
        print(f'  端口         dns={settings.dns_port} http={settings.http_port} '
              f'https={settings.https_port} admin={settings.admin_port} repo={settings.repo_port}')
        layout.ports = {'dns': settings.dns_port, 'http': settings.http_port,
                        'https': settings.https_port, 'admin': settings.admin_port,
                        'repo': settings.repo_port}
        print(f'  数据目录     {settings.data_dir} {"存在" if settings.data_dir.exists() else "缺失"}')
        print(f'  插件仓库     {settings.repo_dir} / repo.json '
              f'{"存在" if (settings.repo_dir / "repo.json").exists() else "缺失"}')
    for name in PORT_NAMES:
        port = layout.ports[name]
        print(f'  端口 {name:<6} {port:<6} {"占用" if port_in_use(port) else "空闲"}')
    engines = extract_engines()
    print(f'  解压引擎     libarchive {"可用" if engines["libarchive"] else "未安装"}，unrar '
          + ('可用' if engines['unrar'] else '缺 ' + '、'.join(engines['missing']))
          + f'，内存 {memory_total() / 1024 ** 3:.1f} GB')
    for item in offline_checks(layout):
        print(f'  {item["title"]:<12} {CHECK_LABEL.get(item["status"], item["status"])}  {item["detail"]}')
        if item['status'] in ('warn', 'fail') and item.get('fix'):
            print(f'  {"":<12} 建议：{item["fix"]}')
    if shutil.which('systemctl'):
        for unit in UNIT_FILES:
            state = subprocess.run(['systemctl', 'is-active', unit], capture_output=True, text=True)
            enabled = subprocess.run(['systemctl', 'is-enabled', unit], capture_output=True, text=True)
            print(f'  {unit:<26} {enabled.stdout.strip() or "未安装":<10} {state.stdout.strip() or "-"}')


def cmd_reset_password(layout):
    runner = Runner(layout)
    password = secrets.token_urlsafe(12)
    salt = secrets.token_hex(16)
    iterations = 310000
    digest = hashlib.pbkdf2_hmac('sha256', password.encode(), bytes.fromhex(salt), iterations).hex()
    runner.write(layout.data / 'credentials.json',
                 json.dumps({'salt': salt, 'iterations': iterations, 'password_hash': digest}), 0o600)
    runner.write(layout.access_file,
                 f'PS5 管理页面：https://{layout.host_ip}:{layout.ports["admin"]}\n'
                 f'仅需密码登录，没有用户名。\n管理密码：{password}\n', 0o600)
    print(f'新密码已写入 {layout.access_file}')
    if not layout.no_services:
        Runner(layout).run(['systemctl', 'restart', 'ps5-manage.service'], check=False)


def build_layout(args):
    layout = Layout(
        prefix=Path(args.prefix), host_ip=args.host_ip or '', subnet=args.subnet or '',
        upstream_dns=args.upstream_dns or '',
        ports={'dns': args.dns_port, 'http': args.http_port, 'https': args.https_port,
               'admin': args.admin_port, 'repo': args.repo_port},
        dry_run=args.dry_run, no_firewall=args.no_firewall, no_services=args.no_services,
        no_payloads=args.no_payloads, no_manuals_host=args.no_manuals_host,
        extract=getattr(args, 'with_extract', False),
        no_deps=getattr(args, 'no_deps', False),
        proxy=getattr(args, 'proxy', '') or '',
        upgrade=getattr(args, 'command', '') == 'upgrade',
    )
    return layout


def main(argv=None):
    parser = argparse.ArgumentParser(prog='install.sh', description='ps5-manage installer')
    parser.add_argument('command', nargs='?', default='install',
                        choices=['install', 'upgrade', 'uninstall', 'doctor', 'reset-password'])
    parser.add_argument('--prefix', default='/', help='install everything under this directory (testing)')
    parser.add_argument('--host-ip', default='')
    parser.add_argument('--subnet', default='')
    parser.add_argument('--upstream-dns', default='')
    parser.add_argument('--dns-port', type=int, default=PORT_NAMES['dns'])
    parser.add_argument('--http-port', type=int, default=PORT_NAMES['http'])
    parser.add_argument('--https-port', type=int, default=PORT_NAMES['https'])
    parser.add_argument('--admin-port', type=int, default=PORT_NAMES['admin'])
    parser.add_argument('--repo-port', type=int, default=PORT_NAMES['repo'])
    parser.add_argument('--dry-run', action='store_true')
    parser.add_argument('--no-firewall', action='store_true')
    parser.add_argument('--no-services', action='store_true')
    parser.add_argument('--no-payloads', action='store_true')
    parser.add_argument('--no-manuals-host', action='store_true')
    parser.add_argument('--no-deps', action='store_true',
                        help='不自动安装缺少的系统依赖（openssl、python3-dnspython、nftables 等），只报告')
    parser.add_argument('--with-power-engine', action='store_true',
                        help='已不需要：唤醒、待机由 ps5-manage 自己完成（此选项仅兼容旧脚本，无效果）')
    parser.add_argument('--with-extract', action='store_true',
                        help='同时安装游戏压缩包解压引擎（apt：python3-libarchive-c libunrar5 rclone fuse3）')
    parser.add_argument('--purge', action='store_true')
    parser.add_argument('--proxy', default='',
                        help='访问 GitHub 用的 HTTP 代理，例如 http://192.168.1.2:6152；不填则直连')
    args = parser.parse_args(argv)

    if args.proxy:
        if not args.proxy.startswith(('http://', 'https://')):
            print('--proxy 只接受 http:// 或 https:// 的 HTTP 代理（urllib 不支持 SOCKS）', file=sys.stderr)
            return 2
        if not valid_proxy(args.proxy):
            print('--proxy 地址包含非法字符或缺少主机名', file=sys.stderr)
            return 2
    if getattr(args, 'with_power_engine', False):
        print('已不需要：唤醒、待机由 ps5-manage 自己完成（--with-power-engine 无效果）')
    layout = build_layout(args)
    try:
        if args.command in ('install', 'upgrade'):
            cmd_install(layout)
        elif args.command == 'uninstall':
            cmd_uninstall(layout, purge=args.purge)
        elif args.command == 'doctor':
            cmd_doctor(layout)
        elif args.command == 'reset-password':
            cmd_reset_password(layout)
    except StepError as exc:
        print(f'\n错误：{exc}', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
