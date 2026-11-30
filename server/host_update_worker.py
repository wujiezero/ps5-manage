#!/usr/bin/env python3
"""Privileged half of the manuals-host updater.

The admin service runs with ``ProtectSystem=strict`` and cannot replace the
third-party ``host.py`` under /opt.  ``host_updates.HostUpdates`` therefore
stages a verified file and starts this script through ``systemd-run``; the
transient unit runs outside that sandbox and can:

1. re-check the staged SHA-256 and the release version,
2. smoke-test the new script's argument parser,
3. back up the installed host.py,
4. replace it atomically,
5. restart the manuals host unit and require it to stay active,
6. restore the backup and restart again if any of that fails.

CLI: python3 host_update_worker.py <absolute spec.json>
"""
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import time
from pathlib import Path

ACTIVE_FLAGS = ('--ip', '--no-dns', '--http-port', '--cert', '--key')
STABLE_SECONDS = 8
_LOCAL_VERSION = re.compile(rb'^VERSION\s*=\s*["\']([^"\']+)["\']', re.MULTILINE)
_VERSION = re.compile(r'^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)\Z')
_IDENT = re.compile(r'[0-9a-f]{32}\Z')
_UNIT = re.compile(r'[A-Za-z0-9_.@:-]+\.service\Z')
_DIGEST = re.compile(r'[0-9a-f]{64}\Z')


class UpdateError(RuntimeError):
    pass


def _absolute(value, field):
    if not isinstance(value, str) or not value:
        raise UpdateError(f'{field} 必须是绝对路径')
    path = Path(value)
    if not path.is_absolute() or '..' in path.parts or '\x00' in value:
        raise UpdateError(f'{field} 必须是绝对路径')
    return path


def _version_of(path):
    try:
        with open(path, 'rb') as stream:
            head = stream.read(262144)
    except OSError:
        return ''
    match = _LOCAL_VERSION.search(head)
    return match.group(1).decode('ascii', 'replace')[:64] if match else ''


def _sha256(path):
    digest = hashlib.sha256()
    with open(path, 'rb') as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b''):
            digest.update(chunk)
    return digest.hexdigest()


def _write_status(path, **values):
    path = Path(path)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = path.with_name(f'.{path.name}.{os.getpid()}.tmp')
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, 'w') as stream:
        json.dump(values, stream, ensure_ascii=False)
    os.replace(temporary, path)


def _systemctl(*args, timeout=30):
    return subprocess.run(['systemctl', *args], capture_output=True, text=True, timeout=timeout)


def _wait_active(unit, seconds=STABLE_SECONDS):
    """Require the unit to stay active for a while: Type=exec turns active at once."""
    deadline = time.monotonic() + seconds
    checks = 0
    while time.monotonic() < deadline:
        result = _systemctl('is-active', '--quiet', unit, timeout=3)
        if result.returncode != 0:
            raise UpdateError('用户手册服务启动后没有保持运行，请检查 journalctl -u ' + unit)
        checks += 1
        time.sleep(0.5)
    if checks < 2:
        raise UpdateError('用户手册服务启动状态无法确认')


def _smoke_test(source):
    """The unit passes these flags; refuse a build whose parser no longer knows them."""
    try:
        result = subprocess.run([sys.executable, str(source), '--help'], capture_output=True,
                                text=True, timeout=20)
    except (OSError, subprocess.SubprocessError) as exc:
        raise UpdateError(f'新版宿主无法运行 --help：{exc}') from exc
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or '').strip().splitlines()[-1:] or ['无输出']
        raise UpdateError(f'新版宿主 --help 退出码 {result.returncode}：{detail[0][:200]}')
    help_text = (result.stdout or '') + (result.stderr or '')
    missing = [flag for flag in ACTIVE_FLAGS if flag not in help_text]
    if missing:
        raise UpdateError('新版宿主的命令行参数不兼容（缺少 ' + '、'.join(missing) +
                          '），没有替换现有版本')


