"""Shared atomic file write helpers for durable, race-free local state."""
import json
import os
from pathlib import Path
import tempfile


def atomic_write_bytes(path, data, mode=0o600, fsync=True):
    """Write bytes to a unique sibling temp file and atomically replace path."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f'.{target.name}.', suffix='.tmp', dir=target.parent)
    try:
        try:
            os.fchmod(fd, mode)
        except (AttributeError, OSError):
            os.chmod(tmp_name, mode)
        with os.fdopen(fd, 'wb') as handle:
            fd = -1
            handle.write(data)
            handle.flush()
            if fsync:
                os.fsync(handle.fileno())
        os.replace(tmp_name, target)
    except BaseException:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def atomic_write_json(path, document, mode=0o600, indent=None, ensure_ascii=False,
                      fsync=True, trailing_newline=False):
    """Serialize document as UTF-8 JSON and atomically replace path."""
    text = json.dumps(document, ensure_ascii=ensure_ascii, indent=indent)
    if trailing_newline:
        text += '\n'
    atomic_write_bytes(path, text.encode('utf-8'), mode=mode, fsync=fsync)
