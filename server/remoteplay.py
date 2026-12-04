"""Remote Play protocol for the PS5: pairing registration, wake, sign-in, standby.

Ported from playactor (https://github.com/dhleong/playactor),
Copyright (c) Daniel Leong. Licensed under the ISC License:

Permission to use, copy, modify, and/or distribute this software for any
purpose with or without fee is hereby granted, provided that the above
copyright notice and this permission notice appear in all copies.

THE SOFTWARE IS PROVIDED "AS IS" AND THE AUTHOR DISCLAIMS ALL WARRANTIES
WITH REGARD TO THIS SOFTWARE INCLUDING ALL IMPLIED WARRANTIES OF
MERCHANTABILITY AND FITNESS. IN NO EVENT SHALL THE AUTHOR BE LIABLE FOR
ANY SPECIAL, DIRECT, INDIRECT, OR CONSEQUENTIAL DAMAGES OR ANY DAMAGES
WHATSOEVER RESULTING FROM LOSS OF USE, DATA OR PROFITS, WHETHER IN AN
ACTION OF CONTRACT, NEGLIGENCE OR OTHER TORTIOUS ACTION, ARISING OUT OF
OR IN CONNECTION WITH THE USE OR PERFORMANCE OF THIS SOFTWARE.

Only the PS5 paths are ported. Never log keys, PINs or account ids.
"""
import base64
import binascii
import hashlib
import hmac as hmac_mod
import os
import socket
import struct
import time

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from remoteplay_keys import AERO_KEYS_PS5, AUTH_NONCE_KEYS_PS5, AUTH_SEED_KEYS_PS5, INIT_KEYS_PS5

REST_PORT = 9295
WAKE_PORT = 9302
NONCE_LEN = 16
PADDING_BYTES = 480
HMAC_KEY_PS5 = bytes.fromhex('464687b349ca8ce859c5270f5d7a69d6')
CLIENT_TYPE = 'dabfa2ec873de5839bee8d3f4c0239c4282c07c25c6077a2931afcf0adc0d34f'
RP_VERSION = '1.0'
DDP_VERSION_PS5 = '00030010'
OS_TYPE = 'Win10.0.0'
DID_PREFIX = bytes([0x00, 0x18, 0x00, 0x00, 0x00, 0x07, 0x00, 0x40, 0x00, 0x80])
DID_SUFFIX = bytes(6)

CMD_STANDBY = 0x50
CMD_LOGIN = 0x05
CMD_HEARTBEAT = 0x1fe
TYPE_PASSCODE = 0x4
TYPE_LOGIN = 0x05
TYPE_HEARTBEAT = 0xfe

# Console reason codes seen in the rp-application-reason header.
_REASONS = {
    '80108b09': 'pin',          # registration failed, probably invalid PIN
    '80108b02': 'pin',          # invalid PSN id: the account id is wrong too
    '80108b03': 'pending',
    '80108b10': 'in_use',
    '80108b15': 'refused',      # remote play crashed on the console
    '80108b11': 'refused',      # rp-version mismatch
    '80108bff': 'refused',
}


class RemotePlayError(RuntimeError):
    """code: pin | pending | in_use | refused | timeout | unreachable | protocol"""

    def __init__(self, code, message='', reason=''):
        super().__init__(message or code)
        self.code = code
        self.reason = reason


def _aes_cfb(key, iv, data, decrypt=False):
    cipher = Cipher(algorithms.AES(key), modes.CFB(iv))
    ctx = cipher.decryptor() if decrypt else cipher.encryptor()
    return ctx.update(data) + ctx.finalize()


def _generate_iv(nonce, counter):
    mac = hmac_mod.new(HMAC_KEY_PS5, nonce + struct.pack('>Q', counter), hashlib.sha256)
    return mac.digest()[:NONCE_LEN]


def _pin_seed(pin_number, init_key_off):
    seed = bytearray(16)
    for i in range(16):
        seed[i] = INIT_KEYS_PS5[(i * 0x20 + init_key_off) % len(INIT_KEYS_PS5)]
    seed[0xc] ^= (pin_number >> 0x18) & 0xff
    seed[0xd] ^= (pin_number >> 0x10) & 0xff
    seed[0xe] ^= (pin_number >> 0x08) & 0xff
    seed[0xf] ^= pin_number & 0xff
    return bytes(seed)


