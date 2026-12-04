"""What a package says it is, and what a refused install means (ported from ps5upload)."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'server'))

import pkg_ref

CID = 'EP1004-PPSA38500_00-GRANDTHEFTAUTO00'


def put_container(blob, at, content_id=CID, content_type=0x20, flags=0x02020000, entries=33):
    blob[at:at + 4] = b'\x7fCNT'
    blob[at + 0x10:at + 0x14] = entries.to_bytes(4, 'big')
    raw = content_id.encode()[:36]
    blob[at + 0x40:at + 0x40 + len(raw)] = raw
    blob[at + 0x74:at + 0x78] = content_type.to_bytes(4, 'big')
    blob[at + 0x78:at + 0x7c] = flags.to_bytes(4, 'big')


def fih_package(container_at=0x2000, size=0x2100, signed=0, **container):
    blob = bytearray(size)
    blob[0:4] = b'\x7fFIH'
    blob[pkg_ref.FIH_SIGNED_AT] = signed
    blob[0x58:0x60] = container_at.to_bytes(8, 'little')
    put_container(blob, container_at, **container)
    return bytes(blob)


def lih_package(container_at=0x800, size=0x900, virtual_container_at=0x3356120000, **container):
    """A patch: its inner FIH points into the patched whole package, not into this file."""
    blob = bytearray(size)
    blob[0:4] = b'\x7fLIH'
    blob[0x20:0x28] = (0x100).to_bytes(8, 'little')
    blob[0x30:0x38] = container_at.to_bytes(8, 'little')
    inner = 0x100
    blob[inner:inner + 4] = b'\x7fFIH'
    blob[inner + 0x58:inner + 0x60] = virtual_container_at.to_bytes(8, 'little')
    put_container(blob, container_at, **container)
    return bytes(blob)


def reader(blob):
    return lambda offset, length: blob[offset:offset + length]


class PackageHeaderTests(unittest.TestCase):
    def test_ps5_base_game(self):
        blob = fih_package()
        ref = pkg_ref.read_ref(reader(blob), len(blob))
        self.assertEqual((ref['format'], ref['platform'], ref['kind']), ('fih', 'PS5', pkg_ref.KIND_BASE))
        self.assertEqual(ref['content_id'], CID)
        self.assertEqual(ref['title_id'], 'PPSA38500')
        self.assertEqual(ref['entry_count'], 33)
        self.assertTrue(ref['signed'], 'byte 5 = 0 marks the debug image a fake package needs')

    def test_retail_signature_is_reported(self):
        ref = pkg_ref.read_ref(reader(fih_package(signed=0x80)))
        self.assertFalse(ref['signed'])

    def test_the_patch_bit_marks_an_update(self):
        """0x40000000 is what ps5upload calls the later-update bit."""
        ref = pkg_ref.read_ref(reader(fih_package(flags=0x4A420000)))
        self.assertEqual(ref['kind'], pkg_ref.KIND_PATCH)
        self.assertTrue(pkg_ref.needs_base(ref))
        self.assertEqual(pkg_ref.kind_label(ref), '更新补丁')

    def test_add_on_content_by_type(self):
        ref = pkg_ref.read_ref(reader(fih_package(content_type=0x21, flags=0x02000000)))
        self.assertEqual(ref['kind'], pkg_ref.KIND_DLC)

    def test_lih_uses_its_own_container_offset(self):
        """The FIH inside a patch points at the patched 200 GB image: reading it would fail."""
        blob = lih_package(flags=0x4A420000)
        ref = pkg_ref.read_ref(reader(blob), len(blob))
        self.assertEqual(ref['format'], 'lih')
        self.assertEqual(ref['kind'], pkg_ref.KIND_PATCH)
        self.assertEqual(ref['title_id'], 'PPSA38500')
        self.assertTrue(ref['signed'])

    def test_lih_with_its_inner_fih_missing_still_describes_the_package(self):
        blob = bytearray(lih_package(flags=0x4A420000))
        blob[0x100:0x104] = b'XXXX'
        ref = pkg_ref.read_ref(reader(bytes(blob)), len(blob))
        self.assertIsNone(ref['signed'])
        self.assertEqual(ref['kind'], pkg_ref.KIND_PATCH)

    def test_ps4_container_is_not_classified_by_ps5_fields(self):
        blob = bytearray(0x100)
        put_container(blob, 0, content_id='CUSA00001', content_type=0x1A, flags=0)
        ref = pkg_ref.read_ref(reader(bytes(blob)), len(blob))
        self.assertEqual((ref['format'], ref['platform']), ('cnt', 'PS4'))
        self.assertEqual(ref['kind'], pkg_ref.KIND_UNKNOWN)

    def test_an_appledouble_companion_is_refused_by_name(self):
        blob = b'\x00\x05\x16\x07' + bytes(0x100)
        with self.assertRaisesRegex(pkg_ref.PkgError, '伴生'):
            pkg_ref.read_ref(reader(blob), len(blob))

    def test_short_and_truncated_inputs(self):
        for blob in (b'', b'\x7fFI', b'\x7fFIH' + bytes(0x20), b'\x7fCNT' + bytes(0x20)):
            with self.subTest(size=len(blob)), self.assertRaises(pkg_ref.PkgError):
                pkg_ref.read_ref(reader(blob), len(blob))

    def test_a_container_past_the_end_is_refused(self):
        blob = fih_package(container_at=0x2000, size=0x2100)
        with self.assertRaisesRegex(pkg_ref.PkgError, '超出'):
            pkg_ref.read_ref(reader(blob), len(blob) - 0x100)

    def test_a_title_that_is_not_a_content_id_has_none(self):
        blob = fih_package(content_id='not-a-content-id')
        ref = pkg_ref.read_ref(reader(blob), len(blob))
        self.assertEqual(ref['title_id'], '')
        self.assertFalse(pkg_ref.needs_base(ref))


class BaseGameTests(unittest.TestCase):
    PATCH = {'kind': pkg_ref.KIND_PATCH, 'title_id': 'PPSA38500'}

    def test_a_patch_needs_its_base(self):
        self.assertTrue(pkg_ref.needs_base(self.PATCH))
        self.assertFalse(pkg_ref.needs_base({'kind': pkg_ref.KIND_BASE, 'title_id': 'PPSA38500'}))

    def test_missing_base_is_reported_from_the_title_list(self):
        self.assertTrue(pkg_ref.base_missing(self.PATCH, [{'title': 'CUSA00001'}]))
        self.assertFalse(pkg_ref.base_missing(self.PATCH, [{'title': 'PPSA38500', 'name': 'game'}]))

    def test_an_unreadable_title_list_refuses_nothing(self):
        """'could not read' is not 'nothing is installed'."""
        self.assertFalse(pkg_ref.base_missing(self.PATCH, None))

    def test_an_empty_title_list_is_taken_at_face_value(self):
        """base_missing answers for the list it is given; the caller decides what [] means."""
        self.assertTrue(pkg_ref.base_missing(self.PATCH, []))


class SonyCodeTests(unittest.TestCase):
    def test_the_encodings_a_console_reports_are_all_read(self):
        for text in ('0x80B21165', '0X80B21165', '80B21165', str(0x80B21165), 0x80B21165):
            with self.subTest(text=text):
                self.assertEqual(pkg_ref.parse_code(text), 0x80B21165)

    def test_a_non_code_is_not_a_code(self):
        for text in ('', None, 'install_refused', '0xZZ'):
            with self.subTest(text=text):
                self.assertIsNone(pkg_ref.parse_code(text))
                self.assertEqual(pkg_ref.refusal_text(text), '')

    def test_installer_codes_say_what_to_do(self):
        self.assertIn('先安装本体', pkg_ref.refusal_text('0x80a30004'))
        self.assertIn('版本', pkg_ref.refusal_text('0x80a30011'))
        self.assertIn('另一个游戏', pkg_ref.refusal_text('0x80a3000f'))
        self.assertIn('固件', pkg_ref.refusal_text('0x80a3000d'))

    def test_pipeline_codes_name_the_route(self):
        text = pkg_ref.refusal_text('0x80b2116f')
        self.assertIn('补丁而拒收', text)
        self.assertIn('0x80B2116F', text)

    def test_an_unknown_code_still_says_which_half_refused(self):
        text = pkg_ref.refusal_text('0x80b21165')
        self.assertIn('0x80B21165', text)
        self.assertIn('下载/安装管线', text)
        self.assertIn('没有公开含义', text)
        self.assertNotIn('本体', text, 'an unknown code must not be guessed at')


if __name__ == '__main__':
    unittest.main()
