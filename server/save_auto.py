"""Automatic PS5/PS4 save backups: scheduled runs and backing up after a game exits.

SavesManager owns the backup jobs and rolling NAS retention. This module watches
the console in the background and queues normal backup jobs when:

* a running game exits or switches to another game -- that title's saves for
  every local user are backed up;
* a configured daily time or interval is due -- every save on the console is
  backed up.

Only a successful probe while the console is on updates the running-game state,
so an unreachable console or a burst of rest-mode standby is never mistaken for
a game exit. The schedule anchors and the last running game are persisted in
``<data>/saves-auto.json``: a game closed across a service restart is still
backed up, and a daily time missed while the service was down runs once the
console is on. Every trigger passes the configured ``keep`` value so
``SavesManager._prune_old_backups`` keeps the newest N versions on the NAS.
"""
import copy
import datetime
import json
import logging
import re
import threading
import time
from pathlib import Path

from nas import atomic_json
from ps5 import ddp_search
from titles import extract_id

DEFAULT_AUTO = {
    'enabled': False,
    'on_game_close': True,
    'schedule': 'off',
    'time': '04:00',
    'interval_hours': 6,
}
SCHEDULES = ('off', 'daily', 'interval')
MAX_INTERVAL_HOURS = 168
POLL_INTERVAL = 15.0
CLOSE_GRACE_SECONDS = 5.0
PENDING_TTL = 24 * 3600.0
RETRY_DELAY = 300.0
MAX_PENDING = 20

_TIME = re.compile(r'^([01]?\d|2[0-3]):([0-5]\d)\Z')
_TITLE_ID = re.compile(
    r'^(?:CUSA|PPSA|PLAS|PCAS|PLJS|PCJS|PLJM|PCJM|PCKS|PLKS'
    r'|ELAS|ECAS|ELJS|ECJS|ELJM|ECJM|ELKS|ECKS)\d{5}\Z'
)


class AutoBackupError(RuntimeError):
    """An automatic backup trigger could not queue a job."""


def _flag(value, default):
    if value is None:
        return bool(default)
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        text = value.strip().lower()
        if text in ('1', 'true', 'yes', 'on'):
            return True
        if text in ('0', 'false', 'no', 'off', ''):
            return False
    raise ValueError('自动备份开关必须是布尔值')


def normalize_auto_config(raw, base=None):
    """Validate an auto-backup config block and fill defaults; raises ValueError."""
    base = {**DEFAULT_AUTO, **(base or {})}
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise ValueError('自动备份配置格式不正确')

    def pick(key):
        return raw[key] if key in raw else base.get(key, DEFAULT_AUTO[key])

    enabled = _flag(pick('enabled'), DEFAULT_AUTO['enabled'])
    on_game_close = _flag(pick('on_game_close'), DEFAULT_AUTO['on_game_close'])

    schedule = str(pick('schedule') or 'off').strip().lower()
    if schedule in ('', 'none', 'disabled'):
        schedule = 'off'
    if schedule not in SCHEDULES:
        raise ValueError('定时备份方式只能是关闭、每天或每隔若干小时')

    time_text = str(pick('time') or DEFAULT_AUTO['time']).strip()
    found = _TIME.fullmatch(time_text)
    if not found:
        raise ValueError('定时备份时间格式应为 HH:MM（例如 04:00）')
    time_text = f'{int(found.group(1)):02d}:{found.group(2)}'

    raw_interval = pick('interval_hours')
    if isinstance(raw_interval, bool):
        raise ValueError(f'定时间隔必须是 1–{MAX_INTERVAL_HOURS} 的整数小时')
    try:
        value = float(raw_interval)
    except (TypeError, ValueError) as exc:
        raise ValueError(f'定时间隔必须是 1–{MAX_INTERVAL_HOURS} 的整数小时') from exc
    if not value.is_integer():
        raise ValueError(f'定时间隔必须是 1–{MAX_INTERVAL_HOURS} 的整数小时')
    interval = int(value)
    if not 1 <= interval <= MAX_INTERVAL_HOURS:
        raise ValueError(f'定时间隔必须在 1–{MAX_INTERVAL_HOURS} 小时之间')

    return {
        'enabled': enabled,
        'on_game_close': on_game_close,
        'schedule': schedule,
        'time': time_text,
        'interval_hours': interval,
    }