def _sign_padding(nonce, padding):
    """Write the aeropause signature into the 480 registration padding bytes."""
    aero_off = padding[0] >> 3
    wurzelbert = (-0x2d) & 0xff        # PS5
    aeropause = bytearray(16)
    for i in range(16):
        k = AERO_KEYS_PS5[i * 0x20 + aero_off]
        aeropause[i] = ((nonce[i] ^ k) + wurzelbert + i) & 0xff
    padding[0xc7:0xc7 + 8] = aeropause[8:16]
    padding[0x191:0x191 + 8] = aeropause[0:8]


def _transform_server_nonce(server_nonce):
    key_off = (server_nonce[0] >> 3) * 0x70
    nonce = bytearray(16)
    for i in range(16):
        key = AUTH_NONCE_KEYS_PS5[key_off + i]
        nonce[i] = ((server_nonce[i] - 0x2d - i) ^ key) & 0xff
    return bytes(nonce)


def _auth_seed(auth_key, server_nonce):
    key_off = (server_nonce[7] >> 3) * 0x70
    seed = bytearray(16)
    for i in range(16):
        key = AUTH_SEED_KEYS_PS5[key_off + i]
        v = auth_key[i]
        v = (v + 0x18 + i) & 0xff
        v ^= server_nonce[i]
        seed[i] = (v ^ key) & 0xff
    return bytes(seed)


class _PinCrypto:
    """Registration codec: preface + AES-128-CFB record, keyed by the PIN."""

    def __init__(self, pin, nonce):
        pin_number = int(pin, 10)
        preface = bytearray(b'A' * PADDING_BYTES)
        self.seed = _pin_seed(pin_number, preface[0x18d] & 0x1f)
        _sign_padding(nonce, preface)
        self.preface = bytes(preface)
        self.iv = _generate_iv(nonce, 0)

    def encrypt_record(self, record):
        formatted = ''.join(f'{key}: {value}\r\n' for key, value in record.items())
        payload = formatted.encode('utf-8')
        return self.preface + _aes_cfb(self.seed, self.iv, payload)

    def decrypt(self, payload):
        return _aes_cfb(self.seed, self.iv, payload, decrypt=True)


class _AuthCodec:
    """Control-session codec: every buffer gets a fresh counter-derived IV."""

    def __init__(self, rp_key, server_nonce):
        if len(rp_key) != NONCE_LEN:
            raise RemotePlayError('protocol', '配对密钥格式不正确')
        self.seed = _auth_seed(rp_key, server_nonce)
        self.nonce = _transform_server_nonce(server_nonce)
        self.encrypt_counter = 0
        self.decrypt_counter = 0

    def encode_buffer(self, data):
        iv = _generate_iv(self.nonce, self.encrypt_counter)
        self.encrypt_counter += 1
        return _aes_cfb(self.seed, iv, data)

    def decode_buffer(self, data):
        iv = _generate_iv(self.nonce, self.decrypt_counter)
        self.decrypt_counter += 1
        return _aes_cfb(self.seed, iv, data, decrypt=True)


def _parse_body(body):
    result = {}
    for line in body.decode('utf-8', 'replace').split('\r\n'):
        key, sep, value = line.partition(':')
        if sep and value.strip():
            result[key] = value.strip()
    return result


def _regist_key_bytes(regist_key_hex):
    """Decode regist_key hex and drop any NUL padding the console/client appended."""
    raw = bytes.fromhex(str(regist_key_hex or '').strip())
    return raw.split(b'\x00', 1)[0]


def credential(regist_key_hex):
    """The DDP user-credential derived from a regist key (yes, really)."""
    as_string = _regist_key_bytes(regist_key_hex).decode('utf-8').strip()
    if not as_string:
        raise ValueError('empty regist key')
    return str(int(as_string, 16))


