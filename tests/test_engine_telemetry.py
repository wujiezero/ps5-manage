"""Optional ps5upload-engine readings used when usbnet cannot provide them."""
import io
import json
import sys
import unittest
import urllib.error
import urllib.parse
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'server'))
from engine_telemetry import EngineTelemetry, parse_vm_stats  # noqa: E402

VM_LINE = ('<118>[SceShellCore] VM Stats: RSS 956.2 0.0, kernel 434.9 0.0, '
           'wire count 510.4 0.0, swap out 348.1, '
           'page table CPU 4625/8192 GPU 131/8192')

TEMPS = {'cpu_freq_mhz': 800, 'cpu_usage_pct': -1, 'fan_duty_pct': 13,
         'cpu_core_mhz': [3200, 3200, 3200, 3200, 800, 800, 800, 800],
         'cpu_core_mhz_max': 3200}
INFO = {'ncpu': 16, 'physmem': 16 * (1 << 30)}
SYSLOG = {'text': 'noise\n' + VM_LINE + '\nnoise\n'}


class FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class FakeOpener:
    def __init__(self, responses):
        self.responses = responses
        self.calls = []

    def open(self, request, timeout=None):
        path = urllib.parse.urlsplit(request.full_url).path
        self.calls.append(path)
        if path not in self.responses:
            raise urllib.error.URLError('engine not installed')
        value = self.responses[path]
        return FakeResponse(json.dumps(value).encode())


def blank_cpu():
    return {'freq_ghz': None, 'cores': None, 'load_pct': None, 'fan_pct': None}


def blank_memory():
    return {'used_bytes': None, 'total_bytes': None, 'swap_bytes': None,
            'wired_bytes': None, 'used_pct': None, 'note': ''}


class VmStatsTests(unittest.TestCase):
    def test_parses_the_last_page_table_line_and_related_counters(self):
        stats = parse_vm_stats('noise\n' + VM_LINE + '\nmore\n')
        self.assertEqual(stats['used_bytes'], (4625 + 131) * (1 << 20))
        self.assertEqual(stats['total_bytes'], 16 * (1 << 30))
        self.assertEqual(stats['swap_bytes'], int(348.1 * (1 << 20)))
        self.assertEqual(stats['wired_bytes'], int(510.4 * (1 << 20)))

    def test_rejects_missing_or_impossible_values(self):
        self.assertIsNone(parse_vm_stats(''))
        self.assertIsNone(parse_vm_stats('no VM stats here'))
        self.assertIsNone(parse_vm_stats('page table CPU 9000/8192 GPU 131/8192'))


class EngineTelemetryTests(unittest.TestCase):
    def make(self, responses):
        opener = FakeOpener(responses)
        return EngineTelemetry(opener=opener.open, ttl=0, clock=lambda: 100.0), opener

    def test_fills_missing_cpu_and_memory_without_overwriting_usbnet(self):
        engine, opener = self.make({
            '/api/ps5/hw/temps': TEMPS,
            '/api/ps5/hw/info': INFO,
            '/api/ps5/syslog/tail': SYSLOG,
        })
        cpu, memory = blank_cpu(), blank_memory()
        self.assertTrue(engine.supplement('192.0.2.10', cpu, memory))
        self.assertEqual(cpu['freq_ghz'], 3.2)
        self.assertEqual(cpu['cores'], 16)
        self.assertEqual(cpu['fan_pct'], 13.0)
        self.assertEqual(memory['total_bytes'], 16 * (1 << 30))
        self.assertEqual(memory['used_bytes'], (4625 + 131) * (1 << 20))
        self.assertAlmostEqual(memory['used_pct'], 29.0, places=1)
        self.assertIn('页面表', memory['note'])

        # usbnet's own values are authoritative; the engine only fills blanks.
        cpu, memory = blank_cpu(), blank_memory()
        cpu.update(freq_ghz=3.5, cores=8, load_pct=20.0, fan_pct=30.0)
        memory.update(total_bytes=1, used_bytes=1, swap_bytes=1, wired_bytes=1, note='usbnet')
        engine.supplement('192.0.2.10', cpu, memory)
        self.assertEqual((cpu['freq_ghz'], cpu['cores'], cpu['load_pct'], cpu['fan_pct']),
                         (3.5, 8, 20.0, 30.0))
        self.assertEqual(memory['note'], 'usbnet')

    def test_native_checked_fields_never_touch_the_engine(self):
        engine, opener = self.make({})
        cpu = {'freq_ghz': 3.2, 'cores': 16, 'load_pct': None, 'fan_pct': 12.8,
               'load_checked': True}
        memory = {'used_bytes': 5 << 30, 'total_bytes': 16 << 30, 'swap_bytes': 1,
                  'wired_bytes': 2, 'checked': True, 'note': 'tom-ps5-usbnet 读数'}
        self.assertFalse(engine.supplement('192.0.2.10', cpu, memory))
        self.assertEqual(opener.calls, [])
        self.assertEqual(memory['note'], 'tom-ps5-usbnet 读数')

    def test_engine_absence_is_cached_and_never_raises(self):
        engine, opener = self.make({})
        cpu, memory = blank_cpu(), blank_memory()
        self.assertFalse(engine.supplement('192.0.2.10', cpu, memory))
        self.assertEqual(opener.calls, ['/api/ps5/hw/temps'])
        self.assertFalse(engine.supplement('192.0.2.10', cpu, memory))
        self.assertEqual(len(opener.calls), 1, 'a missing engine is not probed every poll')

    def test_bad_json_is_ignored(self):
        class Broken(FakeOpener):
            def open(self, request, timeout=None):
                return FakeResponse(b'not json')
        engine = EngineTelemetry(opener=Broken({}).open, ttl=0)
        cpu, memory = blank_cpu(), blank_memory()
        self.assertFalse(engine.supplement('192.0.2.10', cpu, memory))
        self.assertIsNone(cpu['freq_ghz'])


if __name__ == '__main__':
    unittest.main()
