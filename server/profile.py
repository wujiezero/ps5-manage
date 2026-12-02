"""PS5 offline PSN account activation & fake PSN sign-in manager.

Replicates phantomptr/ps5upload's Accounts + NpSignIn workflow on top of
tom-ps5-usbnet (>= 0.4.3) and earthonion/np-fake-signin:
1. Reads local users and the 16 PS5 registry account slots via tom-ps5-usbnet
   /mgmt/profile/info.
2. Performs offline activation (offact: Account ID + type="np" + flags=0x1002)
   and clearing via /mgmt/profile/activate and /mgmt/profile/clear.
3. Snapshots all 22 NP registry keys + auth.dat + config.dat before running
   earthonion's np-fake-signin-ps5.elf through elfldr (:9021), reads back
   /mgmt/profile/np/state to verify sign-in data landed, and supports full
   Undo via /mgmt/profile/np/restore.
"""
import base64
import hashlib
import json
import logging
import os
import re
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import netproxy
from nas import atomic_json
from ps5 import ConsoleError, ELF_PORT, ElfldrClient
from usbnet import UsbnetError

NP_TEMPLATE_DOB = '1983-04-12'
NP_AUTH_DAT_LEN = 1200
NP_AUTH_DAT_MARKER = b'MzIuAdd4ripf4XuZ'
NP_PAYLOAD_MAX = 4 << 20        # 4 MiB cap for np-fake-signin-ps5.elf
NP_PAYLOAD_MIN = 4096
NP_READBACK_TRIES = 6
NP_READBACK_SLEEP = 1.5

NP_SIGNIN_GITHUB_URL = 'https://github.com/earthonion/np-fake-signin/releases/download/1.1/np-fake-signin-ps5.elf'
NP_SIGNIN_PROJECT_URL = 'https://git.etawen.dev/earthonion/np-fake-signin'

_HEX_ID_RE = re.compile(r'^(?:0x)?([0-9a-f]{1,16})\Z', re.I)


class ProfileError(ValueError):
    """User-fixable profile / offline activation / fake sign-in error."""


def parse_account_id(raw):
    """Validate a 64-bit account ID (hex with optional 0x, or decimal) -> '0x<16hex>'."""
    text = str(raw or '').strip()
    if not text:
        return ''
    if text.lower().startswith('0x') or any(c in 'abcdefABCDEF' for c in text):
        match = _HEX_ID_RE.fullmatch(text)
        if not match:
            raise ProfileError('账号 ID 格式无效：请填写 1–16 位十六进制（如 0x1122334455667788）或十进制正整数')
        val = int(match.group(1), 16)
    elif text.isdigit():
        val = int(text, 10)
    else:
        raise ProfileError('账号 ID 格式无效：请填写 1–16 位十六进制（如 0x1122334455667788）或十进制正整数')
    if val <= 0 or val > 0xFFFFFFFFFFFFFFFF:
        raise ProfileError('账号 ID 必须是大于 0 的 64 位整数')
    return f'0x{val:016x}'


def account_id_to_b64(raw):
    """Convert a 64-bit account ID string into Remote Play's 8-byte little-endian base64."""
    text = str(raw or '').strip()
    if not text:
        return ''
    try:
        clean = parse_account_id(text)
    except ProfileError:
        return ''
    val = int(clean[2:], 16)
    return base64.b64encode(val.to_bytes(8, 'little')).decode('ascii')


def _id_is_zero(raw):
    text = str(raw or '').strip().lower().removeprefix('0x')
    return not text or not any(ch in '123456789abcdef' for ch in text)


def extract_auth_dat(elf_bytes):
    """Extract the static 1200-byte signed auth.dat blob from a downloaded np-fake-signin ELF."""
    if not elf_bytes:
        return None
    idx = elf_bytes.find(NP_AUTH_DAT_MARKER)
    if idx < 0x44:
        return None
    start = idx - 0x44
    blob = elf_bytes[start:start + NP_AUTH_DAT_LEN]
    if len(blob) != NP_AUTH_DAT_LEN or blob[0] != 0x01:
        return None
    return bytes(blob)


