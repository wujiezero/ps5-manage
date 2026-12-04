"""PS5 power: rest-mode status, Remote Play pairing, wake-and-sign-in, standby.

Waking a PS5 properly needs a Remote Play control session after the DDP
wake-up (a bare wake falls back to rest mode after five minutes with
"RemotePlayConnectTimeout"). That protocol lives in remoteplay.py inside this
service now. Pairing keys are sealed with the same SecretBox as the NAS
logins and stored per console IP; they never leave the server, and the
browser only learns whether a console is paired.

Standby prefers the console's tom-ps5-usbnet (no pairing needed); the Remote
Play session is the fallback for consoles that are paired but not running it.
"""
import base64
import binascii
import json
import logging
import os
import re
import threading
import time

import remoteplay
from ps5 import ddp_search
from remoteplay import RemotePlayError
from usbnet import UsbnetError

WAKE_TIMEOUT = 150       # wake-login waits for the console to boot and sign in
POLL_INTERVAL = 2.0


class PowerError(RuntimeError):
    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


# Console/remote-play refusals rewritten for people. Matching is on substrings
# of the English text, so unknown messages still pass through.
_HINTS = (
    ('rp_off', '主机未开启遥控游玩：在 PS5 设置 › 系统 › 遥控游玩 中打开「启用遥控游玩」'),
    ('remote play', '主机未开启遥控游玩，或该用户未允许遥控游玩'),
    ('pending', '主机仍在显示配对 PIN 或拒绝了配对请求（若刚完成离线激活/假登录请先重启 PS5 并登录该用户后重试）'),
    ('in_use', '主机正在被另一个遥控游玩会话占用：先关闭它'),
    ('pin', '配对 PIN 不正确或已过期：在 PS5 设置 › 系统 › 遥控游玩 › 链接装置 获取新的 8 位数字'),
    ('not paired', '没有这台主机的配对信息，请先配对'),
    ('timed out', '连接主机超时：请确认主机在线且与本服务同一网段'),
    ('timeout', '连接主机超时：请确认主机在线且与本服务同一网段'),
    ('unreachable', '连不上主机：请确认主机在线且与本服务同一网段'),
    ('unavailable', '当前固件不支持这个功能'),
)


# RemotePlayError mapped strictly by its code: substring matching would let
# unrelated console text shadow the real cause.
_RP_MESSAGES = {
    'pin': '配对 PIN 不正确或已过期：在 PS5 设置 › 系统 › 遥控游玩 › 链接装置 获取新的 8 位数字',
    'pending': '主机仍在显示配对 PIN 或拒绝了配对请求：若刚做完离线激活/假登录，请先重启 PS5、重新越狱并登录该用户后再重试',
    'in_use': '主机正在被另一个遥控游玩会话占用：先关闭它',
    'refused': '主机拒绝了遥控游玩请求',
    'timeout': '连接主机超时：请确认主机在线且与本服务同一网段',
    'unreachable': '连不上主机：请确认主机在线且与本服务同一网段',
    'protocol': '主机的遥控游玩回复格式不正确',
    'closed': '主机中断了遥控游玩连接',
}


def rp_friendly(exc):
    hint = _RP_MESSAGES.get(getattr(exc, 'code', ''))
    text = str(exc)
    if not hint:
        return friendly(text)
    return f'{hint}（{text[:160]}）' if text and hint not in text else hint


def friendly(message):
    text = str(message or '')
    lower = text.lower()
    for needle, hint in _HINTS:
        if needle in lower:
            return f'{hint}（{text[:160]}）' if text and hint not in text else hint
    return text or '操作失败'


class PairingStore:
    """Sealed Remote Play pairing keys per console IP, next to the service data.

    Keys are sealed with the same SecretBox as the NAS logins (AAD 'rp:<ip>'),
    so the JSON alone is useless. Keyed by IP: an IP change needs a new pairing.
    """

    def __init__(self, path, box):
        self.path = path
        self.box = box
        self.lock = threading.Lock()

    def _read(self):
        try:
            with open(self.path, 'r', encoding='utf-8') as stream:
                document = json.load(stream)
        except (OSError, ValueError):
            return {}
        return document if isinstance(document, dict) else {}

    def _write(self, document):
        temporary = str(self.path) + '.tmp'
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(descriptor, 'w', encoding='utf-8') as stream:
            json.dump(document, stream)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, self.path)

    def get(self, ip):
        """{'regist_key','rp_key','nickname','mac'} or None; broken entries count as unpaired."""
        with self.lock:
            entry = self._read().get(str(ip))
        if not isinstance(entry, dict) or not entry.get('sealed'):
            return None
        try:
            payload, _unused = self.box.open('rp:' + str(ip), entry['sealed'])
            keys = json.loads(payload)
        except Exception as exc:
            logging.warning('rp pairing for %s cannot be unsealed: %s', ip, exc)
            return None
        if not keys.get('regist_key') or not keys.get('rp_key'):
            return None
        return {'regist_key': keys['regist_key'], 'rp_key': keys['rp_key'],
                'nickname': str(entry.get('nickname') or ''), 'mac': str(entry.get('mac') or '')}

    def put(self, ip, regist_key, rp_key, nickname='', mac=''):
        sealed = self.box.seal('rp:' + str(ip), json.dumps({'regist_key': regist_key, 'rp_key': rp_key}), '')
        with self.lock:
            document = self._read()
            document[str(ip)] = {'sealed': sealed, 'nickname': str(nickname or ''), 'mac': str(mac or ''),
                                 'paired_at': time.time()}
            self._write(document)

    def hosts(self):
        with self.lock:
            document = self._read()
        return {ip for ip, entry in document.items() if isinstance(entry, dict) and entry.get('sealed')}