def auto_signature(auto):
    """Schedule/trigger fields only; changing NAS or keep keeps the schedule anchor."""
    return json.dumps(
        {key: auto.get(key) for key in ('on_game_close', 'schedule', 'time', 'interval_hours')},
        sort_keys=True,
    )


def _title_id(raw):
    text = str(raw or '').strip()
    if not text:
        return ''
    found = extract_id(text)
    if found:
        return found
    upper = text.upper()
    return upper if _TITLE_ID.fullmatch(upper) else ''


def probe_running_game(usbnet, host, ddp=None):
    """Return ``{'ok', 'state', 'title_id', 'source'}`` for one console host.

    DDP tells on/standby/off without any payload; tom-ps5-usbnet ``/mgmt/hw``
    adds the running title when the payload is available. ``ok`` is False when
    neither source answered, so callers keep their previous state instead of
    treating an unreachable console as an idle one.
    """
    ddp_fn = ddp or ddp_search
    try:
        replies = ddp_fn([host], timeout=1.0) or {}
    except Exception:
        replies = {}
    reply = replies.get(host) if isinstance(replies, dict) else None
    reply = reply if isinstance(reply, dict) else None
    ddp_state = str((reply or {}).get('state') or '').lower()
    ddp_title = _title_id((reply or {}).get('running_app_id'))
    if reply is not None and ddp_state != 'on':
        # Standby/off/unknown: no game is running and the payload is usually
        # unreachable; skip the HTTP probe to keep polling cheap.
        return {'ok': True, 'state': ddp_state or 'unknown', 'title_id': '', 'source': 'ddp'}

    hw = None
    if usbnet is not None:
        try:
            usbnet.require(host, 'hw')
            data = usbnet.request(host, 'GET', '/mgmt/hw', timeout=3)
            if isinstance(data, dict):
                hw = data
        except Exception:
            hw = None
    hw_title = ''
    if hw is not None:
        sources = [hw.get(key) for key in ('game', 'running_game') if isinstance(hw.get(key), dict)]
        sources.append(hw)
        for source in sources:
            raw = source.get('title_id') or source.get('app_id') or source.get('id')
            found = _title_id(raw)
            if found:
                hw_title = found
                break
    if reply is not None:
        return {
            'ok': True,
            'state': 'on',
            'title_id': hw_title or ddp_title,
            'source': 'ddp+usbnet' if hw is not None else 'ddp',
        }
    if hw is not None:
        return {'ok': True, 'state': 'on', 'title_id': hw_title, 'source': 'usbnet'}
    return {'ok': False, 'state': '', 'title_id': '', 'source': ''}


def _daily_target(now, time_text):
    hour, minute = (int(part) for part in time_text.split(':'))
    local = datetime.datetime.fromtimestamp(now)
    target = local.replace(hour=hour, minute=minute, second=0, microsecond=0)
    return target.timestamp(), local.date().isoformat()


