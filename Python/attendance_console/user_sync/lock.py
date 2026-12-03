"""Single-instance lock so two sync runs can never write to the devices at the same time."""
import os
import time
from contextlib import contextmanager
from pathlib import Path


class AlreadyRunning(RuntimeError):
    pass


@contextmanager
def single_instance(path, stale_after_seconds=2 * 60 * 60):
    path = Path(path)
    for _ in range(2):
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            break
        except FileExistsError:
            age = time.time() - path.stat().st_mtime
            if age > stale_after_seconds:
                path.unlink(missing_ok=True)      # left behind by a crashed run
                continue
            holder = path.read_text(encoding="utf-8", errors="replace").strip()
            raise AlreadyRunning(f"Another device sync is running ({holder}). Lock file: {path}")
    else:
        raise AlreadyRunning(f"Could not acquire lock {path}")
    try:
        os.write(fd, f"pid={os.getpid()} started={time.strftime('%Y-%m-%d %H:%M:%S')}".encode())
        os.close(fd)
        yield
    finally:
        path.unlink(missing_ok=True)
