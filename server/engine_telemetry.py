"""Optional ps5upload-engine supplement for Overview hardware readings.

The console payload behind tom-ps5-usbnet cannot read the CPU core clocks or
the system RAM on every firmware/loader combination: on a 12.20 console
``/mgmt/hw`` reports ``freq_mhz: null``, ``cores: 0`` and every memory field
null, while the older ps5upload payload (when the optional power engine is
installed) still exposes them:

* ``/api/ps5/hw/info``     — ``ncpu`` and ``physmem``;
* ``/api/ps5/hw/temps?extended=1&clocks=1`` — per-core CPU MHz from /dev/mp1;
* ``/api/ps5/syslog/tail`` — SceShellCore's periodic ``VM Stats`` line with
  ``page table CPU used/total GPU used/total``, ``swap out`` and ``wire count``.

Everything here is best effort: the engine is an optional component, no
request is retried in a loop, and usbnet data always wins.  The page keeps
working unchanged when the engine is not installed.
"""
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request

MB = 1 << 20
_PAGE_TABLE = re.compile(r'page table CPU (\d+)/(\d+) GPU (\d+)/(\d+)')
_SWAP_OUT = re.compile(r'swap out ([\d.]+)')
_WIRE = re.compile(r'wire count ([\d.]+)')


def _number(value):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number >= 0 else None


def parse_vm_stats(text):
    """Last SceShellCore VM Stats worth of memory numbers, or None.

    ``page table CPU 4634/8192 GPU 131/8192`` means 4.63 GB of the 8 GB CPU
    pool and 131 MB of the 8 GB GPU pool are in use; together they cover the
    console's 16 GB.  The same line carries swap-out and wired pages.
    """
    if not isinstance(text, str) or not text:
        return None
    last = None
    for line in text.splitlines():
        found = _PAGE_TABLE.search(line)
        if found:
            last = line
    if last is None:
        return None
    page = _PAGE_TABLE.search(last)
    cpu_used, cpu_total, gpu_used, gpu_total = map(int, page.groups())
    if cpu_total <= 0 or gpu_total <= 0 or cpu_used > cpu_total or gpu_used > gpu_total:
        return None
    swap = _SWAP_OUT.search(last)
    wire = _WIRE.search(last)
    return {'used_bytes': (cpu_used + gpu_used) * MB,
            'total_bytes': (cpu_total + gpu_total) * MB,
            'swap_bytes': int(float(swap.group(1)) * MB) if swap else None,
            'wired_bytes': int(float(wire.group(1)) * MB) if wire else None}


class EngineTelemetry:
    """Best-effort JSON client for the optional local PS5Upload engine."""

    def __init__(self, base_url='http://127.0.0.1:19113', opener=None, timeout=1.5,
                 ttl=15, clock=time.monotonic):
        self.base_url = str(base_url).rstrip('/')
        self.timeout = timeout
        self.ttl = ttl
        self.clock = clock
        self._open = opener or urllib.request.build_opener(
            urllib.request.ProxyHandler({})).open
        self._cache = {}
        self._down_until = 0.0

    def _get(self, path, query=None, timeout=None):
        now = self.clock()
        if now < self._down_until:
            return None
        key = path + '?' + urllib.parse.urlencode(query or {})
        cached = self._cache.get(key)
        if cached and cached[0] > now:
            return cached[1]
        url = self.base_url + path
        if query:
            url += '?' + urllib.parse.urlencode(query)
        request = urllib.request.Request(url, headers={'Accept': 'application/json'})
        try:
            with self._open(request, timeout=timeout or self.timeout) as response:
                body = response.read(2 << 20)
            data = json.loads(body or b'{}')
        except (OSError, ValueError, urllib.error.URLError):
            # Connection refused when the optional engine is not installed:
            # remember that for a while instead of probing on every poll.
            self._down_until = now + 60
            return None
        self._cache[key] = (now + self.ttl, data if isinstance(data, dict) else {})
        return data if isinstance(data, dict) else {}

    def _temps(self, ip):
        return self._get('/api/ps5/hw/temps', {
            'addr': ip, 'extended': 1, 'clocks': 1}, timeout=2.0) or {}

    def _info(self, ip):
        return self._get('/api/ps5/hw/info', {'addr': ip}) or {}

    def _syslog(self, ip):
        data = self._get('/api/ps5/syslog/tail', {'addr': ip}, timeout=2.0) or {}
        return str(data.get('text') or '')

    def supplement(self, ip, cpu, memory):
        """Fill only fields usbnet left empty; returns True when anything changed."""
        ip = str(ip)
        changed = False
        memory_changed = False
        want_clocks = cpu.get('freq_ghz') is None or cpu.get('cores') is None
        want_usage = cpu.get('load_pct') is None and not cpu.get('load_checked')
        want_info = cpu.get('cores') is None or memory.get('total_bytes') is None
        temps = self._temps(ip) if (want_clocks or want_usage) else {}
        info = self._info(ip) if want_info else {}

        if cpu.get('freq_ghz') is None:
            clocks = [value for value in temps.get('cpu_core_mhz') or []
                      if isinstance(value, (int, float)) and value > 0]
            if clocks:
                cpu['freq_ghz'] = round(max(clocks) / 1000.0, 2)
                changed = True
        if cpu.get('cores') is None:
            ncpu = info.get('ncpu')
            if isinstance(ncpu, int) and 0 < ncpu <= 256:
                cpu['cores'] = ncpu
                changed = True
        if cpu.get('load_pct') is None:
            usage = _number(temps.get('cpu_usage_pct'))
            if usage is not None and usage <= 100:
                cpu['load_pct'] = round(usage, 1)
                changed = True
        if cpu.get('fan_pct') is None:
            fan = _number(temps.get('fan_duty_pct'))
            if fan is not None and fan <= 100:
                cpu['fan_pct'] = round(fan, 1)
                changed = True

        if memory.get('total_bytes') is None:
            physmem = info.get('physmem')
            if isinstance(physmem, int) and physmem > 0:
                memory['total_bytes'] = physmem
                changed = memory_changed = True
        stats = None
        want_stats = (memory.get('used_bytes') is None or memory.get('swap_bytes') is None
                      or memory.get('wired_bytes') is None) and not memory.get('checked')
        if want_stats:
            stats = parse_vm_stats(self._syslog(ip))
        if stats:
            for key in ('used_bytes', 'swap_bytes', 'wired_bytes'):
                if memory.get(key) is None and stats.get(key) is not None:
                    memory[key] = stats[key]
                    changed = memory_changed = True
            if memory.get('used_bytes') is not None and not memory.get('total_bytes'):
                memory['total_bytes'] = stats['total_bytes']
                changed = memory_changed = True
        if memory.get('used_bytes') is not None and memory.get('total_bytes'):
            memory['used_pct'] = round(min(100.0, memory['used_bytes'] * 100.0 / memory['total_bytes']), 1)
        if memory_changed and not memory.get('note'):
            memory['note'] = 'ps5upload 引擎 · 页面表统计'
        return changed