def _validate(spec_path):
    spec = json.loads(Path(spec_path).read_text(encoding='utf-8'))
    if not isinstance(spec, dict) or spec.get('schema') != 1:
        raise UpdateError('更新描述格式不正确')
    ident = spec.get('id')
    if not isinstance(ident, str) or not _IDENT.fullmatch(ident):
        raise UpdateError('更新任务编号无效')
    version = spec.get('version')
    if not isinstance(version, str) or not _VERSION.fullmatch(version):
        raise UpdateError('目标版本号无效')
    unit = spec.get('unit')
    if not isinstance(unit, str) or not _UNIT.fullmatch(unit):
        raise UpdateError('用户手册服务单元名称无效')
    digest = spec.get('sha256')
    if not isinstance(digest, str) or not _DIGEST.fullmatch(digest):
        raise UpdateError('更新文件校验值无效')
    source = _absolute(spec.get('source'), 'source')
    target = _absolute(spec.get('target'), 'target')
    status_path = _absolute(spec.get('status_path'), 'status_path')
    data_dir = _absolute(spec.get('data_dir'), 'data_dir')
    if target.name != 'host.py':
        raise UpdateError('更新目标必须是 host.py')
    if not target.is_file():
        raise UpdateError('目标 host.py 不存在，不能更新')
    if not source.is_file():
        raise UpdateError('暂存的新版 host.py 不存在')
    if not source.resolve().is_relative_to(data_dir.resolve()):
        raise UpdateError('暂存文件不在数据目录内')
    if spec.get('size') != source.stat().st_size:
        raise UpdateError('暂存文件大小与更新描述不一致')
    if _sha256(source) != digest:
        raise UpdateError('暂存文件 SHA-256 与更新描述不一致')
    if _version_of(source) != version:
        raise UpdateError('暂存文件里的版本号与目标版本不一致')
    if not spec.get('previous', '') or not isinstance(spec.get('previous'), str):
        previous = _version_of(target)
    else:
        previous = spec['previous']
    return {'id': ident, 'version': version, 'unit': unit, 'source': source, 'target': target,
            'status_path': status_path, 'data_dir': data_dir, 'previous': previous}


def _state(path, job, state, error='', **extra):
    _write_status(path, id=job['id'], version=job['version'], state=state,
                  previous=job['previous'], error=error, updated_at=time.time(), **extra)


def _replace(source, target, ident):
    mode = stat.S_IMODE(target.stat().st_mode)
    temporary = target.with_name(f'.{target.name}.{ident}.tmp')
    try:
        shutil.copyfile(source, temporary)
        os.chmod(temporary, mode)
        os.replace(temporary, target)
    finally:
        try:
            temporary.unlink()
        except OSError:
            pass


def run(spec_path):
    """Do one update; returns a process exit code.  Status is in the spec's status file."""
    job = _validate(spec_path)
    status, target, unit = job['status_path'], job['target'], job['unit']
    backup = None
    replaced = False
    try:
        _smoke_test(job['source'])
        _state(status, job, 'backing_up')
        backup = job['data_dir'] / 'host-updates' / 'backup' / (
            f'host.py.{job["previous"] or "unknown"}.{job["id"][:8]}')
        backup.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        shutil.copy2(target, backup)
        _state(status, job, 'installing')
        _replace(job['source'], target, job['id'])
        replaced = True
        _state(status, job, 'restarting')
        result = _systemctl('restart', unit)
        if result.returncode != 0:
            detail = (result.stderr or result.stdout or '').strip().splitlines()[-1:] or ['无输出']
            raise UpdateError(f'systemctl restart {unit} 失败：{detail[0][:200]}')
        _wait_active(unit)
        _state(status, job, 'verifying')
        installed = _version_of(target)
        if installed != job['version']:
            raise UpdateError(f'替换后读到的版本是 {installed or "未知"}，不是 {job["version"]}')
        _state(status, job, 'done')
        return 0
    except Exception as exc:
        error = str(exc)[:500]
        if replaced and backup is not None and backup.is_file():
            try:
                _replace(backup, target, job['id'] + 'r')
                _systemctl('restart', unit)
                _wait_active(unit)
                if job['previous'] and _version_of(target) != job['previous']:
                    raise UpdateError('恢复后的版本号与旧版本不一致')
                _state(status, job, 'rolled_back', error)
                return 1
            except Exception as exc2:
                _state(status, job, 'failed', f'{error}；回滚失败：{str(exc2)[:300]}')
                return 1
        _state(status, job, 'failed', error)
        return 1
    finally:
        try:
            job['source'].unlink()
        except OSError:
            pass


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) != 1:
        print('usage: host_update_worker.py <absolute spec.json>', file=sys.stderr)
        return 2
    try:
        return run(argv[0])
    except Exception as exc:      # spec unreadable/invalid: no trustworthy status file yet
        print(f'host update failed: {exc}', file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())
