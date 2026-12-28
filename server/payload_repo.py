#!/usr/bin/env python3
"""Read-only payload catalog server for PS5 Payload Manager custom sources.

Serves exactly two shapes from --root: /repo.json and /payloads/<catalog filename>.
Anything else is 404, so there is no directory listing or path traversal surface.
"""
import argparse
import hashlib
import json
import logging
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import urllib.parse
from version import VERSION

CATALOG = 'repo.json'
STREAM_CHUNK = 256 * 1024


def _sha256_file(path):
    digest = hashlib.sha256()
    with path.open('rb') as stream:
        while True:
            chunk = stream.read(STREAM_CHUNK)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def _etag_matches(header_value, etag):
    if not header_value:
        return False
    for part in header_value.split(','):
        token = part.strip()
        if token == '*' or token == etag or (token.startswith('W/') and token[2:] == etag):
            return True
    return False


class Handler(BaseHTTPRequestHandler):
    server_version = 'PS5PayloadRepo/' + VERSION
    protocol_version = 'HTTP/1.0'
    IDLE_TIMEOUT = 15

    def setup(self):
        super().setup()
        self.connection.settimeout(self.IDLE_TIMEOUT)

    def log_message(self, fmt, *args):
        logging.info('%s %s', self.client_address[0], fmt % args)

    def reply(self, status, body=b'', ctype='text/plain; charset=utf-8', extra=None):
        self.send_response(status)
        if status != 304:
            if ctype:
                self.send_header('Content-Type', ctype)
            self.send_header('Content-Length', str(len(body)))
        for key, value in (extra or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if status != 304 and self.command != 'HEAD' and body:
            self.wfile.write(body)

    def resolve(self):
        allowed, checksums = self.server.snapshot()
        path = urllib.parse.urlsplit(self.path).path
        if path in ('/', '/' + CATALOG):
            return self.server.root / CATALOG, 'application/json; charset=utf-8', True, '', checksums
        if not path.startswith('/payloads/'):
            return None, None, False, '', checksums
        name = urllib.parse.unquote(path[len('/payloads/'):])
        # Only plain names published in the catalog are reachable.
        if '/' in name or name.startswith('.') or name not in allowed:
            return None, None, False, '', checksums
        return self.server.root / 'payloads' / name, 'application/octet-stream', False, name, checksums

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        target, ctype, is_catalog, name, checksums = self.resolve()
        if target is None:
            self.reply(404, b'not found')
            return
        if is_catalog:
            try:
                data = target.read_bytes()
            except OSError:
                self.reply(503, b'catalog temporarily unavailable')
                return
            self.reply(200, data, ctype, {'Cache-Control': 'no-store',
                                          'X-Content-Type-Options': 'nosniff'})
            return
        try:
            stat = target.stat()
            stream = target.open('rb') if self.command != 'HEAD' else None
        except OSError:
            self.reply(503, b'catalog temporarily unavailable')
            return
        checksum = checksums.get(name, '')
        etag = f'"{checksum[:16]}"' if checksum else f'"{stat.st_mtime_ns:x}-{stat.st_size:x}"'
        extra = {'Cache-Control': 'no-cache', 'ETag': etag, 'X-Content-Type-Options': 'nosniff'}
        if _etag_matches(self.headers.get('If-None-Match'), etag):
            if stream is not None:
                stream.close()
            self.reply(304, b'', ctype='', extra=extra)
            return
        try:
            self.send_response(200)
            self.send_header('Content-Type', ctype)
            self.send_header('Content-Length', str(stat.st_size))
            for key, value in extra.items():
                self.send_header(key, value)
            self.end_headers()
            if stream is not None:
                while True:
                    chunk = stream.read(STREAM_CHUNK)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
        except OSError:
            self.close_connection = True
        finally:
            if stream is not None:
                stream.close()


class Server(ThreadingHTTPServer):
    daemon_threads = True
    block_on_close = False
    SLOTS = 32

    def __init__(self, address, root):
        self.root = Path(root)
        self.allowed = set()
        self.checksums = {}
        self.stamp = None
        self.lock = threading.RLock()
        self.slots = threading.BoundedSemaphore(self.SLOTS)
        self.reload()
        super().__init__(address, Handler)

    def process_request(self, request, address):
        if not self.slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, address)
        except Exception:
            self.slots.release()
            self.shutdown_request(request)
            raise

    def process_request_thread(self, request, address):
        try:
            super().process_request_thread(request, address)
        finally:
            self.slots.release()

    def reload(self):
        catalog_path = self.root / CATALOG
        stat = catalog_path.stat()
        stamp = (stat.st_mtime_ns, stat.st_size)
        catalog = json.loads(catalog_path.read_text(encoding='utf-8'))
        self.allowed = {item['filename'] for item in catalog['payloads']}
        self.checksums = {item['filename']: str(item.get('checksum') or '')
                          for item in catalog['payloads'] if item.get('filename')}
        self.stamp = stamp

    def snapshot(self):
        """Refresh if needed and return (allowed, checksums) atomically."""
        with self.lock:
            try:
                stat = (self.root / CATALOG).stat()
                if (stat.st_mtime_ns, stat.st_size) != self.stamp:
                    self.reload()
                    logging.info('payload catalog reloaded: %d items', len(self.allowed))
            except (OSError, ValueError, KeyError):
                logging.exception('catalog reload failed; keeping the last good list')
            return set(self.allowed), dict(self.checksums)

    def refresh(self):
        """Pick up catalog edits made by the admin service without a restart."""
        self.snapshot()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--root', default='/srv/ps5-manage')
    parser.add_argument('--ip', default='0.0.0.0')
    parser.add_argument('--port', type=int, default=8080)
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
    server = Server((args.ip, args.port), args.root)
    # Fail fast at startup if the catalog is unreadable or checksums are stale.
    catalog = json.loads((server.root / CATALOG).read_text(encoding='utf-8'))
    for item in catalog['payloads']:
        payload = server.root / 'payloads' / item['filename']
        if not item.get('checksum'):
            continue
        if not payload.is_file():
            # A missing file is a 404 for that one payload, not a reason to
            # take the whole repository offline.
            logging.warning('payload listed but missing: %s', item['filename'])
            continue
        digest = _sha256_file(payload)
        if digest != item['checksum']:
            raise SystemExit(f'checksum mismatch: {item["filename"]}')
    logging.info('payload catalog ready: %d items at http://%s:%d/%s',
                 len(catalog['payloads']), args.ip, args.port, CATALOG)
    server.serve_forever()


if __name__ == '__main__':
    main()
