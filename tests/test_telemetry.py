"""Tests for Overview PS5 hardware, storage and current game telemetry."""
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'server'))
from telemetry import ConsoleTelemetry  # noqa: E402
from usbnet import UsbnetError  # noqa: E402

PNG_1X1 = (
    b'\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01'
    b'\x08\x06\x00\x00\x00\x1f\x15c4\x00\x00\x00\rIDATx\x9cc````\x00\x00\x00\x05'
    b'\x00\x01\xa5\xf6E@\x00\x00\x00\x00IEND\xaeB`\x82'
)


class FakeUsbnet:
    def __init__(self, responses=None, fail=False):
        self.responses = responses or {}
        self.fail = fail
        self.calls = []

    def require(self, ip, feature):
        if self.fail:
            raise UsbnetError('unreachable', code='unreachable')
        return {'features': [feature]}

    def request(self, ip, method, path, query=None, form=None, timeout=None, raw=False, limit=1 << 20):
        self.calls.append((method, path))
        if self.fail:
            raise UsbnetError('unreachable', code='unreachable')
        return self.responses.get(path, {})


class TelemetryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_aggregates_usbnet_telemetry_titles_and_caches_cover(self):
        usbnet = FakeUsbnet({
            '/mgmt/hw': {
                'cpu': {'freq_mhz': 3200, 'logical_cores': 16, 'temp_c': 78.0,
                        'soc_temp_c': 77.0, 'power_w': 214.2, 'load_pct': 16, 'fan_pct': 23},
                'memory': {'used_mb': 10752, 'total_gb': 16.0, 'direct_memory_gb': 12.3,
                           'swap_mb': 3.6, 'wired_mb': 766},
                'game': {'title_id': 'PPSA26344', 'developer': 'Sucker Punch Productions',
                         'genre': '动作冒险 / 开放世界', 'fps': 40, 'description': '北海道动作冒险续作'},
            },
            '/fs/volumes': {
                'volumes': [
                    {'path': '/data', 'used_bytes': 117 << 30, 'total_bytes': 628 << 30},
                    {'path': '/mnt/ext0', 'used_bytes': 915 << 30, 'total_bytes': 954 << 30},
                ]
            },
        })
        files = SimpleNamespace(
            host='192.0.2.10',
            read_bytes=lambda p, limit=0: PNG_1X1 if p.endswith('PPSA26344.png') else (_ for _ in ()).throw(FileNotFoundError()),
            volumes=lambda: {'volumes': []},
        )
        titles = SimpleNamespace(entry=lambda tid: {'zh': '羊蹄山之魂', 'en': 'Ghost of Yōtei', 'name': '羊蹄山之魂'} if tid == 'PPSA26344' else None)
        tel = ConsoleTelemetry(usbnet, files=files, titles=titles, data_dir=self.root, cache_ttl=0)
        res = tel.collect('192.0.2.10')
        self.assertTrue(res['usbnet_available'])
        self.assertTrue(res['has_hw'])
        self.assertEqual(res['cpu']['freq_ghz'], 3.2)
        self.assertEqual(res['cpu']['cores'], 16)
        self.assertEqual(res['cpu']['temp_c'], 78.0)
        self.assertEqual(res['cpu']['soc_temp_c'], 77.0)
        self.assertEqual(res['cpu']['power_w'], 214.2)
        self.assertEqual(res['cpu']['load_pct'], 16.0)
        self.assertEqual(res['cpu']['fan_pct'], 23.0)
        self.assertEqual(res['memory']['direct_bytes'], int(12.3 * (1 << 30)))
        self.assertEqual([v['label'] for v in res['volumes']], ['内置存储', '扩展 M.2 存储'])
        self.assertGreater(res['volumes'][1]['percent'], 90)
        self.assertEqual(res['game']['title_id'], 'PPSA26344')
        self.assertEqual(res['game']['name'], '羊蹄山之魂')
        self.assertEqual(res['game']['title_en'], 'Ghost of Yōtei')
        self.assertEqual(res['game']['fps'], 40)
        self.assertEqual(res['game']['cover_url'], '/api/ps5/telemetry/cover?title=PPSA26344')
        data, etag, ctype = tel.cover('PPSA26344')
        self.assertEqual((data, ctype), (PNG_1X1, 'image/png'))
        self.assertTrue(etag)


    def test_native_checked_flags_are_kept_for_the_optional_engine_fallback(self):
        usbnet = FakeUsbnet({'/mgmt/hw': {
            'cpu': {'freq_mhz': 3200, 'cores': 16, 'load_checked': True},
            'memory': {'total_bytes': 16 << 30, 'used_bytes': 5 << 30,
                       'swap_bytes': 1, 'wired_bytes': 2, 'source': 'page_table',
                       'checked': True},
        }, '/fs/volumes': {'volumes': []}})
        tel = ConsoleTelemetry(usbnet, data_dir=self.root, cache_ttl=0)
        res = tel.collect('192.0.2.10')
        self.assertTrue(res['cpu']['load_checked'])
        self.assertTrue(res['memory']['checked'])
        self.assertEqual(res['memory']['source'], 'page_table')
        self.assertEqual(res['cpu']['freq_ghz'], 3.2)
        self.assertEqual(res['memory']['used_pct'], 31.2)

    def test_falls_back_to_file_proxy_and_ddp_when_usbnet_unavailable(self):
        usbnet = FakeUsbnet(fail=True)
        files = SimpleNamespace(
            host='192.0.2.10',
            volumes=lambda: {'volumes': [{'path': '/mnt/usb0', 'free_bytes': 50 << 30, 'total_bytes': 64 << 30}]},
        )
        tel = ConsoleTelemetry(usbnet, files=files, data_dir=self.root, cache_ttl=0)
        res = tel.collect('192.0.2.10', power_info={'state': 'on', 'name': 'LivingRoom',
                                                    'firmware': '9.60', 'running_app': 'ASTRO BOT',
                                                    'running_app_id': 'PPSA12345'})
        self.assertFalse(res['usbnet_available'])
        self.assertFalse(res['has_hw'])
        self.assertEqual(res['volumes'][0]['label'], '外置 USB 存储')
        self.assertTrue(res['game']['running'])
        self.assertEqual(res['game']['title_id'], 'PPSA12345')
        self.assertEqual(res['game']['name'], 'ASTRO BOT')
        with self.assertRaises(ValueError):
            tel.cover('../bad')

    def test_classifies_usb_extended_reports_model_and_hw_error_and_library_last(self):
        usbnet = FakeUsbnet({
            '/mgmt/hw': {'model': 'CFI-2000', 'cpu': {'temp_c': 62.0},
                         'game': {'title_id': 'PPSA26344'}},
            '/fs/volumes': {'volumes': [
                {'path': '/mnt/ext0', 'kind': 'usb-extended', 'total': 100 << 30, 'free': 20 << 30},
            ]},
        })
        library = SimpleNamespace(
            find_title=lambda tid: {'title': 'PPSA26344', 'path': '/mnt/ext0/PPSA26344'} if tid == 'PPSA26344' else None,
            icon=lambda path: (PNG_1X1, '"e"', 'image/png'),
        )
        tel = ConsoleTelemetry(usbnet, library=library, data_dir=self.root, cache_ttl=0)
        res = tel.collect('192.0.2.10')
        self.assertEqual(res['model'], 'CFI-2000')
        self.assertEqual(res['volumes'][0]['label'], 'USB 扩展存储')
        self.assertEqual(res['game']['cover_url'], '/api/ps5/telemetry/cover?title=PPSA26344')
        res_err = ConsoleTelemetry(FakeUsbnet(fail=True), data_dir=self.root, cache_ttl=0).collect('192.0.2.10')
        self.assertTrue(res_err['error'])


if __name__ == '__main__':
    unittest.main()