def _send_udp_search(host, timeout, port=REST_PORT):
    """SRC3 search that warns the console a registration is coming."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        try:
            sock.bind(('', REST_PORT))
        except OSError:
            sock.bind(('', 0))
        sock.settimeout(min(5.0, max(0.5, timeout)))
        deadline = time.monotonic() + timeout
        sock.sendto(b'SRC3', (host, port))
        while time.monotonic() < deadline:
            try:
                data, _addr = sock.recvfrom(1024)
            except socket.timeout:
                continue
            except OSError as exc:
                raise RemotePlayError('unreachable', str(exc)) from exc
            if data[:4] == b'RES3':
                return
        raise RemotePlayError('timeout', '主机没有回应遥控游玩注册搜索')
    finally:
        sock.close()


class _RestResponse:
    def __init__(self, status, reason, headers, body, sock=None, leftover=b''):
        self.status = status
        self.reason = reason
        self.headers = headers
        self.body = body
        self.sock = sock
        self.leftover = leftover


def _rest_request(host, port, method, path, headers=None, body=b'', timeout=20, keep_socket=False):
    """Minimal HTTP/1.1 round trip that can hand the socket over afterwards."""
    try:
        sock = socket.create_connection((host, port), timeout=timeout)
    except (ConnectionRefusedError, socket.timeout, TimeoutError) as exc:
        raise RemotePlayError('unreachable', str(exc)) from exc
    except OSError as exc:
        raise RemotePlayError('unreachable', str(exc)) from exc
    try:
        sock.settimeout(timeout)
        lines = [f'{method} {path} HTTP/1.1', f'Host: {host}:{port}', 'User-Agent: remoteplay Windows']
        if body:
            lines.append(f'Content-Length: {len(body)}')
        else:
            # The console answers 403 to a GET without an explicit Content-Length.
            lines.append('Content-Length: 0')
        for key, value in (headers or {}).items():
            lines.append(f'{key}: {value}')
        lines.append('Connection: close' if not keep_socket else 'Connection: keep-alive')
        request = ('\r\n'.join(lines) + '\r\n\r\n').encode('ascii') + body
        try:
            sock.sendall(request)
        except OSError as exc:
            raise RemotePlayError('unreachable', str(exc)) from exc
        head = b''
        while b'\r\n\r\n' not in head:
            try:
                chunk = sock.recv(4096)
            except socket.timeout as exc:
                raise RemotePlayError('timeout', '主机没有回应') from exc
            except OSError as exc:
                raise RemotePlayError('unreachable', str(exc)) from exc
            if not chunk:
                raise RemotePlayError('closed', '主机中断了连接')
            head += chunk
            if len(head) > 65536:
                raise RemotePlayError('protocol', '主机回复头部过长')
        head_text, rest = head.split(b'\r\n\r\n', 1)
        lines_out = head_text.decode('iso-8859-1').split('\r\n')
        parts = lines_out[0].split(' ', 2)
        if len(parts) < 2 or not parts[1].isdigit():
            raise RemotePlayError('protocol', '主机回复格式不正确')
        status = int(parts[1])
        reason_text = parts[2] if len(parts) > 2 else ''
        response_headers = {}
        for line in lines_out[1:]:
            key, sep, value = line.partition(':')
            if sep:
                response_headers[key.strip().lower()] = value.strip()
        raw_len = response_headers.get('content-length')
        if raw_len:
            try:
                length = int(raw_len)
            except ValueError as exc:
                raise RemotePlayError('protocol', '主机回复长度格式不正确') from exc
            if length < 0 or length > 65536:
                raise RemotePlayError('protocol', '主机回复长度超出限制')
        else:
            length = 0
        while len(rest) < length:
            try:
                chunk = sock.recv(65536)
            except socket.timeout as exc:
                raise RemotePlayError('timeout', '主机没有回应') from exc
            except OSError as exc:
                raise RemotePlayError('unreachable', str(exc)) from exc
            if not chunk:
                break
            rest += chunk
        response = _RestResponse(status, reason_text, response_headers, rest[:length] if length else b'',
                                 sock if keep_socket else None, rest[length:] if length else rest)
    except Exception:
        sock.close()
        raise
    if status >= 300:
        sock.close()
        raw_code = (response.headers.get('rp-application-reason') or '').strip().lower()
        code = raw_code[2:] if raw_code.startswith('0x') else raw_code
        mapped = _REASONS.get(code, 'refused')
        raise RemotePlayError(mapped, f'主机拒绝了遥控游玩请求（{status} {reason_text} {code}）', reason=code)
    if not keep_socket:
        sock.close()
    return response


def register(host, pin, account_id_b64, timeout=30, port=REST_PORT):
    """Pair with the console; returns {'regist_key','rp_key','nickname','mac'} (hex keys)."""
    pin = str(pin).strip()
    _send_udp_search(host, timeout, port)
    time.sleep(0.1)         # some consoles refuse requests that arrive too fast
    nonce = os.urandom(NONCE_LEN)
    crypto = _PinCrypto(pin, nonce)
    body = crypto.encrypt_record({'Client-Type': CLIENT_TYPE, 'Np-AccountId': account_id_b64})
    response = _rest_request(host, port, 'POST', '/sie/ps5/rp/sess/rgst',
                             headers={'RP-Version': RP_VERSION}, body=body, timeout=timeout)
    decoded = crypto.decrypt(response.body)
    registration = _parse_body(decoded)
    rp_key = registration.get('RP-Key', '')
    regist_key = registration.get('PS5-RegistKey', '')
    if len(rp_key) != 2 * NONCE_LEN or not regist_key:
        raise RemotePlayError('protocol', '主机的配对回复缺少密钥')
    return {'regist_key': regist_key, 'rp_key': rp_key,
            'nickname': registration.get('PS5-Nickname') or registration.get('AP-Name', ''),
            'mac': registration.get('PS5-Mac', '')}


def _pad(data, expected=NONCE_LEN):
    if len(data) > expected:
        raise RemotePlayError('protocol', '密钥长度不正确')
    return data + bytes(expected - len(data))


def wake(host, regist_key_hex, port=WAKE_PORT):
    """Send one DDP WAKEUP datagram (chiaki-ng / ps5upload wire format with trailing NUL).

    The PS5 standby responder expects a NUL-terminated datagram (`len + 1` bytes, matching
    chiaki-ng and ps5upload); without the trailing NUL it can read past the packet and
    ignore wakeups or wedge its standby responder.
    """
    message = (
        'WAKEUP * HTTP/1.1\n'
        'client-type:vr\n'
        'auth-type:R\n'
        'model:w\n'
        'app-type:r\n'
        f'user-credential:{credential(regist_key_hex)}\n'
        f'device-discovery-protocol-version:{DDP_VERSION_PS5}\n'
    ).encode('ascii') + b'\x00'
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.sendto(message, (host, port))
    finally:
        sock.close()


def _session_init(host, port, regist_key_hex, timeout):
    trimmed_key = _regist_key_bytes(regist_key_hex).hex()
    response = _rest_request(host, port, 'GET', '/sie/ps5/rp/sess/init',
                             headers={'RP-RegistKey': trimmed_key, 'RP-Version': RP_VERSION},
                             timeout=timeout)
    nonce_b64 = response.headers.get('rp-nonce')
    if not nonce_b64:
        raise RemotePlayError('protocol', '主机没有返回会话 nonce')
    try:
        nonce = base64.b64decode(nonce_b64)
    except (ValueError, binascii.Error) as exc:
        raise RemotePlayError('protocol', '会话 nonce 编码不正确') from exc
    if len(nonce) != NONCE_LEN:
        raise RemotePlayError('protocol', '会话 nonce 长度不正确')
    return nonce


def _open_ctrl(host, port, regist_key_hex, rp_key, nonce, timeout):
    """Open the control socket; returns (socket, codec) once the console accepts."""
    codec = _AuthCodec(rp_key, nonce)

    def encrypt(data):
        return base64.b64encode(codec.encode_buffer(data)).decode('ascii')

    padded_key = _pad(_regist_key_bytes(regist_key_hex))
    did = DID_PREFIX + hashlib.sha256(padded_key).digest()[:16] + DID_SUFFIX
    type_buffer = struct.pack('<i', 1)
    headers = {
        'RP-Auth': encrypt(padded_key),
        'RP-Version': RP_VERSION,
        'RP-Did': encrypt(did),
        'RP-ControllerType': '3',
        'RP-ClientType': '11',
        'RP-OSType': encrypt(OS_TYPE.encode('utf-8')),
        'RP-ConPath': '1',
        'RP-StartBitrate': encrypt(bytes(4)),
        'RP-StreamingType': encrypt(type_buffer),
    }
    response = _rest_request(host, port, 'GET', '/sie/ps5/rp/sess/ctrl',
                             headers=headers, timeout=timeout, keep_socket=True)
    try:
        encoded_type = response.headers.get('rp-server-type')
        if not encoded_type:
            raise RemotePlayError('protocol', '主机没有接受控制连接')
        # The header is encrypted like every control buffer; decoding it spends
        # decrypt counter 0, so the packet stream starts at counter 1.
        try:
            codec.decode_buffer(base64.b64decode(encoded_type))
        except (ValueError, binascii.Error) as exc:
            raise RemotePlayError('protocol', '主机的控制回复无法解码') from exc
    except Exception:
        if response.sock is not None:
            response.sock.close()
        raise
    return response.sock, codec, bytearray(response.leftover)


def _send_packet(sock, packet_type, payload=b''):
    prelude = struct.pack('>IHH', len(payload), packet_type, 0)
    sock.sendall(prelude + payload)


def _fill(buf, sock, count, deadline):
    """Take count bytes, buffered bytes first; exactly count bytes come out."""
    while len(buf) < count:
        if deadline is not None and time.monotonic() >= deadline:
            raise RemotePlayError('timeout', '等待主机回复超时')
        try:
            chunk = sock.recv(65536)
        except socket.timeout as exc:
            raise RemotePlayError('timeout', '等待主机回复超时') from exc
        except OSError as exc:
            raise RemotePlayError('unreachable', str(exc)) from exc
        if not chunk:
            raise RemotePlayError('refused', '主机关闭了控制连接')
        buf += chunk
    out = bytes(buf[:count])
    del buf[:count]
    return out


def _read_packet(sock, codec, timeout, deadline=None, buf=None):
    """Read one control packet; answers heartbeats. Returns (type, payload)."""
    if buf is None:
        buf = bytearray()
    sock.settimeout(timeout)
    head = _fill(buf, sock, 8, deadline)
    length, packet_type, _zero = struct.unpack('>IHH', head)
    if length > (1 << 20):
        raise RemotePlayError('protocol', '控制包过长')
    payload = _fill(buf, sock, length, deadline) if length else b''
    if payload:
        payload = codec.decode_buffer(payload)
    if packet_type == TYPE_HEARTBEAT:
        _send_packet(sock, CMD_HEARTBEAT)
        return None, None
    return packet_type, payload


def sign_in(host, regist_key_hex, rp_key_hex, deadline, on_state=None, port=REST_PORT):
    """Wake-sign-in handshake. Returns 'signed_in' or 'passcode_needed'.

    Measured console behaviour (FW 9.60), followed exactly: a console still in
    standby answers session-init and hands out a nonce but resets the ctrl
    connection until it has booted; asking init again after that returns
    0x80108b10 IN_USE and never recovers. So session-init is retried only while
    it gets no HTTP answer at all; once a nonce is obtained init is never asked
    again, and only the ctrl request is retried (about every second) until the
    console accepts it or the deadline passes.
    """
    rp_key = bytes.fromhex(rp_key_hex)
    nonce = None
    while time.monotonic() < deadline:
        try:
            nonce = _session_init(host, port, regist_key_hex, timeout=min(10.0, max(2.0, deadline - time.monotonic())))
            break
        except RemotePlayError as exc:
            if exc.code == 'closed':
                # An established init connection that closes without any reply means
                # another session is active; a booting console resets ctrl instead.
                raise RemotePlayError('in_use', str(exc)) from exc
            if exc.code in ('unreachable', 'timeout') and time.monotonic() < deadline:
                time.sleep(1.0)
                continue
            raise
    if nonce is None:
        raise RemotePlayError('timeout', '等待主机开机超时')
    # Never init again from here: only the ctrl request is retried. A console still
    # booting resets the ctrl connection, so refused/timeout/closed are all retried.
    sock = codec = buf = None
    while time.monotonic() < deadline:
        try:
            sock, codec, buf = _open_ctrl(host, port, regist_key_hex, rp_key, nonce,
                                          timeout=min(10.0, max(2.0, deadline - time.monotonic())))
            break
        except RemotePlayError as exc:
            # A waking console may briefly return 0x80108bff while finishing boot.
            transient = exc.code in ('unreachable', 'timeout', 'closed') or exc.reason == '80108bff'
            if transient and time.monotonic() < deadline:
                time.sleep(1.0)
                continue
            raise
    if sock is None:
        raise RemotePlayError('timeout', '等待主机接受控制连接超时')
    assert buf is not None
    if on_state:
        on_state('signing_in')
    try:
        _send_packet(sock, CMD_LOGIN)
        login_deadline = min(deadline, time.monotonic() + 30)
        while time.monotonic() < login_deadline:
            packet_type, payload = _read_packet(sock, codec, timeout=10.0, deadline=login_deadline, buf=buf)
            if packet_type is None:
                continue            # heartbeat answered
            if packet_type == TYPE_PASSCODE:
                return 'passcode_needed'
            if packet_type == TYPE_LOGIN:
                result = payload[0] if payload else 1
                if result == 0:
                    return 'signed_in'
                raise RemotePlayError('refused', '主机拒绝了登录')
        raise RemotePlayError('timeout', '等待登录结果超时')
    finally:
        try:
            sock.close()
        except OSError:
            pass


def standby(host, regist_key_hex, rp_key_hex, timeout=20, port=REST_PORT):
    """Enter rest mode: init + ctrl (no login, like playactor), send Standby, wait for close."""
    nonce = _session_init(host, port, regist_key_hex, timeout=timeout)
    sock, codec, buf = _open_ctrl(host, port, regist_key_hex, bytes.fromhex(rp_key_hex), nonce, timeout=timeout)
    try:
        _send_packet(sock, CMD_STANDBY)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                _read_packet(sock, codec, timeout=2.0, deadline=deadline, buf=buf)
            except RemotePlayError as exc:
                if exc.code == 'timeout':
                    continue
                return              # closed/reset: the console is going to rest
        raise RemotePlayError('timeout', '主机没有进入待机')
    finally:
        try:
            sock.close()
        except OSError:
            pass
