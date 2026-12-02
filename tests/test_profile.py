import io
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'server'))
from profile import NP_AUTH_DAT_LEN, NP_AUTH_DAT_MARKER, ProfileError, ProfileManager, account_id_to_b64, \
    extract_auth_dat, parse_account_id
from usbnet import UsbnetError


class FakeUsbnet:
    def __init__(self, features=('apps', 'rp_pin', 'profile')):
        self.features = set(features)
        self.uid = 0x19db99b1
        self.username = 'User1'
        self.slots = [{
            'slot': 1, 'user_id': self.uid, 'name': 'User1', 'type': '',
            'flags': 0, 'id': '0x0000000000000000', 'id_b64': '',
            'activated': False, 'offline_activated': False,
        }]
        self.np_state = {
            'ok': True, 'slot': 1, 'uid': self.uid, 'uid_hex': '0x19DB99B1',
            'backup': False, 'backup_slot': 0, 'online_id': '', 'dob': '',
            'auth_dat': False, 'config_dat': True, 'signed_in': False,
            'sub_account': None, 'offline_adult': None, 'age': None, 'login_flag': 0,
        }
        self.backup_fail = False
        self.backup_calls = 0
        self.signin_bodies = []
        self.signin_queries = []

    def cached(self, host):
        return {'features': sorted(self.features)}

    def require(self, host, feature):
        if feature not in self.features:
            raise UsbnetError('outdated', code='outdated')
        return {'features': sorted(self.features)}

    def request(self, host, method, path, query=None, body=None, content_type=None, timeout=15):
        query = query or {}
        if method == 'GET' and path == '/mgmt/profile/info':
            return {
                'ok': True, 'uid': self.uid, 'uid_hex': f'0x{self.uid:08X}',
                'username': self.username, 'slots': [dict(s) for s in self.slots],
                'users': [{'uid': self.uid, 'uid_hex': f'0x{self.uid:08X}', 'username': self.username}],
            }
        if method == 'POST' and path == '/mgmt/profile/activate':
            slot_num = int(query['slot'])
            aid = query.get('id') or '0x1122334455667788'
            b64 = account_id_to_b64(aid)
            for s in self.slots:
                if s['slot'] == slot_num:
                    old = s['id']
                    s.update(id=aid, id_b64=b64, type='np', flags=0x1002, activated=True, offline_activated=True)
                    return {'ok': True, 'slot': slot_num, 'id': aid, 'id_b64': b64, 'old_id': old}
            raise UsbnetError('not_found', code='not_found')
        if method == 'POST' and path == '/mgmt/profile/clear':
            slot_num = int(query['slot'])
            for s in self.slots:
                if s['slot'] == slot_num:
                    s.update(id='0x0000000000000000', id_b64='', flags=0, activated=False, offline_activated=False)
            return {'ok': True, 'slot': slot_num}
        if method == 'GET' and path == '/mgmt/profile/np/state':
            return dict(self.np_state)
        if method == 'POST' and path == '/mgmt/profile/np/backup':
            self.backup_calls += 1
            if self.backup_fail:
                raise UsbnetError('backup failed', code='failed')
            self.np_state['backup'] = True
            self.np_state['backup_slot'] = int(query.get('slot') or 1)
            return {'ok': True, 'uid': self.uid, 'slot': 1, 'created': True}
        if method == 'POST' and path == '/mgmt/profile/np/signin':
            self.signin_bodies.append(body)
            self.signin_queries.append(dict(query))
            self.np_state.update(
                online_id=self.username, dob='1983-04-12', auth_dat=bool(body),
                signed_in=True, sub_account=2, age=38, login_flag=6,
            )
            return {'ok': True, 'slot': int(query.get('slot') or 1), 'uid': self.uid,
                    'country': query.get('region') or 'us', 'locale': 'ja-JP' if query.get('region') == 'jp' else 'en-US',
                    'auth_written': bool(body), 'config_written': True, 'signed_in': True}
        if method == 'POST' and path == '/mgmt/profile/np/restore':
            if not self.np_state['backup']:
                raise UsbnetError('no backup', code='np_no_backup')
            self.np_state.update(backup=False, online_id='', dob='', auth_dat=False, signed_in=False)
            return {'ok': True, 'uid': self.uid, 'written': 14, 'failed': 0}
        raise UsbnetError('unknown', code='not_found')


class FakeResponse:
    def __init__(self, data):
        self.buf = io.BytesIO(data)

    def read(self, n=-1):
        return self.buf.read(n)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass


class ProfileManagerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.usbnet = FakeUsbnet()
        self.sent_elfs = []
        self.fake_elf = b'\x7fELF' + b'\x00' * 8192

        def fake_opener():
            class _Op:
                def open(_, req, timeout=30):
                    return FakeResponse(self.fake_elf)
            return _Op()

        def fake_sender(ip, data):
            self.sent_elfs.append((ip, len(data)))
            # Simulate np-fake-signin writing online_id + auth.dat + template dob
            self.usbnet.np_state.update(
                online_id='User1', dob='1983-04-12', auth_dat=True, signed_in=True,
            )

        self.mgr = ProfileManager(
            self.usbnet, Path(self.tmp.name), lambda ip: str(ip).strip(),
            opener_factory=fake_opener, elf_sender=fake_sender, sleep=lambda _: None,
        )

    def test_account_id_parsing_and_base64(self):
        self.assertEqual(parse_account_id('0x1122334455667788'), '0x1122334455667788')
        # Matches ps5upload accountId.test.ts verified vector!
        self.assertEqual(account_id_to_b64('0x1122334455667788'), 'iHdmVUQzIhE=')
        with self.assertRaises(ProfileError):
            parse_account_id('0x0')
        with self.assertRaises(ProfileError):
            parse_account_id('not-hex')

    def test_payload_validation_rejects_ps4_and_non_elf(self):
        with self.assertRaises(ProfileError):
            self.mgr.save_signin_payload(b'not-an-elf' * 600, filename='np-fake-signin-ps5.elf')
        with self.assertRaises(ProfileError):
            self.mgr.save_signin_payload(self.fake_elf, filename='np-fake-signin-ps4.elf')
        saved = self.mgr.save_signin_payload(self.fake_elf, filename='np-fake-signin-ps5.elf')
        self.assertTrue(saved['payload']['available'])

    def test_full_activate_backup_signin_and_undo_flow(self):
        # Initially not activated
        before = self.mgr.inspect('192.168.1.50')
        self.assertEqual(before['readiness']['kind'], 'not_activated')
        with self.assertRaises(ProfileError):
            self.mgr.fake_signin('192.168.1.50')

        # Step 1: Offline activate
        act = self.mgr.activate('192.168.1.50', 1)
        self.assertEqual(act['id_b64'], 'iHdmVUQzIhE=')
        self.assertEqual(act['profile']['readiness']['kind'], 'ready')

        # Step 2: Fetch np-fake-signin-ps5.elf
        fetched = self.mgr.fetch_signin_payload()
        self.assertTrue(fetched['payload']['available'])
        self.assertEqual(fetched['payload']['source'], 'github')

        # Backup failure MUST abort before sending ELF
        self.usbnet.backup_fail = True
        with self.assertRaises(ProfileError):
            self.mgr.fake_signin('192.168.1.50')
        self.assertEqual(self.sent_elfs, [])
        self.usbnet.backup_fail = False

        # Step 3: Successful backup -> send ELF -> readback verified
        res = self.mgr.fake_signin('192.168.1.50')
        self.assertTrue(res['verified'])
        self.assertEqual(len(self.sent_elfs), 1)
        self.assertEqual(res['profile']['readiness']['kind'], 'signed_in')
        self.assertEqual(res['profile']['undo'], 'restore')

        # Step 4: Undo restores pre-signin state
        undone = self.mgr.undo_signin('192.168.1.50')
        self.assertEqual(undone['written'], 14)
        self.assertEqual(undone['profile']['readiness']['kind'], 'ready')
        self.assertEqual(undone['profile']['undo'], 'none')

    def test_native_usbnet_signin_with_extracted_auth_dat(self):
        with tempfile.TemporaryDirectory() as tmp:
            usbnet = FakeUsbnet(features=('apps', 'rp_pin', 'profile', 'np_signin'))
            sent = []
            pm = ProfileManager(usbnet, Path(tmp), lambda ip: ip,
                                elf_sender=lambda ip, data: sent.append(data), sleep=lambda _: None)
            pm.activate('192.0.2.50', 1)

            # Build a synthetic ELF carrying a valid 1200-byte auth.dat block
            auth_blob = bytearray(NP_AUTH_DAT_LEN)
            auth_blob[0] = 0x01
            auth_blob[0x44:0x44 + len(NP_AUTH_DAT_MARKER)] = NP_AUTH_DAT_MARKER
            elf = b'\x7fELF' + (b'\x00' * 128) + bytes(auth_blob) + (b'\x00' * 4096)
            self.assertEqual(extract_auth_dat(elf), bytes(auth_blob))
            self.assertIsNone(extract_auth_dat(b'\x7fELF' + b'\x00' * 4096))

            pm.save_signin_payload(elf, 'np-fake-signin-ps5.elf')
            res = pm.fake_signin('192.0.2.50', region='JP')
            self.assertTrue(res['verified'])
            self.assertEqual(res['method'], 'usbnet')
            self.assertEqual(res['country'], 'jp')
            self.assertTrue(res['auth_written'])
            self.assertEqual(sent, [])                 # elfldr NOT used when native np_signin is present
            self.assertEqual(usbnet.backup_calls, 1)
            self.assertEqual(usbnet.signin_bodies, [bytes(auth_blob)])
            self.assertEqual(usbnet.signin_queries[-1].get('region'), 'jp')
            with self.assertRaises(ProfileError):
                pm.fake_signin('192.0.2.50', region='bad!')

            # Also works without any ELF on disk (uses native path without auth_dat body)
            pm.payload_path.unlink()
            res2 = pm.fake_signin('192.0.2.50')
            self.assertTrue(res2['verified'])
            self.assertEqual(res2['payload'], 'builtin')
            self.assertFalse(res2['auth_written'])
            self.assertIsNone(usbnet.signin_bodies[-1])


if __name__ == '__main__':
    unittest.main()
