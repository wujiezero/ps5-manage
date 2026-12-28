"""Find newer builds of repository plugins upstream and pull them in.

The upstream index is the catalog Payload Manager itself uses as its
"Official Repository" (itsPLK/ps5-payloads-mirror, payloads_v2.json): every
entry has a name, the mirrored file's URL, a version and its SHA-256. Mirror
file names follow ``<name>_<version>.<ext>``, which is how local entries that
predate this feature are matched to it.

Nothing here runs on a timer: an index is fetched only when the admin asks,
cached in the data directory, and compared against repo.json on every read.
Applying an update downloads the file, verifies the checksum from the index,
and hands it to RepoManager.upgrade, which keeps the previous build.
"""
import datetime
import hashlib
import json
import logging
import re
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path

import netproxy
from version import VERSION

DEFAULT_URL = 'https://itsplk.github.io/ps5-payloads-mirror/payloads_v2.json'
# The same official index in its GitHub repository. A proxy that reaches
# github.com and api.github.com may still route github.io directly (or not at
# all), which only shows up as a TLS handshake timeout on the Pages host.
FALLBACK_URLS = (
    'https://raw.githubusercontent.com/itsPLK/ps5-payloads-mirror/main/payloads_v2.json',
    'https://api.github.com/repos/itsPLK/ps5-payloads-mirror/contents/payloads_v2.json',
)
INDEX_LIMIT = 4 << 20
UA = {'User-Agent': f'ps5-manage/{VERSION} (+plugin updates)', 'Accept': 'application/json'}
_DIGEST = re.compile(r'[0-9a-f]{64}\Z')
_FILENAME = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]{0,120}\.(?:elf|bin)\Z', re.IGNORECASE)


def _headers(url):
    """Request headers for one upstream source."""
    headers = dict(UA)
    if url.startswith('https://api.github.com/'):
        # The contents API wraps the file in JSON unless raw media is asked for.
        headers['Accept'] = 'application/vnd.github.raw+json'
    return headers


class _HttpsOnlyRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if urllib.parse.urlsplit(newurl).scheme != 'https':
            raise urllib.error.HTTPError(req.full_url, code, '拒绝跳转到非 HTTPS 地址', headers, fp)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _open(request, timeout):
    """Default opener: the upstream lives on the internet, so it may use the proxy."""
    return netproxy.opener(redirect=_HttpsOnlyRedirect).open(request, timeout=timeout)


class PluginUpdateError(RuntimeError):
    pass


_PRERELEASE = re.compile(r'[-._]?(alpha|a|beta|b|rc|pre)[._-]?(\d*)', re.IGNORECASE)


def _version_key(text):
    """Comparable key where '1.13-rc2' sorts below '1.13'."""
    raw = str(text or '').strip()
    match = _PRERELEASE.search(raw)
    if match:
        base = tuple(int(part) for part in re.findall(r'\d+', raw[:match.start()]))
        stage = {'alpha': 0, 'a': 0, 'beta': 1, 'b': 1, 'pre': 2, 'rc': 3}.get(match.group(1).lower(), 2)
        num = int(match.group(2)) if match.group(2) else 0
        return (base, 0, stage, num)
    return (tuple(int(part) for part in re.findall(r'\d+', raw)), 1, 0, 0)


def version_numbers(text):
    """Integers of a version string, e.g. 'v1.13-rc2' -> (1, 13, 2)."""
    return tuple(int(part) for part in re.findall(r'\d+', str(text or '')))


def local_is_newer(local, upstream):
    """True only when the version keys say so; pre-release stays below its final release."""
    mine, theirs = _version_key(local), _version_key(upstream)
    return bool(mine[0] and theirs[0]) and mine > theirs