def _resolve_target(info):
    """Match ps5upload's npBackupTarget(): foreground user, else sole local user, matched to its slot."""
    uid = int(info.get('uid') or 0)
    username = str(info.get('username') or '').strip()
    users = info.get('users') or []
    slots = info.get('slots') or []

    if uid == 0 and len(users) == 1:
        uid = int(users[0].get('uid') or 0)
        username = str(users[0].get('username') or '').strip()
    if uid == 0 or not username:
        return None

    slot = next((s for s in slots if str(s.get('name') or '').strip() == username), None)
    if slot is None:
        slot = next((s for s in slots if int(s.get('user_id') or 0) == uid), None)
    if slot is None:
        return {'uid': uid, 'uid_hex': f'0x{uid:08X}', 'username': username, 'slot': 0, 'slot_info': None}
    return {
        'uid': uid,
        'uid_hex': f'0x{uid:08X}',
        'username': username,
        'slot': int(slot['slot']),
        'slot_info': slot,
    }


class ProfileManager:
    """Coordinate PS5 offline account activation and np-fake-signin with safety backups."""

    def __init__(self, usbnet, data_dir, validate_ip, repo_dir=None, elf_port=ELF_PORT,
                 opener_factory=netproxy.opener, elf_sender=None, clock=time.time, sleep=time.sleep):
        self.usbnet = usbnet
        self.data_dir = Path(data_dir)
        self.validate_ip = validate_ip
        self.repo_dir = Path(repo_dir) if repo_dir else None
        self.elf_port = int(elf_port or ELF_PORT)
        self.opener_factory = opener_factory
        self.elf_sender = elf_sender
        self.clock = clock
        self.sleep = sleep
        self.payload_path = self.data_dir / 'np-fake-signin-ps5.elf'
        self.payload_meta_path = self.data_dir / 'np-fake-signin.json'
        self.lock = threading.Lock()

    def _require_profile(self, ip):
        try:
            return self.usbnet.require(ip, 'profile')
        except UsbnetError as exc:
            raise ProfileError(f'需要 PS5 上运行 tom-ps5-usbnet 0.4.3+：{exc}') from exc

    def _has_native_signin(self, ip, ep=None):
        info = ep if isinstance(ep, dict) else None
        if info is None:
            cached_fn = getattr(self.usbnet, 'cached', None)
            if callable(cached_fn):
                try:
                    info = cached_fn(ip)
                except Exception:
                    info = None
        feats = info.get('features') if isinstance(info, dict) else None
        return bool(feats and 'np_signin' in feats)

    def _elf_host(self, ip):
        """elfldr listens on the console's native IP when usbnet is on a USB adapter IP."""
        cached_fn = getattr(self.usbnet, 'cached', None)
        if callable(cached_fn):
            try:
                ep = cached_fn(ip)
            except Exception:
                ep = None
            if isinstance(ep, dict) and ep.get('mode') == 'usb' and ep.get('native_ip'):
                return str(ep['native_ip'])
        return ip

    # ---- np-fake-signin ELF storage ----
    def _find_repo_payload(self):
        if not self.repo_dir:
            return None
        payloads_dir = self.repo_dir / 'payloads'
        if not payloads_dir.is_dir():
            return None
        candidates = sorted(
            p for p in payloads_dir.iterdir()
            if p.is_file() and 'fake-signin' in p.name.lower() and 'ps4' not in p.name.lower()
            and p.suffix.lower() in ('.elf', '.bin')
        )
        return candidates[0] if candidates else None

    def payload_status(self):
        """Describe whether np-fake-signin-ps5.elf is available on the server."""
        if self.payload_path.is_file():
            try:
                meta = json.loads(self.payload_meta_path.read_text(encoding='utf-8'))
            except (OSError, ValueError):
                meta = {}
            size = self.payload_path.stat().st_size
            return {
                'available': True,
                'source': str(meta.get('source') or 'saved'),
                'filename': str(meta.get('filename') or self.payload_path.name),
                'size': size,
                'sha256': str(meta.get('sha256') or ''),
                'updated_at': meta.get('updated_at'),
                'project_url': NP_SIGNIN_PROJECT_URL,
                'download_url': NP_SIGNIN_GITHUB_URL,
            }
        repo_file = self._find_repo_payload()
        if repo_file is not None:
            return {
                'available': True,
                'source': 'repo',
                'filename': repo_file.name,
                'size': repo_file.stat().st_size,
                'sha256': '',
                'updated_at': int(repo_file.stat().st_mtime),
                'project_url': NP_SIGNIN_PROJECT_URL,
                'download_url': NP_SIGNIN_GITHUB_URL,
            }
        return {
            'available': False,
            'source': '',
            'filename': '',
            'size': 0,
            'sha256': '',
            'updated_at': None,
            'project_url': NP_SIGNIN_PROJECT_URL,
            'download_url': NP_SIGNIN_GITHUB_URL,
        }

    def _read_payload_bytes(self):
        if self.payload_path.is_file():
            return self.payload_path.read_bytes(), self.payload_path.name
        repo_file = self._find_repo_payload()
        if repo_file is not None:
            return repo_file.read_bytes(), repo_file.name
        raise ProfileError('服务器上还没有 np-fake-signin-ps5.elf：请先点击「从 GitHub 下载」或上传该 PS5 载荷文件')

    def save_signin_payload(self, data, filename='np-fake-signin-ps5.elf', source='upload'):
        """Validate and atomically store np-fake-signin-ps5.elf in data_dir."""
        if not isinstance(data, (bytes, bytearray)) or len(data) < NP_PAYLOAD_MIN:
            raise ProfileError('文件太小，不是有效的 PS5 ELF 载荷')
        if len(data) > NP_PAYLOAD_MAX:
            raise ProfileError('载荷文件超过 4 MiB 上限')
        if bytes(data[:4]) != b'\x7fELF':
            raise ProfileError('文件不是有效的 ELF 载荷（缺少 ELF 文件头）')
        clean_name = Path(str(filename or 'np-fake-signin-ps5.elf')).name
        if 'ps4' in clean_name.lower():
            raise ProfileError('检测到文件名含 ps4：请使用 PS5 版本（np-fake-signin-ps5.elf），不要发送 PS4 版本')
        digest = hashlib.sha256(data).hexdigest()
        with self.lock:
            self.data_dir.mkdir(parents=True, exist_ok=True)
            tmp = self.payload_path.with_suffix('.tmp')
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o644)
            with os.fdopen(fd, 'wb') as handle:
                handle.write(data)
            os.replace(tmp, self.payload_path)
            atomic_json(self.payload_meta_path, {
                'filename': clean_name,
                'source': source,
                'size': len(data),
                'sha256': digest,
                'updated_at': self.clock(),
            })
        return {'ok': True, 'payload': self.payload_status()}

    def fetch_signin_payload(self, url=NP_SIGNIN_GITHUB_URL):
        """Download np-fake-signin-ps5.elf from earthonion's GitHub release via netproxy."""
        request = urllib.request.Request(url, headers={'User-Agent': 'ps5-manage'})
        opener = self.opener_factory()
        try:
            with opener.open(request, timeout=30) as response:
                data = response.read(NP_PAYLOAD_MAX + 1)
        except Exception as exc:
            hint = netproxy.hint()
            raise ProfileError(f'下载 np-fake-signin-ps5.elf 失败：{exc}{hint}') from exc
        return self.save_signin_payload(data, filename='np-fake-signin-ps5.elf', source='github')

    # ---- console inspection & mutations ----
    def inspect(self, ip):
        """Read console account slots, local users, target readiness, and NP sign-in state."""
        ip = self.validate_ip(ip)
        ep = self._require_profile(ip)
        native_signin = self._has_native_signin(ip, ep)
        info = self.usbnet.request(ip, 'GET', '/mgmt/profile/info', timeout=15)
        slots = info.get('slots') if isinstance(info.get('slots'), list) else []
        for slot in slots:
            if isinstance(slot, dict) and not slot.get('id_b64'):
                slot['id_b64'] = account_id_to_b64(slot.get('id'))
        target = _resolve_target(info)

        np_state = None
        if target and target['slot'] > 0 and target['uid'] > 0:
            try:
                np_state = self.usbnet.request(
                    ip, 'GET', '/mgmt/profile/np/state',
                    query={'slot': str(target['slot']), 'uid': str(target['uid'])},
                    timeout=15,
                )
            except UsbnetError as exc:
                logging.debug('profile np state read failed on %s: %s', ip, exc)

        if target is None:
            readiness = {'kind': 'no_user', 'username': '', 'slot': 0, 'uid': 0}
        elif target['slot'] <= 0 or target['slot_info'] is None:
            readiness = {'kind': 'no_slot', 'username': target['username'], 'slot': 0, 'uid': target['uid']}
        elif not target['slot_info'].get('activated') or _id_is_zero(target['slot_info'].get('id')):
            readiness = {'kind': 'not_activated', 'username': target['username'],
                         'slot': target['slot'], 'uid': target['uid']}
        elif isinstance(np_state, dict) and np_state.get('signed_in'):
            readiness = {'kind': 'signed_in', 'username': target['username'],
                         'slot': target['slot'], 'uid': target['uid']}
        else:
            readiness = {'kind': 'ready', 'username': target['username'],
                         'slot': target['slot'], 'uid': target['uid']}

        slot_warning = ''
        if target and target['slot'] > 1:
            first_slot = next((s for s in slots if int(s.get('slot') or 0) == 1), None)
            first_name = str(first_slot.get('name') or '槽位 1') if first_slot else '槽位 1'
            slot_warning = (
                f'当前用户 {target["username"]} 位于槽位 {target["slot"]}，并非主机首个账号（{first_name}）。'
                f'np-fake-signin 会同时写入槽位 1 的注册表；更稳妥的做法是使用槽位 1 用户。'
                f'执行前会自动备份双槽位设置以便撤销。'
            )

        undo = 'none'
        if isinstance(np_state, dict):
            if np_state.get('backup'):
                undo = 'restore'
            elif str(np_state.get('dob') or '') == NP_TEMPLATE_DOB:
                undo = 'no_backup'

        return {
            'ok': True,
            'host': ip,
            'uid': int(info.get('uid') or 0),
            'uid_hex': str(info.get('uid_hex') or '0x00000000'),
            'username': str(info.get('username') or ''),
            'slots': slots,
            'users': info.get('users') or [],
            'target': {k: v for k, v in target.items() if k != 'slot_info'} if target else None,
            'readiness': readiness,
            'np_state': np_state,
            'undo': undo,
            'slot_warning': slot_warning,
            'native_signin': native_signin,
            'payload': self.payload_status(),
        }

    def activate(self, ip, slot, account_id=''):
        """Offline-activate one PS5 registry slot (offact parity)."""
        ip = self.validate_ip(ip)
        self._require_profile(ip)
        try:
            slot_num = int(slot)
        except (TypeError, ValueError) as exc:
            raise ProfileError('账号槽位必须是 1–16 的整数') from exc
        if not 1 <= slot_num <= 16:
            raise ProfileError('账号槽位必须在 1–16 之间')
        query = {'slot': str(slot_num)}
        clean_id = parse_account_id(account_id) if str(account_id or '').strip() else ''
        if clean_id:
            query['id'] = clean_id
        try:
            res = self.usbnet.request(ip, 'POST', '/mgmt/profile/activate', query=query, timeout=20)
        except UsbnetError as exc:
            raise ProfileError(f'离线激活槽位 {slot_num} 失败：{exc}') from exc
        return {
            'ok': True,
            'slot': slot_num,
            'id': res.get('id') or '',
            'id_b64': res.get('id_b64') or account_id_to_b64(res.get('id')),
            'old_id': res.get('old_id') or '0x0000000000000000',
            'profile': self.inspect(ip),
        }

    def clear_slot(self, ip, slot):
        """Clear offline activation on one PS5 registry slot."""
        ip = self.validate_ip(ip)
        self._require_profile(ip)
        try:
            slot_num = int(slot)
        except (TypeError, ValueError) as exc:
            raise ProfileError('账号槽位必须是 1–16 的整数') from exc
        if not 1 <= slot_num <= 16:
            raise ProfileError('账号槽位必须在 1–16 之间')
        try:
            self.usbnet.request(ip, 'POST', '/mgmt/profile/clear', query={'slot': str(slot_num)}, timeout=20)
        except UsbnetError as exc:
            raise ProfileError(f'清除槽位 {slot_num} 激活失败：{exc}') from exc
        return {'ok': True, 'slot': slot_num, 'profile': self.inspect(ip)}

    def _send_elf(self, ip, data):
        if callable(self.elf_sender):
            self.elf_sender(ip, data)
            return
        ElfldrClient(self._elf_host(ip), self.elf_port, timeout=15).run_bytes(data)

    def fake_signin(self, ip, slot=0, uid=0, region=''):
        """Back up NP state, apply fake PSN sign-in (native usbnet 0.4.4+ or elfldr), and verify."""
        ip = self.validate_ip(ip)
        ep = self._require_profile(ip)
        native_signin = self._has_native_signin(ip, ep)
        clean_region = str(region or '').strip().lower()
        if clean_region and (len(clean_region) != 2 or not clean_region.isascii() or not clean_region.isalpha()):
            raise ProfileError('账号地区代码无效：请留空或使用两位国家代码（如 jp、us、tw、cn）')
        state_before = self.inspect(ip)
        target = state_before.get('target') or {}
        use_slot = int(slot or target.get('slot') or 0)
        use_uid = int(uid or target.get('uid') or 0)
        if not 1 <= use_slot <= 16 or use_uid <= 0:
            raise ProfileError('未检测到可用的 PS5 用户或账号槽位：请先在 PS5 上登录一个本地用户')
        slot_obj = next((s for s in state_before['slots'] if int(s.get('slot') or 0) == use_slot), None)
        if not slot_obj or not slot_obj.get('activated') or _id_is_zero(slot_obj.get('id')):
            raise ProfileError(f'槽位 {use_slot} 尚未离线激活：请先点击「离线激活」分配 Account ID，再执行假登录 PSN')

        elf_bytes, elf_name = None, ''
        if native_signin:
            try:
                elf_bytes, elf_name = self._read_payload_bytes()
            except ProfileError:
                elf_bytes, elf_name = None, ''
        else:
            elf_bytes, elf_name = self._read_payload_bytes()

        # Mandatory pre-signin backup: refuse to mutate NP state without a backup.
        try:
            bak = self.usbnet.request(
                ip, 'POST', '/mgmt/profile/np/backup',
                query={'slot': str(use_slot), 'uid': str(use_uid)},
                timeout=20,
            )
        except UsbnetError as exc:
            raise ProfileError(f'假登录前备份账号设置失败，已中止执行：{exc}') from exc

        if native_signin:
            auth_blob = extract_auth_dat(elf_bytes) if elf_bytes else None
            signin_query = {'slot': str(use_slot), 'uid': str(use_uid)}
            if clean_region:
                signin_query['region'] = clean_region
            try:
                signin_res = self.usbnet.request(
                    ip, 'POST', '/mgmt/profile/np/signin',
                    query=signin_query,
                    body=auth_blob,
                    content_type='application/octet-stream' if auth_blob is not None else None,
                    timeout=30,
                )
            except UsbnetError as exc:
                raise ProfileError(f'写入假登录状态失败：{exc}') from exc
            try:
                np_after = self.usbnet.request(
                    ip, 'GET', '/mgmt/profile/np/state',
                    query={'slot': str(use_slot), 'uid': str(use_uid)},
                    timeout=10,
                )
            except UsbnetError:
                np_after = None
            verified = bool(isinstance(np_after, dict) and np_after.get('signed_in'))
            note = (
                '已通过 tom-ps5-usbnet 写入假登录数据并回读确认！请重启 PS5 使假登录生效，重启后重新越狱并登录该用户即可进行遥控游玩配对。'
                if verified else
                '已通过 tom-ps5-usbnet 写入假登录注册表，请重启 PS5 后重试配对。'
            )
            return {
                'ok': True,
                'verified': verified,
                'method': 'usbnet',
                'payload': elf_name or 'builtin',
                'country': str(signin_res.get('country') or clean_region),
                'locale': str(signin_res.get('locale') or ''),
                'auth_written': bool(signin_res.get('auth_written')),
                'slot': use_slot,
                'uid': use_uid,
                'backup_created': bool(bak.get('created')),
                'np_state': np_after,
                'profile': self.inspect(ip),
                'note': note,
            }

        try:
            self._send_elf(ip, elf_bytes)
        except ConsoleError as exc:
            raise ProfileError(
                f'无法通过 elfldr（{self._elf_host(ip)}:{self.elf_port}）发送 {elf_name}：{exc}。'
                f'请确认 PS5 上正在运行 elfldr。'
            ) from exc

        # Read back NP state until online_id + auth.dat appear (ps5upload parity).
        np_after = None
        verified = False
        for attempt in range(NP_READBACK_TRIES):
            if attempt > 0:
                self.sleep(NP_READBACK_SLEEP)
            try:
                np_after = self.usbnet.request(
                    ip, 'GET', '/mgmt/profile/np/state',
                    query={'slot': str(use_slot), 'uid': str(use_uid)},
                    timeout=10,
                )
            except UsbnetError:
                continue
            if isinstance(np_after, dict) and np_after.get('signed_in'):
                verified = True
                break

        note = (
            '已写入假登录数据并回读确认！请重启 PS5 使假登录生效，重启后重新越狱即可进行遥控游玩配对。'
            if verified else
            '已发送 np-fake-signin，但尚未回读到 online_id / auth.dat：请查看 PS5 屏幕通知，确认当前前台已登录该本地用户，或将主机 tom-ps5-usbnet 更新到 0.4.4+ 后重试。'
        )
        return {
            'ok': True,
            'verified': verified,
            'method': 'elfldr',
            'payload': elf_name,
            'slot': use_slot,
            'uid': use_uid,
            'backup_created': bool(bak.get('created')),
            'np_state': np_after,
            'profile': self.inspect(ip),
            'note': note,
        }

    def undo_signin(self, ip, uid=0):
        """Restore pre-signin NP registry keys and auth.dat/config.dat from console backup."""
        ip = self.validate_ip(ip)
        self._require_profile(ip)
        query = {'uid': str(int(uid))} if int(uid or 0) > 0 else None
        try:
            res = self.usbnet.request(ip, 'POST', '/mgmt/profile/np/restore', query=query, timeout=30)
        except UsbnetError as exc:
            raise ProfileError(f'撤销假登录失败：{exc}') from exc
        return {
            'ok': True,
            'uid': int(res.get('uid') or 0),
            'written': int(res.get('written') or 0),
            'profile': self.inspect(ip),
            'note': f'已恢复 {int(res.get("written") or 0)} 项原始注册表与文件，请重启 PS5 使恢复生效。',
        }