class PowerManager:
    def __init__(self, usbnet, store, validate_ip=None, rp=remoteplay):
        self.usbnet = usbnet
        self.store = store
        self.validate_ip = validate_ip or (lambda ip: ip)
        self.rp = rp
        self.lock = threading.Lock()
        self.jobs = {}          # ip -> wake job

    # -- reads --
    def status(self, ip):
        ip = self.validate_ip(ip)
        reply = ddp_search([ip], timeout=1.0).get(ip)
        with self.lock:
            job = dict(self.jobs.get(ip) or {})
        return {
            'ip': ip,
            'state': reply['state'] if reply else 'off',
            'code': reply['code'] if reply else 0,
            'name': reply['name'] if reply else '',
            'firmware': reply['firmware'] if reply else '',
            'paired': ip in self.store.hosts(),
            'job': job or None,
        }

    # -- pairing --
    def pair(self, ip, pin=None, account_id=None):
        ip = self.validate_ip(ip)
        if pin:
            reply = ddp_search([ip], timeout=1.5).get(ip)
            if not reply or reply.get('state') != 'on':
                raise PowerError('配对需要主机处于开机状态')
            digits = re.sub(r'[\s-]', '', str(pin))
            if not (digits.isdigit() and len(digits) == 8):
                raise ValueError('PIN 是 PS5 屏幕上显示的 8 位数字')
            account = str(account_id or '').strip()
            try:
                raw = base64.b64decode(account, validate=True)
            except (binascii.Error, ValueError) as exc:
                raise ValueError('PSN 账号 ID 是 base64 编码的 8 字节') from exc
            if len(raw) != 8:
                raise ValueError('PSN 账号 ID 是 base64 编码的 8 字节')
            keys = self._register(ip, digits, account)
        else:
            keys = self._pair_with_helper(ip)
        self.store.put(ip, keys['regist_key'], keys['rp_key'], keys.get('nickname', ''), keys.get('mac', ''))
        return {'ok': True, 'nickname': str(keys.get('nickname') or ''), 'paired': True}

    def _register(self, ip, pin, account_id):
        try:
            return self.rp.register(ip, pin, account_id)
        except RemotePlayError as exc:
            raise PowerError(rp_friendly(exc)) from exc

    def _pair_with_helper(self, ip):
        """PIN from the console itself through usbnet; up to 3 tries while it stays pending.

        Do not gate on DDP beforehand: when Remote Play is still off on the PS5,
        DDP does not answer, and /mgmt/rp/pin is what enables Remote Play first.
        """
        try:
            self.usbnet.require(ip, 'rp_pin')
        except UsbnetError as exc:
            if exc.code == 'unreachable':
                reply = ddp_search([ip], timeout=1.0).get(ip)
                if reply and reply.get('state') == 'standby':
                    raise PowerError('配对需要主机处于开机状态（当前处于待机）') from exc
            raise PowerError(friendly(str(exc))) from exc
        last_error = None
        for _attempt in range(3):
            try:
                self.usbnet.request(ip, 'POST', '/mgmt/rp/cancel', timeout=10)
            except UsbnetError:
                pass                # best effort: dropping a leftover PIN
            try:
                answer = self.usbnet.request(ip, 'POST', '/mgmt/rp/pin', timeout=30)
            except UsbnetError as exc:
                if exc.code in ('no_user', 'not_activated'):
                    raise PowerError('主机上没有已登录且已激活 PSN 的用户') from exc
                if exc.code == 'rp_off':
                    raise PowerError('主机未能打开遥控游玩：在 PS5 设置 › 系统 › 遥控游玩 中打开') from exc
                if exc.code == 'unavailable':
                    raise PowerError('当前固件不支持这个功能') from exc
                if exc.code == 'pin_failed':
                    raise PowerError('主机没有生成配对 PIN：稍后重试') from exc
                if exc.code == 'registry_error':
                    raise PowerError('读取主机的用户注册信息失败') from exc
                raise PowerError(friendly(str(exc))) from exc
            pin, account = str(answer.get('pin') or ''), str(answer.get('account_id') or '')
            try:
                keys = self.rp.register(ip, pin, account)
                try:
                    self.usbnet.request(ip, 'POST', '/mgmt/rp/cancel', timeout=10)
                except UsbnetError:
                    pass
                return keys
            except RemotePlayError as exc:
                last_error = exc
                if exc.code != 'pending':
                    break
                time.sleep(2.0)
        try:
            self.usbnet.request(ip, 'POST', '/mgmt/rp/cancel', timeout=10)
        except UsbnetError:
            pass
        exc = last_error or RemotePlayError('refused')
        raise PowerError(rp_friendly(exc))

    # -- actions --
    def standby(self, ip):
        ip = self.validate_ip(ip)
        keys = self.store.get(ip)
        try:
            self.usbnet.require(ip, 'standby')
            self.usbnet.request(ip, 'POST', '/mgmt/power/standby', timeout=20)
            return {'ok': True}
        except UsbnetError as usb_error:
            if usb_error.code not in ('unreachable', 'outdated', 'unavailable'):
                raise PowerError(friendly(str(usb_error))) from usb_error
            if not keys:
                raise PowerError('进入待机需要 PS5 上运行 tom-ps5-usbnet，或先配对遥控游玩') from usb_error
        try:
            self.rp.standby(ip, keys['regist_key'], keys['rp_key'])
        except RemotePlayError as exc:
            raise PowerError(rp_friendly(exc)) from exc
        return {'ok': True}

    def wake(self, ip):
        """Start wake-and-sign-in in the background; the page polls status()."""
        ip = self.validate_ip(ip)
        if not self.store.get(ip):
            raise PowerError('需要先配对遥控游玩才能唤醒')
        with self.lock:
            job = self.jobs.get(ip)
            if job and job['state'] in ('waking', 'signing_in'):
                return dict(job)
            job = {'state': 'waking', 'started': time.time(), 'error': '', 'finished': None,
                   'message': '正在发送唤醒请求…'}
            self.jobs[ip] = job
        threading.Thread(target=self._wake, args=(ip,), daemon=True, name='ps5-wake').start()
        return dict(job)

    def _update(self, ip, **fields):
        with self.lock:
            self.jobs.setdefault(ip, {}).update(fields)

    def _wake(self, ip):
        keys = self.store.get(ip)
        if not keys:
            self._update(ip, state='failed', error='没有这台主机的配对信息，请先配对', message='没有这台主机的配对信息，请先配对',
                         finished=time.time())
            return
        deadline = time.monotonic() + WAKE_TIMEOUT
        stop_waking = threading.Event()
        result = {}
        wake_sent = threading.Event()

        def send_wakes():
            attempt = 0
            while not stop_waking.is_set() and time.monotonic() < deadline:
                try:
                    self.rp.wake(ip, keys['regist_key'])
                except Exception as exc:
                    logging.warning('wakeup datagram to %s failed: %s', ip, exc)
                finally:
                    wake_sent.set()
                attempt += 1
                reply = ddp_search([ip], timeout=0.8).get(ip)
                if reply and reply.get('state') == 'on':
                    return
                # Back off after the initial tries so a resting console is not flooded.
                stop_waking.wait(2.0 if attempt < 3 else 5.0)

        def sign_in():
            wake_sent.wait(2.0)
            try:
                result['state'] = self.rp.sign_in(
                    ip, keys['regist_key'], keys['rp_key'], deadline,
                    on_state=lambda state: self._update(ip, state='signing_in', message='主机已开机，正在登录用户…'))
            except Exception as exc:
                result['error'] = exc
            finally:
                stop_waking.set()

        waker = threading.Thread(target=send_wakes, daemon=True, name='ps5-wake-ddp')
        signer = threading.Thread(target=sign_in, daemon=True, name='ps5-wake-login')
        waker.start()
        signer.start()
        while signer.is_alive():
            signer.join(POLL_INTERVAL)
            reply = ddp_search([ip], timeout=0.8).get(ip)
            if reply and reply['state'] == 'on':
                with self.lock:
                    current = self.jobs.get(ip) or {}
                if current.get('state') == 'waking':
                    self._update(ip, message='主机正在启动…')
            elif reply and reply['state'] == 'standby':
                with self.lock:
                    current = self.jobs.get(ip) or {}
                if current.get('state') == 'waking':
                    self._update(ip, message='已发送唤醒包，等待主机从待机启动…')
        stop_waking.set()
        if 'error' in result:
            exc = result['error']
            message = rp_friendly(exc) if isinstance(exc, RemotePlayError) else friendly(str(exc))
            logging.warning('wake-login %s failed: %s', ip, exc)
            self._update(ip, state='failed', error=message, message=message, finished=time.time())
            return
        signed_in = result.get('state') == 'signed_in'
        message = '主机已唤醒并登录用户' if signed_in else '主机已唤醒，停在用户选择/密码界面'
        self._update(ip, state='done', signed_in=signed_in, message=message, finished=time.time())
