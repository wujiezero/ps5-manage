"""PowerManager + PairingStore: sealed keys, pairing flows, standby order, wake jobs."""
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'server'))

from nas import SecretBox
from power import PairingStore, PowerError, PowerManager
from remoteplay import RemotePlayError
from usbnet import UsbnetError

IP = '192.168.1.5'


def make_box(folder):
    return SecretBox(Path(folder) / 'nas.key')


class FakeUsb:
    def __init__(self, responses=None):
        self.responses = dict(responses or {})
        self.calls = []

    def require(self, ip, feature):
        self.calls.append(('require', feature))
        reply = self.responses.get(('require', feature), {'base': 'http://x'})
        if isinstance(reply, Exception):
            raise reply
        return reply

    def request(self, ip, method, path, query=None, form=None, timeout=None, raw=False, limit=1 << 20):
        self.calls.append((method, path))
        reply = self.responses.get((method, path), {})
        if isinstance(reply, list):
            reply = reply.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply


class FakeRp:
    def __init__(self):
        self.registers = []
        self.register_results = []
        self.standby_calls = []
        self.wake_calls = []
        self.events = []
        self.sign_in_result = 'signed_in'
        self.sign_in_error = None

    def register(self, host, pin, account_id, timeout=30, port=9295):
        self.registers.append((host, pin, account_id))
        if self.register_results:
            result = self.register_results.pop(0)
            if isinstance(result, Exception):
                raise result
            return result
        return {'regist_key': 'ab' * 16, 'rp_key': 'cd' * 16, 'nickname': 'PS5-001', 'mac': 'aa'}

    standby_error = None

    def standby(self, host, regist_key, rp_key, timeout=20, port=9295):
        self.standby_calls.append(host)
        if self.standby_error:
            raise self.standby_error

    def wake(self, host, regist_key, port=9302):
        self.wake_calls.append(host)
        self.events.append('wake')

    def sign_in(self, host, regist_key, rp_key, deadline, on_state=None, port=9295):
        self.events.append('sign_in')
        if on_state:
            on_state('signing_in')
        if self.sign_in_error:
            raise self.sign_in_error
        return self.sign_in_result


class PairingStoreTests(unittest.TestCase):
    def test_sealed_round_trip_and_permissions(self):
        with tempfile.TemporaryDirectory() as folder:
            box = make_box(folder)
            store = PairingStore(Path(folder) / 'rp-pairings.json', box)
            store.put(IP, 'ab' * 16, 'cd' * 16, nickname='PS5-001', mac='aa:bb')
            # never plain text on disk
            raw = (Path(folder) / 'rp-pairings.json').read_text()
            self.assertNotIn('ab' * 16, raw)
            self.assertNotIn('cd' * 16, raw)
            mode = os.stat(Path(folder) / 'rp-pairings.json').st_mode & 0o777
            self.assertEqual(mode, 0o600)
            keys = store.get(IP)
            self.assertEqual(keys['regist_key'], 'ab' * 16)
            self.assertEqual(keys['rp_key'], 'cd' * 16)
            self.assertEqual(keys['nickname'], 'PS5-001')
            self.assertIn(IP, store.hosts())
            # survives a reload
            store2 = PairingStore(Path(folder) / 'rp-pairings.json', box)
            self.assertEqual(store2.get(IP)['rp_key'], 'cd' * 16)

    def test_missing_and_broken_entries_count_as_unpaired(self):
        with tempfile.TemporaryDirectory() as folder:
            box = make_box(folder)
            path = Path(folder) / 'rp-pairings.json'
            store = PairingStore(path, box)
            self.assertIsNone(store.get(IP))
            path.write_text(json.dumps({IP: {'sealed': 'garbage'}}))
            self.assertIsNone(store.get(IP))
            path.write_text('not json')
            self.assertIsNone(store.get(IP))

    def test_wrong_key_cannot_unseal(self):
        with tempfile.TemporaryDirectory() as folder, tempfile.TemporaryDirectory() as other:
            store = PairingStore(Path(folder) / 'rp-pairings.json', make_box(folder))
            store.put(IP, 'ab' * 16, 'cd' * 16)
            alien = PairingStore(Path(folder) / 'rp-pairings.json', make_box(other))
            self.assertIsNone(alien.get(IP))


class PairTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.box = make_box(self.folder.name)
        self.store = PairingStore(Path(self.folder.name) / 'rp-pairings.json', self.box)
        self.rp = FakeRp()
        # The console answers DDP as powered on in every pairing test.
        import power as power_module
        self._ddp = power_module.ddp_search
        power_module.ddp_search = lambda ips, timeout=1.5: {
            str(ip): {'state': 'on', 'code': 200, 'name': 'PS5', 'firmware': '9.60'} for ip in ips}
        self.addCleanup(setattr, power_module, 'ddp_search', self._ddp)

    def manager(self, usb):
        return PowerManager(usb, self.store, validate_ip=lambda ip: str(ip), rp=self.rp)

    def test_manual_pin_validation(self):
        power = self.manager(FakeUsb())
        for bad in ('1234', 'abcdefgh', '123456789'):
            with self.subTest(pin=bad), self.assertRaises((ValueError, PowerError)):
                power.pair(IP, pin=bad, account_id='AAAAAAAAAAA=')
        self.assertEqual(self.rp.registers, [])

    def test_manual_account_id_must_be_eight_bytes(self):
        power = self.manager(FakeUsb())
        with self.assertRaises(ValueError):
            power.pair(IP, pin='12345678', account_id='AAAA')   # 3 bytes
        import base64
        with self.assertRaises(ValueError):
            power.pair(IP, pin='12345678', account_id='!!!notbase64!!!')
        result = power.pair(IP, pin='1234-5678', account_id=base64.b64encode(b'12345678').decode())
        self.assertTrue(result['paired'])
        self.assertEqual(self.rp.registers[0][1], '12345678')   # dashes stripped
        self.assertEqual(self.store.get(IP)['rp_key'], 'cd' * 16)

    def test_helper_pairing_uses_usbnet_pin_and_cancels(self):
        usb = FakeUsb({
            ('POST', '/mgmt/rp/pin'): [{'pin': '78703893', 'account_id': 'AAAAAAAAAAA='}],
        })
        power = self.manager(usb)
        result = power.pair(IP)
        self.assertTrue(result['paired'])
        self.assertEqual(self.rp.registers[0][1], '78703893')
        paths = [call for call in usb.calls if isinstance(call, tuple) and len(call) == 2]
        self.assertIn(('POST', '/mgmt/rp/cancel'), paths)
        self.assertIn(('POST', '/mgmt/rp/pin'), paths)
        # cancel after success too
        self.assertEqual(paths.count(('POST', '/mgmt/rp/cancel')), 2)

    def test_helper_retries_while_pending_with_fresh_pin(self):
        usb = FakeUsb({
            ('POST', '/mgmt/rp/pin'): [
                {'pin': '11111111', 'account_id': 'AAAAAAAAAAA='},
                {'pin': '22222222', 'account_id': 'AAAAAAAAAAA='},
            ],
        })
        self.rp.register_results = [
            RemotePlayError('pending', 'still showing'),
            {'regist_key': 'ab' * 16, 'rp_key': 'cd' * 16, 'nickname': '', 'mac': ''},
        ]
        power = self.manager(usb)
        # avoid the real 2s sleeps between retries
        import power as power_module
        original = time.sleep
        power_module.time.sleep = lambda s: None
        try:
            result = power.pair(IP)
        finally:
            power_module.time.sleep = original
        self.assertTrue(result['paired'])
        self.assertEqual([r[1] for r in self.rp.registers], ['11111111', '22222222'])

    def test_helper_maps_no_user_error(self):
        usb = FakeUsb({
            ('POST', '/mgmt/rp/pin'): [UsbnetError('x', code='no_user')],
        })
        power = self.manager(usb)
        with self.assertRaisesRegex(PowerError, '已登录且已激活'):
            power.pair(IP)

    def test_helper_pin_failure_never_leaks_pin(self):
        usb = FakeUsb({
            ('POST', '/mgmt/rp/pin'): [{'pin': '12345678', 'account_id': 'AAAAAAAAAAA='}],
        })
        self.rp.register_results = [RemotePlayError('refused', 'boom')]
        power = self.manager(usb)
        try:
            power.pair(IP)
            self.fail('should raise')
        except PowerError as exc:
            self.assertNotIn('12345678', str(exc))

    def test_helper_pairing_works_when_ddp_is_silent_and_requires_rp_pin(self):
        import power as power_module
        power_module.ddp_search = lambda ips, timeout=1.5: {}
        usb = FakeUsb({
            ('POST', '/mgmt/rp/pin'): [{'pin': '78703893', 'account_id': 'AAAAAAAAAAA='}],
        })
        result = self.manager(usb).pair(IP)
        self.assertTrue(result['paired'])
        self.assertIn(('require', 'rp_pin'), usb.calls)


class StandbyTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.box = make_box(self.folder.name)
        self.store = PairingStore(Path(self.folder.name) / 'rp-pairings.json', self.box)
        self.rp = FakeRp()

    def manager(self, usb):
        return PowerManager(usb, self.store, validate_ip=lambda ip: str(ip), rp=self.rp)

    def test_standby_prefers_usbnet(self):
        usb = FakeUsb()
        result = self.manager(usb).standby(IP)
        self.assertTrue(result['ok'])
        self.assertIn(('POST', '/mgmt/power/standby'), usb.calls)
        self.assertEqual(self.rp.standby_calls, [])

    def test_standby_falls_back_to_remote_play_when_paired(self):
        self.store.put(IP, 'ab' * 16, 'cd' * 16)
        usb = FakeUsb({('require', 'standby'): UsbnetError('x', code='unreachable')})
        result = self.manager(usb).standby(IP)
        self.assertTrue(result['ok'])
        self.assertEqual(self.rp.standby_calls, [IP])

    def test_standby_falls_back_when_firmware_lacks_the_symbol(self):
        self.store.put(IP, 'ab' * 16, 'cd' * 16)
        usb = FakeUsb({('require', 'standby'): UsbnetError('x', code='unavailable')})
        result = self.manager(usb).standby(IP)
        self.assertTrue(result['ok'])
        self.assertEqual(self.rp.standby_calls, [IP])

    def test_standby_without_usbnet_or_pairing_explains(self):
        usb = FakeUsb({('require', 'standby'): UsbnetError('x', code='unreachable')})
        with self.assertRaisesRegex(PowerError, '配对遥控游玩'):
            self.manager(usb).standby(IP)


class WakeTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.box = make_box(self.folder.name)
        self.store = PairingStore(Path(self.folder.name) / 'rp-pairings.json', self.box)
        self.rp = FakeRp()

    def manager(self, usb):
        return PowerManager(usb, self.store, validate_ip=lambda ip: str(ip), rp=self.rp)

    def _wait_job(self, power, timeout=10):
        deadline = time.time() + timeout
        while time.time() < deadline:
            with power.lock:
                job = dict(power.jobs.get(IP) or {})
            if job.get('state') in ('done', 'failed'):
                return job
            time.sleep(0.05)
        self.fail('wake job did not finish')

    def test_wake_requires_pairing(self):
        power = self.manager(FakeUsb())
        with self.assertRaisesRegex(PowerError, '配对'):
            power.wake(IP)

    def test_wake_job_done_when_signed_in(self):
        self.store.put(IP, 'ab' * 16, 'cd' * 16)
        power = self.manager(FakeUsb())
        power.wake(IP)
        job = self._wait_job(power)
        self.assertEqual(job['state'], 'done')
        self.assertTrue(job['signed_in'])
        self.assertTrue(self.rp.wake_calls)     # DDP WAKEUP datagrams sent
        self.assertEqual(self.rp.events[0], 'wake')  # WAKEUP goes out before sign_in dials TCP 9295

    def test_wake_job_failed_with_friendly_message(self):
        self.store.put(IP, 'ab' * 16, 'cd' * 16)
        self.rp.sign_in_error = RemotePlayError('in_use', 'another session')
        power = self.manager(FakeUsb())
        power.wake(IP)
        job = self._wait_job(power)
        self.assertEqual(job['state'], 'failed')
        self.assertIn('占用', job['error'])

    def test_passcode_needed_is_not_signed_in(self):
        self.store.put(IP, 'ab' * 16, 'cd' * 16)
        self.rp.sign_in_result = 'passcode_needed'
        power = self.manager(FakeUsb())
        power.wake(IP)
        job = self._wait_job(power)
        self.assertEqual(job['state'], 'done')
        self.assertFalse(job['signed_in'])
        self.assertIn('密码', job['message'])

    def test_remote_play_error_mapped_by_exact_code(self):
        # Each code maps to its own message; the console's text must never
        # re-tag it ('pin' inside an unrelated message stays refused).
        expected = {
            'pin': 'PIN',
            'pending': '仍在显示配对 PIN',
            'in_use': '占用',
            'refused': '拒绝',
            'timeout': '超时',
            'unreachable': '连不上',
            'protocol': '格式',
            'closed': '中断',
        }
        self.store.put(IP, 'ab' * 16, 'cd' * 16)
        usb = FakeUsb({('require', 'standby'): UsbnetError('x', code='unreachable')})
        for code, needle in expected.items():
            self.rp.standby_error = RemotePlayError(code, 'pin 0x80108b09 garbage text')
            self.rp.standby_calls = []
            with self.assertRaises(PowerError) as ctx:
                self.manager(usb).standby(IP)
            self.assertIn(needle, str(ctx.exception), f'{code}: {ctx.exception}')
            if code != 'pin':
                self.assertNotIn('PIN 不正确', str(ctx.exception),
                                 f'{code} must not be mistagged as pin by the payload text')

    def test_friendly_rewrites_known_codes(self):
        from power import friendly
        self.assertIn('遥控游玩', friendly('rp_off: x'))
        self.assertIn('配对信息', friendly('not paired'))
        self.assertEqual(friendly(''), '操作失败')


if __name__ == '__main__':
    unittest.main()
