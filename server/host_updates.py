"""Keep the local manuals host (the WebKit autoloader page) on the upstream release.

The user-manual host is the third-party GPL-3.0 ``host.py`` that impersonates
``manuals.playstation.net`` for the PS5.  The installer fetches one pinned
build from ``itsPLK/ps5-webkit-autoloader``; this module lets the admin page
ask that project for a newer build and put it into the already-installed fake
service:

* only an explicit check touches the network; no timers, no startup fetch;
* the release asset must be the Linux/macOS ``.py`` host and must carry the
  SHA-256 digest GitHub publishes for it;
* the verified file is staged in the data directory, then a transient
  ``systemd-run`` unit (``host_update_worker.py``) backs up, replaces, restarts
  and, if the host does not stay up, rolls the old file back.

The admin service itself runs with ``ProtectSystem=strict`` and cannot write
the program directory, so the actual replacement always happens in that
privileged worker.
"""
import hashlib
import json
import logging
import os
import re
import shlex
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

import netproxy
from version import VERSION

REPOSITORY = 'itsPLK/ps5-webkit-autoloader'
RELEASES = f'https://github.com/{REPOSITORY}/releases'
LATEST = f'https://api.github.com/repos/{REPOSITORY}/releases/latest'
MAX_RELEASE = 2 << 20
MAX_DOWNLOAD = 32 << 20
ACTIVE = frozenset(('queued', 'downloading', 'backing_up', 'installing', 'restarting', 'verifying'))
STALE_JOB = 180
_LOCAL_VERSION = re.compile(r'^VERSION\s*=\s*["\']([^"\']+)["\']', re.MULTILINE)
_VERSION = re.compile(r'^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)\Z')
_IDENT = re.compile(r'[0-9a-f]{32}\Z')
_UNIT = re.compile(r'[A-Za-z0-9_.@:-]+\.service\Z')
_DIGEST = re.compile(r'sha256:([0-9a-f]{64})\Z')
_ASSET = 'webkit-autoloader-host_v{}.py'


class HostUpdateError(ValueError):
    """A request the admin page can show word for word."""


def version_numbers(value):
    """(major, minor, patch) from ``0.8.4``/``v0.8.4``; () when not a release version."""
    match = _VERSION.fullmatch(str(value or '').strip().removeprefix('v'))
    return tuple(map(int, match.groups())) if match else ()


def newer(candidate, current):
    mine, theirs = version_numbers(candidate), version_numbers(current)
    return bool(mine and theirs) and mine > theirs


def read_version(path):
    """VERSION constant of an installed host.py, without reading the whole 3 MB file."""
    try:
        with open(path, 'rb') as stream:
            head = stream.read(262144)
    except OSError:
        return ''
    match = _LOCAL_VERSION.search(head.decode('utf-8', 'replace'))
    return match.group(1)[:64] if match else ''


