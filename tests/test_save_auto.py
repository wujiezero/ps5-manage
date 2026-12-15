import datetime
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'server'))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from save_auto import DEFAULT_AUTO, SaveAutoBackup, normalize_auto_config, probe_running_game
from saves_manager import SaveError, SavesManager
from test_saves_manager import (FakeFtpConn, FakeNasClient, FakeNasStore, FakeTitles,
                               FakeUsbnet, wait_job)


def local_ts(year, month, day, hour, minute=0, second=0):
    return datetime.datetime(year, month, day, hour, minute, second).timestamp()


class ProbeScript:
    def __init__(self, *results):
        self.results = list(results)
        self.calls = []

    def __call__(self, host):
        self.calls.append(host)
        if len(self.results) > 1:
            return self.results.pop(0)
        return self.results[0] if self.results else {'ok': False, 'state': '', 'title_id': ''}


class FakeHwUsbnet:
    def __init__(self, hw=None, fail=False):
        self.hw = hw if hw is not None else {}
        self.fail = fail
        self.calls = []

    def require(self, host, feature):
        if self.fail:
            raise RuntimeError('unreachable')
        return {'features': [feature]}

    def request(self, host, method, path, query=None, timeout=None):
        self.calls.append((method, path))
        if self.fail:
            raise RuntimeError('unreachable')
        return self.hw


class SaveAutoBackupTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.ftp_fs = {
            '/': None,
            '/user': None,
            '/user/home': None,
            '/user/home/10000000': None,
            '/user/home/10000000/savedata_prospero': None,
            '/user/home/10000000/savedata_prospero/PPSA01342': None,
            '/user/home/10000000/savedata_prospero/PPSA01342/sdimg_000': b'PS5-SAVE-DATA-1234',
            '/user/home/10000000/savedata_prospero/PPSA01342/meta': None,
            '/user/home/10000000/savedata_prospero/PPSA01342/meta/info.bin': b'META',
            '/user/home/10000000/savedata': None,
            '/user/home/10000000/savedata/CUSA00900': None,
            '/user/home/10000000/savedata/CUSA00900/savedata.bin': b'PS4-SAVE-DATA',
        }
        self.nas_fs = {'/': None}
        self.nas_store = FakeNasStore([
            {'id': 'nas-rw', 'name': '家庭群晖', 'writable': True},
        ])
        self.usbnet = FakeUsbnet(saves=[
            {'path': '/user/home/10000000/savedata_prospero/PPSA01342', 'size': 22, 'mtime': 1700000000},
            {'path': '/user/home/10000000/savedata/CUSA00900', 'size': 13, 'mtime': 1700000000},
        ])
        self.mgr = SavesManager(
            self.usbnet, self.nas_store, Path(self.tmp.name),
            titles=FakeTitles(),
            client_factory=lambda cfg: FakeNasClient(self.nas_fs),
            ftp_connector=lambda host, ports, timeout=10: (FakeFtpConn(self.ftp_fs), 2120),
        )
        self.state_path = Path(self.tmp.name) / 'saves-auto.json'

    def enable_auto(self, keep=5, **overrides):
        auto = {
            'enabled': True, 'on_game_close': True, 'schedule': 'off',
            'time': '04:00', 'interval_hours': 6, **overrides,
        }
        self.mgr.save_config('nas-rw', '/saves-bak', 'by_game', keep, auto=auto)
        return auto

    def make_scheduler(self, probe, clock=lambda: 1000.0, grace=0.0, retry=300.0):
        return SaveAutoBackup(
            self.mgr,
            host_provider=lambda: '192.168.1.50',
            probe=probe,
            state_path=self.state_path,
            clock=clock,
            close_grace=grace,
            retry_delay=retry,
        )

    def test_auto_config_defaults_validation_and_backwards_compatible_save(self):
        self.assertEqual(self.mgr.get_config()['auto'], DEFAULT_AUTO)
        self.assertEqual(normalize_auto_config({'time': '4:05'})['time'], '04:05')
        with self.assertRaises(ValueError):
            normalize_auto_config({'schedule': 'weekly'})
        with self.assertRaises(ValueError):
            normalize_auto_config({'schedule': 'daily', 'time': '25:00'})
        with self.assertRaises(ValueError):
            normalize_auto_config({'schedule': 'interval', 'interval_hours': 0})
        with self.assertRaises(ValueError):
            normalize_auto_config({'schedule': 'interval', 'interval_hours': 1.5})
        with self.assertRaises(SaveError):
            self.mgr.save_config('', auto={'enabled': True, 'on_game_close': True})
        with self.assertRaises(SaveError):
            self.mgr.save_config('nas-rw', auto={
                'enabled': True, 'on_game_close': False, 'schedule': 'off'})

        saved = self.mgr.save_config('nas-rw', '/saves-bak', 'by_game', 4, auto={
            'enabled': True, 'on_game_close': True, 'schedule': 'daily',
            'time': '4:05', 'interval_hours': 12,
        })
        self.assertEqual(saved['auto'], {
            'enabled': True, 'on_game_close': True, 'schedule': 'daily',
            'time': '04:05', 'interval_hours': 12,
        })
        # Old callers that do not send auto keep the saved automatic settings.
        updated = self.mgr.save_config('nas-rw', '/saves-bak', 'by_user', 3)
        self.assertEqual(updated['layout'], 'by_user')
        self.assertEqual(updated['auto']['schedule'], 'daily')
        self.assertEqual(updated['auto']['time'], '04:05')
        # Partial auto updates merge with the existing block.
        merged = self.mgr.save_config('nas-rw', '/saves-bak', 'by_user', 3,
                                      auto={'schedule': 'interval'})
        self.assertTrue(merged['auto']['enabled'])
        self.assertEqual(merged['auto']['schedule'], 'interval')
        self.assertEqual(merged['auto']['interval_hours'], 12)

    def test_game_close_backs_up_only_that_title_and_honours_keep(self):
        self.nas_fs['/saves-bak'] = None
        self.nas_fs['/saves-bak/PPSA01342'] = None
        self.nas_fs['/saves-bak/PPSA01342/PPSA01342_10000000_20240101-000001.zip'] = b'old1'
        self.nas_fs['/saves-bak/PPSA01342/PPSA01342_10000000_20240102-000001.zip'] = b'old2'
        self.enable_auto(keep=2, on_game_close=True, schedule='off')
        probes = ProbeScript(
            {'ok': True, 'state': 'on', 'title_id': 'PPSA01342', 'source': 'usbnet'},
            {'ok': True, 'state': 'on', 'title_id': 'PPSA01342', 'source': 'usbnet'},
            {'ok': True, 'state': 'on', 'title_id': '', 'source': 'usbnet'},
        )
        auto = self.make_scheduler(probes)
        first = auto.tick(1000.0)
        self.assertEqual(first['game_running'], 'PPSA01342')
        self.assertIsNone(first['last'])
        self.assertEqual(self.mgr.snapshot(), [])
        auto.tick(1015.0)
        self.assertEqual(self.mgr.snapshot(), [])

        closed = auto.tick(1030.0)
        jobs = self.mgr.snapshot()
        self.assertEqual(len(jobs), 1)
        job = jobs[0]
        self.assertEqual(job['trigger'], 'auto')
        self.assertEqual(job['reason'], 'game_close')
        self.assertEqual(job['total'], 1)
        self.assertIn('游戏退出', job['name'])
        self.assertIn('PPSA01342', job['name'])
        self.assertEqual(closed['pending'], 0)
        self.assertEqual(closed['last']['state'], 'queued')
        self.assertEqual(closed['last']['title_id'], 'PPSA01342')

        done = wait_job(self.mgr, job['id'])
        self.assertEqual(done['state'], 'done')
        self.assertEqual(done['done'], 1)
        target = done['results'][0]['target']
        self.assertTrue(target.startswith('/saves-bak/PPSA01342/'))
        # Only the exited game was backed up; CUSA00900 was not touched.
        self.assertFalse(any('CUSA00900' in path for path in self.nas_fs))
        # keep=2 keeps the newest two regular versions and prunes the oldest.
        self.assertNotIn('/saves-bak/PPSA01342/PPSA01342_10000000_20240101-000001.zip', self.nas_fs)
        self.assertIn('/saves-bak/PPSA01342/PPSA01342_10000000_20240102-000001.zip', self.nas_fs)
        self.assertIn(target, self.nas_fs)

        status = auto.tick(1045.0)
        self.assertEqual(len(self.mgr.snapshot()), 1)
        self.assertEqual(status['last']['job_state'], 'done')

    def test_game_close_waits_for_console_on_and_survives_service_restart(self):
        self.enable_auto(on_game_close=True, schedule='off')
        probes = ProbeScript(
            {'ok': True, 'state': 'on', 'title_id': 'PPSA01342'},
            {'ok': True, 'state': 'standby', 'title_id': ''},
        )
        auto = self.make_scheduler(probes)
        auto.tick(1000.0)
        rest = auto.tick(1015.0)
        self.assertEqual(rest['host_state'], 'standby')
        self.assertEqual(rest['pending'], 0)
        self.assertEqual(self.mgr.snapshot(), [])

        # Service restarts while the console is off; the persisted running
        # title is noticed as closed on the first successful idle probe.
        restarted = self.make_scheduler(ProbeScript({'ok': False, 'state': '', 'title_id': ''}))
        off = restarted.tick(2000.0)
        self.assertEqual(off['pending'], 0)
        self.assertEqual(self.mgr.snapshot(), [])
        restarted.probe = ProbeScript({'ok': True, 'state': 'on', 'title_id': ''})
        closed = restarted.tick(2015.0)
        jobs = self.mgr.snapshot()
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0]['reason'], 'game_close')
        self.assertEqual(closed['last']['title_id'], 'PPSA01342')
        self.assertEqual(wait_job(self.mgr, jobs[0]['id'])['state'], 'done')

    def test_unreachable_probe_is_not_treated_as_game_exit(self):
        self.enable_auto(on_game_close=True, schedule='off')
        probes = ProbeScript(
            {'ok': True, 'state': 'on', 'title_id': 'PPSA01342'},
            {'ok': False, 'state': '', 'title_id': ''},
            {'ok': True, 'state': 'on', 'title_id': 'PPSA01342'},
        )
        auto = self.make_scheduler(probes)
        auto.tick(1000.0)
        auto.tick(1015.0)
        auto.tick(1030.0)
        self.assertEqual(self.mgr.snapshot(), [])
        status = auto.status(1030.0)
        self.assertEqual(status['game_running'], 'PPSA01342')

    def test_daily_schedule_catches_up_when_console_comes_online(self):
        self.enable_auto(on_game_close=False, schedule='daily', time='04:00')
        probe = {'ok': True, 'state': 'on', 'title_id': ''}
        auto = self.make_scheduler(lambda host: probe)
        t0 = local_ts(2026, 1, 1, 3, 0)
        res = auto.tick(t0)
        self.assertIsNone(res['last'])
        self.assertEqual(self.mgr.snapshot(), [])
        self.assertEqual(res['next_run'], local_ts(2026, 1, 1, 4, 0))

        probe = {'ok': False, 'state': '', 'title_id': ''}
        res = auto.tick(local_ts(2026, 1, 1, 4, 1))
        self.assertEqual(self.mgr.snapshot(), [])
        self.assertTrue(res['next_run_due'])

        probe = {'ok': True, 'state': 'on', 'title_id': ''}
        res = auto.tick(local_ts(2026, 1, 1, 4, 20))
        jobs = self.mgr.snapshot()
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0]['reason'], 'schedule')
        self.assertEqual(jobs[0]['total'], 2)
        self.assertIn('定时', jobs[0]['name'])
        self.assertEqual(wait_job(self.mgr, jobs[0]['id'])['state'], 'done')
        self.assertEqual(res['last']['state'], 'queued')
        self.assertEqual(res['next_run'], local_ts(2026, 1, 2, 4, 0))

        # Same day later: no duplicate run.
        auto.tick(local_ts(2026, 1, 1, 5, 0))
        self.assertEqual(len(self.mgr.snapshot()), 1)
        # Next day at 04:00 runs again.
        auto.tick(local_ts(2026, 1, 2, 4, 0))
        self.assertEqual(len(self.mgr.snapshot()), 2)
        self.assertEqual(wait_job(self.mgr, self.mgr.snapshot()[0]['id'])['state'], 'done')

    def test_interval_schedule_repeats_and_waits_while_game_runs(self):
        self.enable_auto(on_game_close=True, schedule='interval', interval_hours=2)
        probe = {'ok': True, 'state': 'on', 'title_id': ''}
        auto = self.make_scheduler(lambda host: probe)
        t0 = local_ts(2026, 1, 1, 0, 0)
        res = auto.tick(t0)
        self.assertEqual(self.mgr.snapshot(), [])
        self.assertEqual(res['next_run'], t0 + 7200)
        auto.tick(t0 + 3600)
        self.assertEqual(self.mgr.snapshot(), [])

        # A game starts before the due time and is still running at +2h.
        probe = {'ok': True, 'state': 'on', 'title_id': 'PPSA01342'}
        auto.tick(t0 + 7000)
        auto.tick(t0 + 7200)
        self.assertEqual(self.mgr.snapshot(), [])
        # The game exits; the schedule covers all saves and clears the
        # duplicate game-close pending entry.
        probe = {'ok': True, 'state': 'on', 'title_id': ''}
        res = auto.tick(t0 + 7300)
        jobs = self.mgr.snapshot()
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0]['reason'], 'schedule')
        self.assertEqual(jobs[0]['total'], 2)
        self.assertEqual(res['pending'], 0)
        self.assertEqual(wait_job(self.mgr, jobs[0]['id'])['state'], 'done')
        self.assertEqual(res['next_run'], t0 + 7300 + 7200)
        auto.tick(t0 + 7300 + 60)
        self.assertEqual(len(self.mgr.snapshot()), 1)
        auto.tick(t0 + 7300 + 7200)
        self.assertEqual(len(self.mgr.snapshot()), 2)
        done = wait_job(self.mgr, self.mgr.snapshot()[0]['id'])
        self.assertEqual(done['reason'], 'schedule')

    def test_game_close_without_saves_is_skipped_and_busy_host_defers(self):
        self.enable_auto(on_game_close=True, schedule='off')
        probes = ProbeScript(
            {'ok': True, 'state': 'on', 'title_id': 'PPSA99999'},
            {'ok': True, 'state': 'on', 'title_id': ''},
        )
        auto = self.make_scheduler(probes)
        auto.tick(1000.0)
        res = auto.tick(1030.0)
        self.assertEqual(self.mgr.snapshot(), [])
        self.assertEqual(res['last']['state'], 'skipped')
        self.assertEqual(res['last']['title_id'], 'PPSA99999')

        # An active job for the console defers a pending exit backup.
        probes = ProbeScript(
            {'ok': True, 'state': 'on', 'title_id': 'PPSA01342'},
            {'ok': True, 'state': 'on', 'title_id': ''},
        )
        auto.probe = probes
        auto.tick(2000.0)
        original_busy = self.mgr.busy_for_host
        self.mgr.busy_for_host = lambda host: True
        try:
            waiting = auto.tick(2030.0)
            self.assertEqual(self.mgr.snapshot(), [])
            self.assertEqual(waiting['pending'], 1)
        finally:
            self.mgr.busy_for_host = original_busy
        auto.probe = ProbeScript({'ok': True, 'state': 'on', 'title_id': ''})
        done = auto.tick(2045.0)
        jobs = self.mgr.snapshot()
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0]['reason'], 'game_close')
        self.assertEqual(done['pending'], 0)
        self.assertEqual(wait_job(self.mgr, jobs[0]['id'])['state'], 'done')

    def test_disabling_auto_clears_tracking_and_status(self):
        self.enable_auto(on_game_close=True, schedule='daily', time='04:00')
        probe = {'ok': True, 'state': 'on', 'title_id': 'PPSA01342'}
        auto = self.make_scheduler(lambda host: probe)
        auto.tick(local_ts(2026, 1, 1, 3, 0))
        self.assertTrue(auto.status(local_ts(2026, 1, 1, 3, 0))['enabled'])
        self.mgr.save_config('nas-rw', '/saves-bak', 'by_game', 5,
                             auto={'enabled': False, 'schedule': 'daily', 'time': '04:00'})
        auto.config_changed(local_ts(2026, 1, 1, 3, 30))
        status = auto.status(local_ts(2026, 1, 1, 3, 30))
        self.assertFalse(status['enabled'])
        self.assertIsNone(status['next_run'])
        auto.probe = ProbeScript({'ok': True, 'state': 'on', 'title_id': ''})
        auto.tick(local_ts(2026, 1, 1, 4, 0))
        self.assertEqual(self.mgr.snapshot(), [])

    def test_probe_running_game_sources_and_offline(self):
        host = '192.168.1.50'
        ddp_on = lambda targets, timeout=1.0: {targets[0]: {'state': 'on', 'running_app_id': 'PPSA01342'}}
        res = probe_running_game(FakeHwUsbnet({}), host, ddp=ddp_on)
        self.assertEqual((res['ok'], res['state'], res['title_id']), (True, 'on', 'PPSA01342'))

        ddp_idle = lambda targets, timeout=1.0: {targets[0]: {'state': 'on', 'running_app_id': ''}}
        res = probe_running_game(
            FakeHwUsbnet({'game': {'title_id': 'CUSA00900'}}), host, ddp=ddp_idle)
        self.assertEqual((res['ok'], res['state'], res['title_id']), (True, 'on', 'CUSA00900'))

        calls = []
        usbnet = FakeHwUsbnet({})
        usbnet.request = lambda *args, **kwargs: calls.append(args) or {}
        res = probe_running_game(
            usbnet, host, ddp=lambda targets, timeout=1.0: {targets[0]: {'state': 'standby'}})
        self.assertEqual((res['ok'], res['state'], res['title_id']), (True, 'standby', ''))
        self.assertEqual(calls, [])

        res = probe_running_game(FakeHwUsbnet({'game': {'title_id': 'PPSA01342'}}), host,
                                 ddp=lambda targets, timeout=1.0: {})
        self.assertEqual((res['ok'], res['state'], res['title_id']), (True, 'on', 'PPSA01342'))
        res = probe_running_game(None, host, ddp=lambda targets, timeout=1.0: {})
        self.assertFalse(res['ok'])
        res = probe_running_game(FakeHwUsbnet(fail=True), host, ddp=lambda targets, timeout=1.0: {})
        self.assertFalse(res['ok'])


if __name__ == '__main__':
    unittest.main()
