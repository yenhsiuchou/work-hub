"""Read and write the JSON state files under data/ and the retro folders, and other whole-file writes.

A write goes to a temporary file with a unique name in the same folder, then
`os.replace` swaps it in, so a reader, a crash, or a second writer (another
thread or a CLI process) never sees half a file. A read of a missing or
unparsable file returns the caller's default. A written file gets the mode a
plain open() would give it (0666 minus the umask), not mkstemp's 0600.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import tempfile
from pathlib import Path

# os.umask can only be read by setting it; this runs once, at import.
_UMASK = os.umask(0)
os.umask(_UMASK)
FILE_MODE = 0o666 & ~_UMASK


def read_json(path: Path, default=None):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return default


def write_json(path: Path, data, **dump_options) -> None:
    _replace(path, lambda fh: json.dump(data, fh, **dump_options))


def write_text(path: Path, text: str) -> None:
    _replace(path, lambda fh: fh.write(text))


def _replace(path: Path, write) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as fh:
            write(fh)
        os.chmod(tmp, FILE_MODE)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


@contextlib.contextmanager
def file_lock(path: Path):
    """Hold an exclusive lock on `<path>.lock` for a read-modify-write of `path`.

    `flock` on a separately opened file blocks other threads of this process
    as well as other processes, such as a CLI run beside the server.
    """
    lock_path = path.with_name(path.name + ".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with open(lock_path, "a") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)