class GithubRedirect(urllib.request.HTTPRedirectHandler):
    """Follow GitHub's asset redirects, but never to another host."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        parsed = urllib.parse.urlsplit(newurl)
        if parsed.scheme != 'https' or parsed.hostname not in (
                'github.com', 'api.github.com', 'release-assets.githubusercontent.com',
                'objects.githubusercontent.com'):
            raise HostUpdateError('拒绝非 GitHub 的更新下载跳转')
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def fetch_bytes(url, limit):
    request = urllib.request.Request(url, headers={
        'User-Agent': f'ps5-manage/{VERSION} (+manuals host update)',
        'Accept': 'application/vnd.github+json' if url == LATEST else 'application/octet-stream',
        'X-GitHub-Api-Version': '2022-11-28',
    })
    with netproxy.opener(redirect=GithubRedirect).open(request, timeout=30) as response:
        data = response.read(limit + 1)
    if len(data) > limit:
        raise HostUpdateError('上游响应超过大小限制')
    return data


def release_from_document(document):
    """Validated description of one official host release."""
    if not isinstance(document, dict):
        raise HostUpdateError('上游发布内容不是 JSON 对象')
    if document.get('draft') or document.get('prerelease'):
        raise HostUpdateError('上游最新发布不是正式版本')
    tag = document.get('tag_name')
    if not isinstance(tag, str) or not tag.startswith('v'):
        raise HostUpdateError('上游发布标签必须是 vX.Y.Z')
    version = tag[1:]
    if not _VERSION.fullmatch(version):
        raise HostUpdateError('上游发布标签必须是 vX.Y.Z')
    filename = _ASSET.format(version)
    assets = document.get('assets')
    if not isinstance(assets, list):
        raise HostUpdateError('上游发布缺少附件列表')
    matches = [item for item in assets
               if isinstance(item, dict) and item.get('name') == filename]
    if len(matches) != 1:
        raise HostUpdateError(f'上游发布缺少 {filename}，或同名附件不止一个')
    asset = matches[0]
    expected = f'{RELEASES}/download/{tag}/{filename}'
    if asset.get('browser_download_url') != expected:
        raise HostUpdateError('上游发布附件的下载地址不正确')
    digest = _DIGEST.fullmatch(str(asset.get('digest') or ''))
    if digest is None:
        raise HostUpdateError('上游发布附件没有可用的 SHA-256 摘要，无法校验')
    size = asset.get('size')
    if not isinstance(size, int) or not 0 < size <= MAX_DOWNLOAD:
        raise HostUpdateError('上游发布附件的大小不正确或超过限制')
    return {'latest': version, 'asset': expected, 'checksum': digest.group(1), 'size': size,
            'release_url': f'{RELEASES}/tag/{tag}',
            'published_at': str(document.get('published_at') or '')[:64],
            'notes': str(document.get('body') or '')[:16000]}


def _systemctl(*args, timeout=4):
    return subprocess.run(['systemctl', *args], capture_output=True, text=True, timeout=timeout)


def _exec_start_program(unit):
    """First existing Python script in the unit's ExecStart, or ''.

    ``systemctl show -p ExecStart --value`` prints one or more
    ``{ path=... ; argv[]=... }`` records; the interpreter is argv[0] and the
    host script is the argument we need.
    """
    try:
        result = _systemctl('show', '-p', 'ExecStart', '--value', unit)
    except (OSError, subprocess.SubprocessError):
        return ''
    for match in re.finditer(r'argv\[\]=([^;\n]*)', result.stdout or ''):
        try:
            parts = shlex.split(match.group(1).strip())
        except ValueError:
            continue
        for part in parts[1:]:
            if part.endswith('.py') and Path(part).is_file():
                return part
    return ''


def discover_host_path(unit, program_dir, candidates=None):
    """Where this deployment keeps the downloaded manuals host.py.

    Standard installs put it beside server.py; the original deployment keeps it
    in /opt/ps5-host and older renames in their own directories.  The systemd
    unit is authoritative because it is what actually runs.
    """
    found = _exec_start_program(unit)
    if found:
        return Path(found)
    program_dir = Path(program_dir)
    if candidates is None:
        candidates = (program_dir / 'host.py', Path('/opt/ps5-manage/host.py'),
                      Path('/opt/ps5-jb-server/host.py'), Path('/opt/ps5-manager/host.py'),
                      Path('/opt/ps5-host/host.py'))
    candidates = tuple(Path(candidate) for candidate in candidates)
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return candidates[0]


def _atomic_json(path, value):
    path = Path(path)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = path.with_name(f'.{path.name}.{os.getpid()}.tmp')
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, 'w') as stream:
        json.dump(value, stream, ensure_ascii=False)
    os.replace(temporary, path)


class HostUpdates:
    def __init__(self, data_dir, host_path=None, unit='ps5-manage-host.service',
                 program_dir=None, fetch=None, launcher=None, clock=time.time):
        self.data_dir = Path(data_dir).resolve()
        self.directory = self.data_dir / 'host-updates'
        self.release_path = self.directory / 'release.json'
        self.status_path = self.directory / 'status.json'
        self.program_dir = Path(program_dir or Path(__file__).resolve().parent).resolve()
        self.host_path = Path(host_path).resolve() if host_path else None
        self.unit = str(unit or 'ps5-manage-host.service')
        self.fetch = fetch or fetch_bytes
        self.launcher = launcher or self._launch
        self.clock = clock
        self.lock = threading.RLock()
        self._target = (0.0, None)

    # ------------------------------------------------------------ layout

    def target(self):
        """(host.py path, unit) of the installed fake service; cached for 30 s."""
        if self.host_path is not None:
            return self.host_path, self.unit
        now = time.monotonic()
        when, cached = self._target
        if cached is not None and now - when < 30:
            return cached
        found = (discover_host_path(self.unit, self.program_dir), self.unit)
        self._target = (now, found)
        return found

    @property
    def worker_path(self):
        return self.program_dir / 'host_update_worker.py'

    @staticmethod
    def _read(path):
        try:
            data = json.loads(Path(path).read_text(encoding='utf-8'))
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def _write(self, path, value):
        _atomic_json(path, value)

    # ------------------------------------------------------------ status

    def status(self):
        with self.lock:
            release = self._read(self.release_path)
            path, unit = self.target()
            current = read_version(path)
            latest = release.get('latest') if isinstance(release.get('latest'), str) else None
            error = str(release.get('check_error') or '')
            job = self._recover_job(self._read(self.status_path) or None)
            supported = path.is_file() and self.worker_path.is_file() and bool(_UNIT.fullmatch(unit))
            if not path.is_file():
                reason = '没有找到已安装的用户手册宿主 host.py，请先用安装器完成安装'
            elif not self.worker_path.is_file():
                reason = '当前安装缺少 host_update_worker.py，请先升级管理服务'
            elif not _UNIT.fullmatch(unit):
                reason = '用户手册服务的系统单元名称无效'
            else:
                reason = ''
            return {'supported': supported, 'unsupported_reason': reason,
                    'current': current, 'latest': latest, 'available': bool(
                        supported and current and latest and not error and newer(latest, current)),
                    'checked_at': release.get('checked_at'), 'check_error': error,
                    'release_url': release.get('release_url') or RELEASES,
                    'published_at': release.get('published_at') or '',
                    'notes': release.get('notes') or '', 'unit': unit,
                    'host_path': str(path), 'job': job, 'proxy': netproxy.status()}

    def _recover_job(self, job):
        """Unstick a job whose transient worker died before writing its result."""
        if not job or job.get('state') not in ACTIVE:
            return job
        ident = job.get('id', '')
        if not _IDENT.fullmatch(ident):
            return job
        if self.clock() - float(job.get('updated_at') or 0) < STALE_JOB:
            return job
        try:
            transient = _systemctl('is-active', '--quiet', 'ps5-host-update-' + ident, timeout=3)
            if transient.returncode == 0:
                return job
            installed = read_version(self.target()[0])
            if installed and installed == job.get('version'):
                state, error = 'done', ''
            elif installed and installed == job.get('previous'):
                state, error = 'rolled_back', '更新进程已退出，旧版本已恢复'
            else:
                state, error = 'failed', ('更新进程已退出；请查看 journalctl -u ps5-host-update-' + ident)
            job = dict(job, state=state, error=error or job.get('error') or '',
                       updated_at=self.clock())
            self._write(self.status_path, job)
        except (OSError, subprocess.SubprocessError):
            pass
        return job

    # ------------------------------------------------------------- check

    def check(self):
        with self.lock:
            now = self.clock()
            previous = self._read(self.release_path)
            try:
                document = json.loads(self.fetch(LATEST, MAX_RELEASE))
                release = release_from_document(document)
            except urllib.error.HTTPError as exc:
                message = f'GitHub 检查失败（HTTP {exc.code}），请稍后重试'
                try:
                    exc.close()
                except OSError:
                    pass
                previous.update({'check_error': message, 'checked_at': now})
                logging.warning('manuals host upstream check failed: %s', message)
                self._write(self.release_path, previous)
                return self.status()
            except HostUpdateError as exc:
                previous.update({'check_error': str(exc), 'checked_at': now})
                logging.warning('manuals host upstream check failed: %s', exc)
                self._write(self.release_path, previous)
                return self.status()
            except OSError as exc:
                reason = getattr(exc, 'reason', None) or exc
                previous.update({'check_error': f'检查上游更新失败：{reason}{netproxy.hint()}',
                                 'checked_at': now})
                logging.warning('manuals host upstream check failed: %s', reason)
                self._write(self.release_path, previous)
                return self.status()
            except ValueError:
                previous.update({'check_error': '上游发布不是有效的 JSON', 'checked_at': now})
                self._write(self.release_path, previous)
                return self.status()
            release.update({'check_error': '', 'checked_at': now})
            self._write(self.release_path, release)
            return self.status()

    # ------------------------------------------------------------- apply

    def apply(self, version):
        with self.lock:
            status = self.status()
            if not status['supported']:
                raise HostUpdateError(status['unsupported_reason'])
            if (status.get('job') or {}).get('state') in ACTIVE:
                raise HostUpdateError('已有新版用户手册宿主正在更新，请完成后再试')
            release = self._read(self.release_path)
            if (not status['available'] or release.get('latest') != version
                    or release.get('check_error') or not newer(version, status['current'])):
                raise HostUpdateError('请先检查上游更新，并选择页面显示的最新版本')
            if self.clock() - float(release.get('checked_at') or 0) > 3600:
                raise HostUpdateError('上游检查已过期，请重新检查')
            path, unit = self.target()
            previous = read_version(path)
            ident = uuid.uuid4().hex
            self._state(ident, version, 'downloading', previous=previous)
            try:
                data = self.fetch(release['asset'], MAX_DOWNLOAD)
                if len(data) != release['size']:
                    raise HostUpdateError('下载的文件大小与上游发布不一致，未修改用户手册宿主')
                if hashlib.sha256(data).hexdigest() != release['checksum']:
                    raise HostUpdateError('下载的文件 SHA-256 与上游发布不一致，未修改用户手册宿主')
                directory = self.directory / ident
                directory.mkdir(mode=0o700, parents=True)
                staged = directory / 'host.py'
                staged.write_bytes(data)
                os.chmod(staged, 0o600)
                spec = {'schema': 1, 'id': ident, 'version': version, 'previous': previous,
                        'source': str(staged), 'sha256': release['checksum'], 'size': len(data),
                        'target': str(path), 'unit': unit, 'status_path': str(self.status_path),
                        'data_dir': str(self.data_dir)}
                spec_path = directory / 'spec.json'
                _atomic_json(spec_path, spec)
                self._state(ident, version, 'installing', previous=previous)
                self.launcher(spec_path)
            except subprocess.TimeoutExpired:
                self._state(ident, version, 'installing', previous=previous,
                            error='更新任务已提交，正在等待系统确认；请稍后刷新状态')
            except Exception as exc:      # download, checksum, launcher: all stay in the job
                hint = netproxy.hint() if isinstance(exc, OSError) else ''
                self._state(ident, version, 'failed', str(exc)[:500] + hint, previous=previous)
                logging.warning('manuals host update failed: %s', exc)
            return self.status()

    def _state(self, ident, version, state, error='', **extra):
        self._write(self.status_path, {'id': ident, 'version': version, 'state': state,
                                       'error': error, 'updated_at': self.clock(), **extra})

    def _launch(self, spec_path):
        spec_path = Path(spec_path)
        ident = spec_path.parent.name
        if not _IDENT.fullmatch(ident):
            raise HostUpdateError('更新任务编号无效')
        if not self.worker_path.is_file():
            raise HostUpdateError('当前安装缺少 host_update_worker.py，请先升级管理服务')
        subprocess.run(['systemd-run', '--quiet', '--collect',
                        '--unit=ps5-host-update-' + ident,
                        '--property=Type=exec', '--property=TimeoutStartSec=300',
                        '--property=RuntimeMaxSec=300',
                        '/usr/bin/python3', str(self.worker_path), str(spec_path)],
                       check=True, capture_output=True, text=True, timeout=15)
