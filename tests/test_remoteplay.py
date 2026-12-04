"""Remote Play port: playactor's crypto vectors plus a fake console over loopback."""
import base64
import socket
import struct
import sys
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'server'))

import remoteplay
from remoteplay import RemotePlayError


# ---------------------------------------------------------------- crypto vectors

class CryptoVectorTests(unittest.TestCase):
    def test_pin_seed_ps5_matches_playactor(self):
        # playactor test/remoteplay/crypto/modern-test.ts: pin 78703893, initKeyOff 0x1e
        seed = remoteplay._pin_seed(78703893, 0x1e)
        self.assertEqual(seed.hex(), 'e29d644c141b9d617431a56d34cfc17f')

    def test_registration_payload_matches_chiaki_vector(self):
        # playactor registration-test.ts: pin 13374201, account AAAAAAAAAEI=, fixed nonce
        nonce = bytes([0x13, 0x37, 0xde, 0xad, 0xbe, 0xef, 0xc0, 0xff,
                       0xee, 0x42, 0x63, 0x68, 0x69, 0x61, 0x6b, 0x69])
        crypto = remoteplay._PinCrypto('13374201', nonce)
        payload = crypto.encrypt_record({'Client-Type': remoteplay.CLIENT_TYPE, 'Np-AccountId': 'AAAAAAAAAEI='})
        expected = (
            '4141414141414141414141414141414141414141414141414141414141414141414141414141'
            '4141414141414141414141414141414141414141414141414141414141414141414141414141'
            '4141414141414141414141414141414141414141414141414141414141414141414141414141'
            '4141414141414141414141414141414141414141414141414141414141414141414141414141'
            '4141414141414141414141414141414141414141414141414141414141414141414141414141'
            '41414141414141414167dd36ad47d4c2ce414141414141414141414141414141414141414141'
            '4141414141414141414141414141414141414141414141414141414141414141414141414141'
            '4141414141414141414141414141414141414141414141414141414141414141414141414141'
            '4141414141414141414141414141414141414141414141414141414141414141414141414141'
            '4141414141414141414141414141414141414141414141414141414141414141414141414141'
            '4141414141414141414141414141414141414141418ed494ee70eba06b414141414141414141'
            '4141414141414141414141414141414141414141414141414141414141414141414141414141'
            '414141414141414141414141414141414141414141414141b444c33edc7eaca50ca55f7988c3'
            '1ec4fd893b5c64dd7741a324f483ee61919bdfc5b712343be1c66fb6ec0fc6f38bd6c653bd50'
            '1115aaa75ed916405b312627fd8a98949dc8b245507cb7ec4fde1bdac6bd449964b3d6cedfc0'
            'dd95f39e4e4718c47c23bb45499830c465')
        self.assertEqual(len(payload.hex()), len(expected))
        self.assertEqual(payload.hex(), expected)

    def test_credential_derivation(self):
        # regist key hex bytes -> utf-8 string -> parsed as hex integer -> decimal string
        key = '31323334353637383930616263646566'  # '1234567890abcdef' as bytes
        self.assertEqual(remoteplay.credential(key), str(int('1234567890abcdef', 16)))
        # NUL-padded 16-byte form (as stored by ps5upload/chiaki) must strip trailing NULs
        padded = '61316232633364340000000000000000'  # b'a1b2c3d4\x00...'
        self.assertEqual(remoteplay.credential(padded), str(int('a1b2c3d4', 16)))

    def test_auth_codec_round_trip(self):
        server_nonce = bytes(range(16))
        one = remoteplay._AuthCodec(b'k' * 16, server_nonce)
        two = remoteplay._AuthCodec(b'k' * 16, server_nonce)
        secret = b'\x00\x01\x02secret'
        self.assertEqual(two.decode_buffer(one.encode_buffer(secret)), secret)
        # counters make each buffer's IV unique
        self.assertNotEqual(one.encode_buffer(secret), one.encode_buffer(secret))


# ---------------------------------------------------------------- fake console