class SaveAutoBackup:
    """Background monitor that queues automatic save backups through SavesManager."""

    def __init__(self, manager, host_provider=None, probe=None, state_path=None,
                 clock=time.time, poll_interval=POLL_INTERVAL,
                 close_grace=CLOSE_GRACE_SECONDS, retry_delay=RETRY_DELAY):
        self.manager = manager
        self.host_provider = host_provider or (lambda: '')
        self.probe = probe or (lambda host: {'ok': False, 'state': '', 'title_id': ''})
        self.state_path = Path(state_path) if state_path else Path(manager.data_dir) / 'saves-auto.json'
        self.clock = clock
        self.poll_interval = float(poll_interval)
        self.close_grace = max(0.0, float(close_grace))
        self.retry_delay = max(0.0, float(retry_delay))
        self.lock = threading.RLock()
        self._tick_guard = threading.Lock()
        self.wake_event = threading.Event()
        self.stopped = threading.Event()
        self.thread = None
        self.host = ''
        self.last_probe = None
        self.state = self._load_state()

    # ---- persisted state ----
    @staticmethod
    def _default_state():
        return {
            'schema': 1,
            'config_sig': '',
            'last_running': {},
            'pending': [],
            'last_daily': '',
            'last_interval_at': 0.0,
            'schedule_since': 0.0,
            'schedule_retry_after': 0.0,
            'last': None,
        }

    @staticmethod
    def _number(value, default=0.0):
        try:
            number = float(value)
        except (TypeError, ValueError):
            return default
        return number if number >= 0 else default

    def _load_state(self):
        state = self._default_state()
        try:
            document = json.loads(self.state_path.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            return state
        if not isinstance(document, dict):
            return state
        last_running = document.get('last_running')
        if isinstance(last_running, dict):
            state['last_running'] = {
                str(host): _title_id(title)
                for host, title in last_running.items()
                if isinstance(host, str) and (isinstance(title, str) or title is None)
            }
        pending = []
        for item in document.get('pending') or []:
            if not isinstance(item, dict):
                continue
            host = str(item.get('host') or '').strip()
            title = _title_id(item.get('title_id'))
            if not host or not title:
                continue
            due = self._number(item.get('due'), 0.0)
            pending.append({
                'host': host,
                'title_id': title,
                'due': due,
                'created': self._number(item.get('created'), due),
                'reason': 'game_close',
            })
            if len(pending) >= MAX_PENDING:
                break
        state['pending'] = pending
        state['config_sig'] = str(document.get('config_sig') or '')
        state['last_daily'] = str(document.get('last_daily') or '')
        for key in ('last_interval_at', 'schedule_since', 'schedule_retry_after'):
            state[key] = self._number(document.get(key), 0.0)
        last = document.get('last')
        if isinstance(last, dict):
            state['last'] = {
                'at': self._number(last.get('at'), 0.0),
                'reason': str(last.get('reason') or ''),
                'title_id': _title_id(last.get('title_id')),
                'state': str(last.get('state') or ''),
                'error': str(last.get('error') or '')[:220],
                'job_id': str(last.get('job_id') or ''),
                'count': int(self._number(last.get('count'), 0.0)),
            }
        return state

    def _save_locked(self):
        try:
            atomic_json(self.state_path, self.state)
        except OSError as exc:
            logging.warning('saves auto: could not write state: %s', exc)

    # ---- lifecycle ----
    def start(self):
        if self.thread is not None and self.thread.is_alive():
            return
        self.stopped.clear()
        self.thread = threading.Thread(target=self._loop, name='saves-auto', daemon=True)
        self.thread.start()

    def stop(self):
        self.stopped.set()
        self.wake_event.set()
        thread = self.thread
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=2.0)
        self.thread = None

    def wake(self):
        self.wake_event.set()

    def _loop(self):
        while not self.stopped.is_set():
            self.wake_event.clear()
            try:
                self.tick()
            except Exception:
                logging.exception('saves auto backup tick failed')
            self.wake_event.wait(self.poll_interval)

    # ---- public helpers ----
    def config_changed(self, now=None):
        """Record a fresh schedule anchor immediately after settings are saved."""
        now = float(self.clock() if now is None else now)
        try:
            cfg = self.manager.get_config()
        except Exception:
            return
        auto = cfg.get('auto') or dict(DEFAULT_AUTO)
        if not auto.get('enabled'):
            self._disable(now)
            return
        self._ensure_signature(auto, now)
        self.wake()

    def _ensure_signature(self, auto, now):
        sig = auto_signature(auto)
        with self.lock:
            if self.state['config_sig'] == sig:
                return False
            self.state['config_sig'] = sig
            self.state['schedule_since'] = now
            self.state['last_interval_at'] = now
            self.state['last_daily'] = ''
            self.state['schedule_retry_after'] = 0.0
            self._save_locked()
            return True

    def _disable(self, now):
        with self.lock:
            had_state = any((
                self.state['config_sig'],
                self.state['last_running'],
                self.state['pending'],
                self.state['last_daily'],
                self.state['last_interval_at'],
                self.state['schedule_since'],
                self.state['schedule_retry_after'],
            ))
            self.state.update({
                'config_sig': '',
                'last_running': {},
                'pending': [],
                'last_daily': '',
                'last_interval_at': 0.0,
                'schedule_since': 0.0,
                'schedule_retry_after': 0.0,
            })
            if had_state:
                self._save_locked()
            self.last_probe = None
        self.host = self._host()

    def _host(self):
        try:
            value = self.host_provider()
        except Exception as exc:
            logging.debug('saves auto: host lookup failed: %s', exc)
            return ''
        return str(value or '').strip()

    def _probe(self, host):
        try:
            result = self.probe(host)
        except Exception as exc:
            logging.debug('saves auto: probe %s failed: %s', host, exc)
            result = None
        if not isinstance(result, dict):
            result = {}
        return {
            'ok': bool(result.get('ok')),
            'state': str(result.get('state') or '').lower(),
            'title_id': _title_id(result.get('title_id')),
            'source': str(result.get('source') or ''),
        }

    def _trigger_backup(self, host, cfg, reason, title_id=''):
        if not cfg.get('nas_id'):
            raise AutoBackupError('请先选择 NAS 连接')
        data = self.manager.list_console(host)
        saves = data.get('saves') if isinstance(data, dict) else None
        saves = saves if isinstance(saves, list) else []
        if reason == 'game_close':
            saves = [
                item for item in saves
                if isinstance(item, dict)
                and str(item.get('title_id') or '').upper() == title_id
            ]
        paths = [item.get('path') for item in saves if isinstance(item, dict) and isinstance(item.get('path'), str)]
        if not paths:
            return None
        if isinstance(data, dict) and not data.get('ftp_available'):
            raise AutoBackupError('PS5 未开启 FTP 服务，暂时无法自动备份')
        return self.manager.start_backup(
            host, cfg['nas_id'], cfg['dest_path'], paths,
            keep=cfg.get('keep'), layout=cfg.get('layout'),
            trigger='auto', reason=reason,
        )

    def _add_pending_locked(self, host, title_id, due, created):
        pending = self.state['pending']
        if any(item.get('host') == host and item.get('title_id') == title_id for item in pending):
            return False
        if len(pending) >= MAX_PENDING:
            pending.sort(key=lambda item: item.get('created', 0))
            self.state['pending'] = pending[-(MAX_PENDING - 1):]
        self.state['pending'].append({
            'host': host,
            'title_id': title_id,
            'due': due,
            'created': created,
            'reason': 'game_close',
        })
        return True

    def _set_last_locked(self, now, reason, title_id, state, error='', job=None):
        self.state['last'] = {
            'at': now,
            'reason': reason,
            'title_id': title_id or '',
            'state': state,
            'error': str(error or '')[:220],
            'job_id': (job or {}).get('id') or '',
            'count': int((job or {}).get('total') or 0),
        }

    # ---- schedule helpers ----
    def _schedule_due(self, auto, now):
        schedule = auto.get('schedule') or 'off'
        if schedule == 'off':
            return False
        with self.lock:
            if self.state.get('schedule_retry_after', 0.0) > now:
                return False
            if schedule == 'daily':
                target_ts, today = _daily_target(now, auto.get('time') or '04:00')
                since = float(self.state.get('schedule_since') or 0.0)
                return (
                    self.state.get('last_daily') != today
                    and now >= target_ts
                    and target_ts >= since - 1.0
                )
            anchor = float(self.state.get('last_interval_at') or 0.0)
            if anchor <= 0:
                anchor = float(self.state.get('schedule_since') or now)
            return now >= anchor + int(auto.get('interval_hours') or 6) * 3600

    def _advance_schedule_locked(self, auto, now):
        if auto.get('schedule') == 'daily':
            _target_ts, today = _daily_target(now, auto.get('time') or '04:00')
            self.state['last_daily'] = today
        elif auto.get('schedule') == 'interval':
            self.state['last_interval_at'] = now
        self.state['schedule_retry_after'] = 0.0

    def _run_schedule(self, host, cfg, auto, now):
        if not self._schedule_due(auto, now):
            return
        if self._busy(host):
            return
        try:
            job = self._trigger_backup(host, cfg, 'schedule')
        except Exception as exc:
            message = str(exc)[:220] or '自动备份失败'
            logging.warning('saves auto: scheduled backup failed: %s', message)
            with self.lock:
                self.state['schedule_retry_after'] = now + self.retry_delay
                self._set_last_locked(now, 'schedule', '', 'error', message)
                self._save_locked()
            return
        with self.lock:
            self._advance_schedule_locked(auto, now)
            self.state['pending'] = [item for item in self.state['pending'] if item.get('host') != host]
            if job is None:
                self._set_last_locked(now, 'schedule', '', 'skipped', '主机上没有可备份的存档')
            else:
                self._set_last_locked(now, 'schedule', '', 'queued', '', job=job)
            self._save_locked()

    def _busy(self, host):
        checker = getattr(self.manager, 'busy_for_host', None)
        if not callable(checker):
            return False
        try:
            return bool(checker(host))
        except Exception:
            return False

    def _process_pending(self, host, cfg, auto, probe, now):
        with self.lock:
            items = [
                dict(item) for item in self.state['pending']
                if item.get('host') == host and float(item.get('due') or 0.0) <= now
            ]
        if not items or probe.get('state') != 'on':
            return
        current_title = probe.get('title_id') or ''
        for item in items:
            title_id = item.get('title_id') or ''
            if not title_id:
                continue
            if current_title == title_id:
                # Same game started again before its queued backup ran: wait
                # for the next exit rather than snapshotting a live session.
                continue
            if self._busy(host):
                return
            try:
                job = self._trigger_backup(host, cfg, 'game_close', title_id)
            except Exception as exc:
                message = str(exc)[:220] or '自动备份失败'
                logging.warning('saves auto: game-close backup failed for %s: %s', title_id, message)
                with self.lock:
                    for pending in self.state['pending']:
                        if pending.get('host') == host and pending.get('title_id') == title_id:
                            pending['due'] = now + self.retry_delay
                    self._set_last_locked(now, 'game_close', title_id, 'error', message)
                    self._save_locked()
                return
            with self.lock:
                self.state['pending'] = [
                    pending for pending in self.state['pending']
                    if not (pending.get('host') == host and pending.get('title_id') == title_id)
                ]
                if job is None:
                    self._set_last_locked(now, 'game_close', title_id, 'skipped', '该游戏没有可备份的存档')
                else:
                    self._set_last_locked(now, 'game_close', title_id, 'queued', '', job=job)
                self._save_locked()

    # ---- polling tick ----
    def tick(self, now=None):
        now = float(self.clock() if now is None else now)
        if not self._tick_guard.acquire(blocking=False):
            return self.status(now)
        try:
            self._tick(now)
        finally:
            self._tick_guard.release()
        return self.status(now)

    def _tick(self, now):
        try:
            cfg = self.manager.get_config()
        except Exception as exc:
            logging.warning('saves auto: config read failed: %s', exc)
            return
        auto = cfg.get('auto') or dict(DEFAULT_AUTO)
        if not auto.get('enabled'):
            self._disable(now)
            return
        self._ensure_signature(auto, now)
        with self.lock:
            changed = False
            kept = []
            for item in self.state['pending']:
                created = float(item.get('created', item.get('due', now)))
                if now - created <= PENDING_TTL:
                    kept.append(item)
            if len(kept) != len(self.state['pending']):
                self.state['pending'] = kept
                changed = True
            if not auto.get('on_game_close'):
                remaining = [item for item in self.state['pending'] if item.get('reason') != 'game_close']
                if len(remaining) != len(self.state['pending']):
                    self.state['pending'] = remaining
                    changed = True
            if changed:
                self._save_locked()
        host = self._host()
        with self.lock:
            self.host = host
        if not host:
            with self.lock:
                self.last_probe = None
            return
        probe = self._probe(host)
        with self.lock:
            self.last_probe = probe
        if not probe.get('ok'):
            return
        on = probe.get('state') == 'on'
        current_title = (probe.get('title_id') or '') if on else None
        if on:
            with self.lock:
                previous = self.state['last_running'].get(host, '')
                changed = False
                if previous != current_title:
                    if previous and auto.get('on_game_close'):
                        if self._add_pending_locked(host, previous, now + self.close_grace, now):
                            changed = True
                    self.state['last_running'][host] = current_title
                    changed = True
                    if changed:
                        self._save_locked()
        if on and not current_title:
            self._run_schedule(host, cfg, auto, now)
        self._process_pending(host, cfg, auto, probe, now)

    # ---- status for the page ----
    def _next_run(self, auto, state, now):
        if not auto.get('enabled'):
            return None
        schedule = auto.get('schedule') or 'off'
        if schedule == 'off':
            return None
        if schedule == 'daily':
            target_ts, today = _daily_target(now, auto.get('time') or '04:00')
            since = float(state.get('schedule_since') or 0.0)
            done_today = state.get('last_daily') == today
            eligible_today = target_ts >= since - 1.0
            if not done_today and eligible_today:
                return now if now >= target_ts else target_ts
            hour, minute = (int(part) for part in (auto.get('time') or '04:00').split(':'))
            local = datetime.datetime.fromtimestamp(now)
            tomorrow = local.replace(hour=hour, minute=minute, second=0, microsecond=0) + datetime.timedelta(days=1)
            return tomorrow.timestamp()
        anchor = float(state.get('last_interval_at') or 0.0)
        if anchor <= 0:
            anchor = float(state.get('schedule_since') or now)
        next_ts = anchor + int(auto.get('interval_hours') or 6) * 3600
        return now if next_ts <= now else next_ts

    def status(self, now=None):
        now = float(self.clock() if now is None else now)
        try:
            cfg = self.manager.get_config()
        except Exception:
            cfg = {'auto': dict(DEFAULT_AUTO)}
        auto = cfg.get('auto') or dict(DEFAULT_AUTO)
        with self.lock:
            state = copy.deepcopy(self.state)
            probe = dict(self.last_probe or {})
            host = self.host
        if not host:
            host = self._host()
        last = state.get('last')
        if isinstance(last, dict):
            last = dict(last)
            job_id = last.get('job_id')
            if job_id:
                try:
                    job = self.manager.snapshot_one(job_id)
                    last['job_state'] = job.get('state') or ''
                    last['job_error'] = job.get('error') or ''
                    last['job_done'] = int(job.get('done') or 0)
                    last['job_failed'] = int(job.get('failed') or 0)
                    last['job_total'] = int(job.get('total') or 0)
                except Exception:
                    last['job_state'] = 'gone'
        else:
            last = None
        probe_ok = bool(probe.get('ok'))
        host_state = str(probe.get('state') or '') if probe_ok else ''
        game_running = str(probe.get('title_id') or '') if probe_ok and host_state == 'on' else ''
        next_run = self._next_run(auto, state, now) if auto.get('enabled') else None
        return {
            'enabled': bool(auto.get('enabled')),
            'host': host,
            'probe_ok': probe_ok,
            'host_state': host_state,
            'game_running': game_running,
            'pending': sum(1 for item in state.get('pending') or [] if item.get('host') == host),
            'last': last,
            'next_run': next_run,
            'next_run_due': bool(next_run is not None and next_run <= now + 1.0),
        }