def _clean_entry(raw):
    if not isinstance(raw, dict):
        return None
    name, filename, url = raw.get('name'), raw.get('filename'), raw.get('url')
    checksum = str(raw.get('checksum') or '').lower()
    if not (isinstance(name, str) and name.strip() and isinstance(filename, str)
            and _FILENAME.match(filename) and isinstance(url, str)
            and urllib.parse.urlsplit(url).scheme == 'https' and _DIGEST.match(checksum)):
        return None
    # The index also names where the build really comes from (the project's own
    # release). It is preferred over the mirror copy: same bytes, same checksum,
    # but it is the source the mirror itself syncs from.
    direct = str(raw.get('source_direct') or '')
    if urllib.parse.urlsplit(direct).scheme != 'https':
        direct = ''
    return {'name': name.strip()[:120], 'filename': filename, 'url': url, 'checksum': checksum,
            'source_direct': direct,
            'version': str(raw.get('version') or '')[:32],
            'last_update': str(raw.get('last_update') or '')[:32],
            'source': str(raw.get('source') or '')[:300],
            'description': str(raw.get('description') or '')[:400]}


def _follows_name(filename, name):
    """filename is <name><sep><version or platform>.<ext> (case-insensitive)."""
    lower, key = filename.lower(), name.lower()
    if not lower.startswith(key) or len(lower) <= len(key) or lower[len(key)] not in '_- .':
        return False
    rest = lower[len(key):].lstrip('_- .')
    return bool(re.match(r'(?:v?\d|ps[45]\b)', rest))


def _owner(item, entry, payloads):
    """Another repository entry that already publishes this upstream build, or None.

    Two entries can match one upstream plugin (a hand upload ps5upload-12.4.2.elf
    next to the seeded ps5upload_v12.4.2.elf). Once one of them is updated the
    other can never take the same file name, so it is a duplicate, not an update.
    """
    for other in payloads:
        if other is item or not isinstance(other.get('filename'), str):
            continue
        if (other['filename'] == entry['filename']
                or str(other.get('checksum') or '').lower() == entry['checksum']):
            return other
    return None


def match_upstream(item, index, _by_name=None, _sorted_index=None):
    """The upstream entry describing this repository item, or None."""
    filename = str(item.get('filename') or '')
    pinned = item.get('upstream')
    by_name = _by_name if _by_name is not None else {entry['name'].lower(): entry for entry in index}
    if isinstance(pinned, str) and pinned.lower() in by_name:
        return by_name[pinned.lower()]
    checksum = str(item.get('checksum') or '').lower()
    for entry in index:
        if entry['filename'] == filename or (checksum and entry['checksum'] == checksum):
            return entry
    # Longest name first: "ftpsrv-drakmor_1.16.elf" is not an "ftpsrv" build.
    ordered = _sorted_index if _sorted_index is not None else sorted(index, key=lambda entry: len(entry['name']), reverse=True)
    for entry in ordered:
        if _follows_name(filename, entry['name']):
            return entry
    for key in (item.get('name'), item.get('id')):
        if isinstance(key, str) and key.lower() in by_name:
            return by_name[key.lower()]
    return None