class FakeConsole:
    """A minimal PS5 remote-play endpoint on 127.0.0.1 (UDP search + TCP/HTTP).

    ctrl_plan: list of 'reset' | 'accept' — what each ctrl connection does, in order.
    """

    def __init__(self, pin=None, nonce=None, regist_key='aa' * 16, rp_key='bb' * 16,
                 ctrl_plan=('accept',), login_result=0, passcode=False, close_init=False,
                 pending_once=False, piggyback=False, plain_server_type=False):
        self.pin = pin
        self.nonce = nonce or bytes(16)
        self.regist_key = regist_key
        self.rp_key = rp_key
        self.ctrl_plan = list(ctrl_plan)
        self.login_result = login_result
        self.passcode = passcode
        self.close_init = close_init
        self.pending_once = pending_once
        self.piggyback = piggyback
        self.plain_server_type = plain_server_type
        self.init_count = 0
        self.init_keys = []
        self.ctrl_count = 0
        self.packets = []
        self.udp_seen = []
        self._stop = threading.Event()
        # UDP and TCP do not share a port namespace. Pick a free TCP port
        # first (the bind that used to fail under load), then retry if the
        # same UDP port is already taken.
        last_error = None
        for _ in range(50):
            tcp = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            tcp.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            tcp.bind(('127.0.0.1', 0))
            port = tcp.getsockname()[1]
            udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            udp.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                udp.bind(('127.0.0.1', port))
            except OSError as exc:
                last_error = exc
                udp.close()
                tcp.close()
                continue
            self.tcp, self.udp, self.port = tcp, udp, port
            break
        else:
            raise last_error
        self.udp.settimeout(0.5)
        self.tcp.listen(8)
        self.tcp.settimeout(0.5)
        self.threads = [threading.Thread(target=self._udp_loop, daemon=True),
                        threading.Thread(target=self._tcp_loop, daemon=True)]
        for thread in self.threads:
            thread.start()

    def close(self):
        self._stop.set()
        for thread in self.threads:
            thread.join(2)
        self.udp.close()
        self.tcp.close()

    def _udp_loop(self):
        while not self._stop.is_set():
            try:
                data, addr = self.udp.recvfrom(1024)
            except socket.timeout:
                continue
            except OSError:
                return
            if data[:4] == b'SRC3':
                self.udp_seen.append(addr)
                try:
                    self.udp.sendto(b'RES3', addr)
                except OSError:
                    pass

    def _tcp_loop(self):
        while not self._stop.is_set():
            try:
                conn, _ = self.tcp.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    @staticmethod
    def _read_request(conn):
        conn.settimeout(5)
        head = b''
        while b'\r\n\r\n' not in head:
            chunk = conn.recv(4096)
            if not chunk:
                return None
            head += chunk
        text, rest = head.split(b'\r\n\r\n', 1)
        lines = text.decode('iso-8859-1').split('\r\n')
        method, path, _ = lines[0].split(' ', 2)
        headers = {}
        for line in lines[1:]:
            key, sep, value = line.partition(':')
            if sep:
                headers[key.strip().lower()] = value.strip()
        length = int(headers.get('content-length') or 0)
        while len(rest) < length:
            chunk = conn.recv(65536)
            if not chunk:
                break
            rest += chunk
        return method, path, headers, rest[:length]

    def _reply(self, conn, status=200, reason='OK', headers=None, body=b'', keep=False):
        lines = [f'HTTP/1.1 {status} {reason}']
        for key, value in (headers or {}).items():
            lines.append(f'{key}: {value}')
        lines.append(f'Content-Length: {len(body)}')
        lines.append('Connection: ' + ('keep-alive' if keep else 'close'))
        conn.sendall(('\r\n'.join(lines) + '\r\n\r\n').encode('ascii') + body)

    def _serve(self, conn):
        try:
            request = self._read_request(conn)
            if request is None:
                conn.close()
                return
            method, path, headers, body = request
            if path == '/sie/ps5/rp/sess/rgst':
                self._handle_register(conn, body)
            elif path == '/sie/ps5/rp/sess/init':
                self.init_count += 1
                self.init_keys.append(headers.get('rp-registkey', ''))
                if self.close_init:
                    conn.close()          # no reply at all: another session is active
                    return
                self._reply(conn, headers={'RP-Nonce': base64.b64encode(self.nonce).decode()})
                conn.close()
            elif path == '/sie/ps5/rp/sess/ctrl':
                index = self.ctrl_count
                self.ctrl_count += 1
                action = self.ctrl_plan[index] if index < len(self.ctrl_plan) else 'accept'
                if action == 'reset':
                    conn.close()
                    return
                if action == 'refuse_80108bff':
                    self._reply(conn, status=403, reason='Forbidden',
                                headers={'RP-Application-Reason': '0x80108bff'})
                    conn.close()
                    return
                codec = remoteplay._AuthCodec(bytes.fromhex(self.rp_key), self.nonce)
                if self.plain_server_type:
                    server_type = '0'        # what the old fake sent: not decodable
                else:
                    server_type = base64.b64encode(codec.encode_buffer(b'\x00\x00\x00\x00')).decode()
                head = self._reply_bytes(headers={'RP-Server-Type': server_type}, keep=True)
                if self.piggyback:
                    heartbeat = struct.pack('>IHH', 0, remoteplay.TYPE_HEARTBEAT, 0)
                    conn.sendall(head + heartbeat)
                else:
                    conn.sendall(head)
                self._ctrl_session(conn, codec)
            else:
                self._reply(conn, status=404, reason='Not Found')
                conn.close()
        except OSError:
            try:
                conn.close()
            except OSError:
                pass

    def _handle_register(self, conn, body):
        if self.pending_once:
            self.pending_once = False
            self._reply(conn, status=403, reason='Forbidden',
                        headers={'RP-Application-Reason': '0x80108b03'})
            conn.close()
            return
        crypto = remoteplay._PinCrypto(self.pin, self.nonce)
        record = crypto.decrypt(body[len(crypto.preface):])
        self.register_record = remoteplay._parse_body(record)
        reply = {'RP-Key': self.rp_key, 'PS5-RegistKey': self.regist_key,
                 'PS5-Nickname': 'PS5-TEST', 'PS5-Mac': 'aabbccddeeff', 'AP-Name': 'ap-ignored'}
        formatted = ''.join(f'{key}: {value}\r\n' for key, value in reply.items()).encode()
        # reply uses the same stream position as the client's encrypt (counter 0)
        self._reply(conn, body=crypto.preface[:0] + remoteplay._aes_cfb(crypto.seed, crypto.iv, formatted))
        conn.close()

    def _reply_bytes(self, status=200, reason='OK', headers=None, body=b'', keep=False):
        lines = [f'HTTP/1.1 {status} {reason}']
        for key, value in (headers or {}).items():
            lines.append(f'{key}: {value}')
        lines.append(f'Content-Length: {len(body)}')
        lines.append('Connection: ' + ('keep-alive' if keep else 'close'))
        return ('\r\n'.join(lines) + '\r\n\r\n').encode('ascii') + body

    def _ctrl_session(self, conn, codec):
        conn.settimeout(5)
        try:
            while not self._stop.is_set():
                head = b''
                while len(head) < 8:
                    chunk = conn.recv(8 - len(head))
                    if not chunk:
                        conn.close()
                        return
                    head += chunk
                length, packet_type, _ = struct.unpack('>IHH', head)
                payload = b''
                while len(payload) < length:
                    chunk = conn.recv(length - len(payload))
                    if not chunk:
                        conn.close()
                        return
                    payload += chunk
                self.packets.append(packet_type)
                if packet_type == remoteplay.CMD_STANDBY:
                    conn.close()
                    return
                if packet_type == remoteplay.CMD_LOGIN:
                    if self.passcode:
                        self._send(conn, remoteplay.TYPE_PASSCODE, b'', codec)
                    else:
                        self._send(conn, remoteplay.TYPE_LOGIN, bytes([self.login_result]), codec)
        except OSError:
            try:
                conn.close()
            except OSError:
                pass

    @staticmethod
    def _send(conn, packet_type, payload, codec):
        data = codec.encode_buffer(payload) if payload else b''
        conn.sendall(struct.pack('>IHH', len(data), packet_type, 0) + data)


