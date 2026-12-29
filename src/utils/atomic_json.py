"""Small atomic JSON persistence primitive for production control snapshots."""

from __future__ import annotations

import json
import os
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any


@contextmanager
def json_update_lock(path: str | Path, *, blocking: bool = True):
    """Serialize a complete read/modify/write transaction across workers.

    Lock a stable sibling file because replacing the JSON changes its inode.
    Keep the lock file in place so waiting and new writers lock the same file.
    A nonblocking caller gets BlockingIOError if another writer is active.
    """
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.with_name(f".{target.name}.lock").open("a+b") as stream:
        if os.name == "nt":
            import msvcrt

            # Windows can lock beyond EOF. Initializing the byte before
            # locking races another worker already holding that region.
            stream.seek(0)
            deadline = time.monotonic() + 10
            while True:
                try:
                    msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except PermissionError as exc:
                    if not blocking:
                        raise BlockingIOError("Resource is busy") from exc
                    if time.monotonic() >= deadline:
                        raise
                    time.sleep(0.025)
        else:
            import fcntl

            fcntl.flock(stream.fileno(), fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        try:
            yield
        finally:
            if os.name == "nt":
                stream.seek(0)
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


def write_json_atomic(path: str | Path, payload: Any) -> None:
    """Publish a complete JSON document without exposing a partial write.

    A unique temporary file avoids collisions between concurrent writers. The
    final ``os.replace`` is atomic on the local filesystems supported by the
    application, so readers see either the old snapshot or the new snapshot.
    """
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{target.name}.", suffix=".tmp", dir=target.parent,
    )
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(payload, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        # Windows readers can briefly deny replacement of the current snapshot.
        for attempt in range(7):
            try:
                os.replace(temporary_name, target)
                break
            except PermissionError as exc:
                if getattr(exc, "winerror", None) not in (5, 32) or attempt == 6:
                    raise
                time.sleep(0.005 * 2**attempt)
    finally:
        if os.path.exists(temporary_name):
            os.unlink(temporary_name)