class PluginUpdates:
    def __init__(self, repo, cache_path, url=DEFAULT_URL, opener=None, timeout=20,
                 download_timeout=120, fallbacks=None):
        self.repo = repo
        self.cache_path = Path(cache_path)
        self.url = url or DEFAULT_URL
        self.opener = opener or _open
        self.timeout = timeout
        self.download_timeout = download_timeout
        if fallbacks is None:
            fallbacks = FALLBACK_URLS if self.url == DEFAULT_URL else ()
        self.urls = list(dict.fromkeys(
            candidate for candidate in (self.url, *fallbacks)
            if isinstance(candidate, str) and candidate))
        self.lock = threading.Lock()
        self.applying = threading.Lock()
        self._progress = None
        self._progress_lock = threading.Lock()

    # ------------------------------------------------------------- progress

    def progress(self):
        """The plugin being pulled right now: stage, bytes done / total."""
        with self._progress_lock:
            return dict(self._progress) if self._progress else None

    def _report(self, **changes):
        with self._progress_lock:
            if changes.get('reset'):
                self._progress = None
                return
            self._progress = {**(self._progress or {}), **changes, 'updated': time.time()}

    # ----------------------------------------------------------- index cache

    def _cache(self):
        try:
            document = json.loads(self.cache_path.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            return {}
        return document if isinstance(document, dict) else {}

    def _save_cache(self, document):
        from storage import atomic_write_json
        atomic_write_json(self.cache_path, document, mode=0o644, trailing_newline=True)

    def _fetch(self, url, limit, timeout, progress=None):
        request = urllib.request.Request(url, headers=_headers(url))
        try:
            with self.opener(request, timeout=timeout) as response:
                if progress is None:
                    data = response.read(limit + 1)
                else:
                    headers = getattr(response, 'headers', None)
                    try:
                        total = int(headers.get('Content-Length')) if headers is not None else None
                    except (TypeError, ValueError):
                        total = None
                    chunks, size = [], 0
                    progress(0, total)
                    while size <= limit:
                        chunk = response.read(min(64 << 10, limit + 1 - size))
                        if not chunk:
                            break
                        chunks.append(chunk)
                        size += len(chunk)
                        progress(size, total)
                    data = b''.join(chunks)
        except urllib.error.HTTPError as exc:
            code = exc.code
            reason = getattr(exc, 'reason', '') or ''
            try:
                exc.close()
            except Exception:
                pass
            raise PluginUpdateError(f'上游返回 HTTP {code}' + (f'（{reason}）' if reason else '')) from exc
        except OSError as exc:  # URLError, timeouts are OSError
            reason = getattr(exc, 'reason', None) or exc
            raise PluginUpdateError(f'无法连接上游：{reason}{netproxy.hint()}') from exc
        if len(data) > limit:
            raise PluginUpdateError('上游文件超过大小上限')
        return data

    def _sources(self):
        """Index URLs to try in order, putting the last working one first."""
        cached = self._cache().get('url')
        ordered = list(self.urls)
        if cached in ordered:
            ordered.remove(cached)
            ordered.insert(0, cached)
        return ordered

    def check(self):
        """Fetch the upstream index now; a failure keeps the last good one."""
        with self.lock:
            now = datetime.datetime.now().isoformat(timespec='seconds')
            cache = self._cache()
            failures = []
            for url in self._sources():
                try:
                    document = json.loads(self._fetch(url, INDEX_LIMIT, self.timeout))
                    raw = document.get('payloads') if isinstance(document, dict) else document
                    if not isinstance(raw, list):
                        raise PluginUpdateError('上游索引格式不正确')
                    entries = [entry for entry in map(_clean_entry, raw) if entry]
                    if not entries:
                        raise PluginUpdateError('上游索引里没有可用的插件')
                except (PluginUpdateError, ValueError) as exc:
                    message = (str(exc) if isinstance(exc, PluginUpdateError)
                               else '上游索引不是有效的 JSON')
                    failures.append(f'{url}：{message}')
                    logging.warning('plugin upstream check failed via %s: %s', url, message)
                    continue
                self._save_cache({'url': url, 'checked_at': now, 'attempted_at': now,
                                  'error': '', 'payloads': entries})
                logging.info('plugin upstream index: %d entries (%s)', len(entries), url)
                break
            else:
                message = failures[0] if len(failures) == 1 else '；'.join(failures)
                cache.update({'error': message, 'attempted_at': now})
                self._save_cache(cache)
                logging.warning('plugin upstream check failed: %s', message)
                return self.status()
        return self.status()

    # -------------------------------------------------------------- compare

    def status(self):
        cache = self._cache()
        index = [entry for entry in map(_clean_entry, cache.get('payloads') or []) if entry]
        items, available = {}, 0
        if index:
            payloads = self.repo.catalog()['payloads']
            by_name = {entry['name'].lower(): entry for entry in index}
            sorted_index = sorted(index, key=lambda entry: len(entry['name']), reverse=True)
            for item in payloads:
                filename = item.get('filename')
                if not isinstance(filename, str):
                    continue
                entry = match_upstream(item, index, _by_name=by_name, _sorted_index=sorted_index)
                if entry is None:
                    continue
                local_sum = str(item.get('checksum') or '').lower()
                owner = None
                if entry['filename'] == filename and (not local_sum or local_sum == entry['checksum']):
                    state = 'current'
                elif local_sum == entry['checksum']:
                    state = 'current'
                elif local_is_newer(item.get('version'), entry['version']):
                    state = 'local_newer'
                elif (owner := _owner(item, entry, payloads)) is not None:
                    state = 'duplicate'
                else:
                    state = 'available'
                    available += 1
                items[filename] = {'state': state, 'name': entry['name'], 'version': entry['version'],
                                   'filename': entry['filename'], 'last_update': entry['last_update'],
                                   'source': entry['source']}
                if owner is not None:
                    items[filename].update(owner=str(owner.get('name') or owner['filename'])[:120],
                                           owner_filename=owner['filename'])
        return {'source': cache.get('url') or self.url, 'checked_at': cache.get('checked_at'),
                'attempted_at': cache.get('attempted_at'), 'error': cache.get('error') or '',
                'indexed': len(index), 'available': available, 'items': items}

    # ---------------------------------------------------------------- apply

    @staticmethod
    def _release_urls(entry):
        """Download candidates for one index entry, preferred first.

        The index copies the project's own release to the mirror: `source_direct`
        is where it was copied from and `url` is the mirror copy. Both are meant
        to serve the same bytes, which the checksum then proves, so a mirror that
        is behind or an upstream that moved only costs the other source.
        """
        urls = []
        for url in (entry.get('source_direct') or '', entry['url']):
            if url and url not in urls:
                urls.append(url)
        return urls

    def _release_bytes(self, entry, filename):
        """Verified bytes of one upstream build, trying every source in order."""
        failures = []
        for url in self._release_urls(entry):
            self._report(filename=filename, name=entry['name'], version=entry['version'],
                         stage='downloading', done=0, total=None, started=time.time(), source=url)
            try:
                data = self._fetch(url, self.repo.MAX_UPLOAD, self.download_timeout,
                                   progress=lambda done, total: self._report(done=done, total=total))
            except PluginUpdateError as exc:      # unreachable, throttled, too large
                failures.append(str(exc))
                continue
            self._report(stage='verifying', done=len(data), total=len(data))
            if hashlib.sha256(data).hexdigest() != entry['checksum']:
                failures.append(f'{url} 的内容与索引校验和不符')
                continue
            return data
        if failures and all('校验和' in reason for reason in failures):
            raise PluginUpdateError('下载的文件校验和与上游索引不符，未写入仓库（上游可能刚更新，请重新检查）')
        raise PluginUpdateError('无法下载上游文件：' + '；'.join(failures))

    def apply(self, filename):
        """Download the upstream build for one plugin and publish it."""
        if not self.applying.acquire(blocking=False):
            raise PluginUpdateError('另一个插件正在更新，请稍后再试')
        try:
            cache = self._cache()
            index = [entry for entry in map(_clean_entry, cache.get('payloads') or []) if entry]
            if not index:
                raise PluginUpdateError('请先检查上游更新')
            item = next((entry for entry in self.repo.catalog()['payloads']
                         if entry.get('filename') == filename), None)
            if item is None:
                raise FileNotFoundError('仓库中没有这个文件')
            entry = match_upstream(item, index)
            if entry is None:
                raise PluginUpdateError('上游没有这个插件')
            if str(item.get('checksum') or '').lower() == entry['checksum']:
                raise PluginUpdateError('已经是上游最新版本')
            owner = _owner(item, entry, self.repo.catalog()['payloads'])
            if owner is not None:
                raise PluginUpdateError(
                    f'上游最新版 {entry["filename"]} 已由仓库里的「{owner.get("name") or owner["filename"]}」'
                    f'（{owner["filename"]}）提供，这一条是同一插件的重复条目，可以删除')
            data = self._release_bytes(entry, filename)
            self._report(stage='publishing')
            updated = self.repo.upgrade(filename, entry['filename'], data, version=entry['version'],
                                        last_update=entry['last_update'], upstream=entry['name'])
            logging.info('plugin updated from upstream: %s -> %s', filename, entry['filename'])
            return {'ok': True, 'filename': updated['filename'], 'previous': filename,
                    'version': updated.get('version', '')}
        finally:
            self._report(reset=True)
            self.applying.release()