class ConsoleTests(unittest.TestCase):
    def setUp(self):
        self.consoles = []
        # Registration uses a fixed nonce so the fake console can decrypt the record.
        self.fixed_nonce = bytes(range(16))
        self._urandom = remoteplay.os.urandom
        remoteplay.os.urandom = lambda n: self.fixed_nonce[:n]
        self.addCleanup(setattr, remoteplay.os, 'urandom', self._urandom)
        # no real sleeps between retries
        self._sleep = remoteplay.time.sleep
        remoteplay.time.sleep = lambda s: None
        self.addCleanup(setattr, remoteplay.time, 'sleep', self._sleep)

    def console(self, **kwargs):
        kwargs.setdefault('pin', '78703893')
        kwargs.setdefault('nonce', self.fixed_nonce)
        console = FakeConsole(**kwargs)
        self.consoles.append(console)
        self.addCleanup(console.close)
        return console

    def test_register_happy_path(self):
        console = self.console()
        keys = remoteplay.register('127.0.0.1', '78703893', 'AAAAAAAAAEI=', timeout=5, port=console.port)
        self.assertEqual(keys['rp_key'], console.rp_key)
        self.assertEqual(keys['regist_key'], console.regist_key)
        self.assertEqual(keys['nickname'], 'PS5-TEST')
        self.assertEqual(keys['mac'], 'aabbccddeeff')
        self.assertTrue(console.udp_seen, 'registration must be preceded by the UDP search')
        self.assertEqual(console.register_record.get('Np-AccountId'), 'AAAAAAAAAEI=')

    def test_register_pending_maps_to_pending(self):
        console = self.console(pending_once=True)
        with self.assertRaises(RemotePlayError) as ctx:
            remoteplay.register('127.0.0.1', '78703893', 'AAAAAAAAAEI=', timeout=5, port=console.port)
        self.assertEqual(ctx.exception.code, 'pending')

    def test_sign_in_ctrl_resets_retry_ctrl_but_init_once(self):
        console = self.console(ctrl_plan=['reset', 'reset', 'accept'])
        deadline = time.monotonic() + 20
        result = remoteplay.sign_in('127.0.0.1', console.regist_key, console.rp_key,
                                    deadline, port=console.port)
        self.assertEqual(result, 'signed_in')
        self.assertEqual(console.init_count, 1, 'session-init must never be repeated after a nonce')
        self.assertEqual(console.ctrl_count, 3)
        self.assertIn(remoteplay.CMD_LOGIN, console.packets)

    def test_sign_in_passcode(self):
        console = self.console(passcode=True)
        result = remoteplay.sign_in('127.0.0.1', console.regist_key, console.rp_key,
                                    time.monotonic() + 10, port=console.port)
        self.assertEqual(result, 'passcode_needed')

    def test_sign_in_init_closed_is_in_use(self):
        console = self.console(close_init=True)
        with self.assertRaises(RemotePlayError) as ctx:
            remoteplay.sign_in('127.0.0.1', console.regist_key, console.rp_key,
                               time.monotonic() + 10, port=console.port)
        self.assertEqual(ctx.exception.code, 'in_use')

    def test_standby(self):
        console = self.console()
        remoteplay.standby('127.0.0.1', console.regist_key, console.rp_key,
                           timeout=5, port=console.port)
        self.assertIn(remoteplay.CMD_STANDBY, console.packets)
        self.assertNotIn(remoteplay.CMD_LOGIN, console.packets, 'standby must not log in first')

    def test_sign_in_piggyback_heartbeat_in_ctrl_head(self):
        # The heartbeat arrives in the same recv as the ctrl response head:
        # it must still be answered, and sign-in must succeed.
        console = self.console(piggyback=True)
        result = remoteplay.sign_in('127.0.0.1', console.regist_key, console.rp_key,
                                    time.monotonic() + 10, port=console.port)
        self.assertEqual(result, 'signed_in')
        deadline = time.monotonic() + 2
        while remoteplay.CMD_HEARTBEAT not in console.packets and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertIn(remoteplay.CMD_HEARTBEAT, console.packets, 'the heartbeat must be answered')
        self.assertIn(remoteplay.CMD_LOGIN, console.packets)

    def test_undecodable_server_type_is_protocol_error(self):
        # A plaintext/garbage rp-server-type (what the old client accepted) is rejected.
        console = self.console(plain_server_type=True)
        with self.assertRaises(RemotePlayError) as ctx:
            remoteplay.sign_in('127.0.0.1', console.regist_key, console.rp_key,
                               time.monotonic() + 4, port=console.port)
        self.assertEqual(ctx.exception.code, 'protocol')

    def test_sign_in_retries_booting_80108bff_on_ctrl(self):
        console = self.console(ctrl_plan=['refuse_80108bff', 'accept'])
        result = remoteplay.sign_in('127.0.0.1', console.regist_key, console.rp_key,
                                    time.monotonic() + 20, port=console.port)
        self.assertEqual(result, 'signed_in')
        self.assertEqual(console.init_count, 1)
        self.assertEqual(console.ctrl_count, 2)

    def test_session_init_strips_nul_padding_from_regist_key(self):
        console = self.console()
        padded = '61316232633364340000000000000000'
        remoteplay._session_init('127.0.0.1', console.port, padded, timeout=5)
        self.assertEqual(console.init_keys, ['6131623263336434'])

    def test_wakeup_exact_bytes(self):
        listener = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        listener.bind(('127.0.0.1', 0))
        listener.settimeout(3)
        self.addCleanup(listener.close)
        regist_key = b'a1b2c3d4'.hex()
        remoteplay.wake('127.0.0.1', regist_key, port=listener.getsockname()[1])
        data, _ = listener.recvfrom(1024)
        expected = ('WAKEUP * HTTP/1.1\n'
                    'client-type:vr\n'
                    'auth-type:R\n'
                    'model:w\n'
                    'app-type:r\n'
                    f'user-credential:{remoteplay.credential(regist_key)}\n'
                    'device-discovery-protocol-version:00030010\n').encode('ascii') + b'\x00'
        self.assertEqual(data, expected)
        # NUL-padded 16-byte regist key produces the exact same WAKEUP datagram
        remoteplay.wake('127.0.0.1', regist_key + '00' * 8, port=listener.getsockname()[1])
        data2, _ = listener.recvfrom(1024)
        self.assertEqual(data2, expected)

    def test_unreachable_host(self):
        # nothing listening on this port
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.bind(('127.0.0.1', 0))
        port = sock.getsockname()[1]
        sock.close()
        with self.assertRaises(RemotePlayError) as ctx:
            remoteplay._session_init('127.0.0.1', port, 'aa' * 16, timeout=2)
        self.assertEqual(ctx.exception.code, 'unreachable')


if __name__ == '__main__':
    unittest.main()
