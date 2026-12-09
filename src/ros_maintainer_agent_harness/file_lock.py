# Copyright 2026 Open Source Robotics Foundation, Inc.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Cross-platform (POSIX + Windows) in-process and cross-process exclusive file locking."""

from __future__ import annotations

from contextlib import contextmanager
import os
from pathlib import Path
import threading
import time
from typing import Dict, Iterator

_THREAD_LOCKS_GUARD = threading.Lock()
_THREAD_LOCKS: Dict[str, threading.RLock] = {}


def _get_thread_lock(lock_path: Path) -> threading.RLock:
    key = str(lock_path.resolve())
    with _THREAD_LOCKS_GUARD:
        lock = _THREAD_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _THREAD_LOCKS[key] = lock
        return lock


@contextmanager
def exclusive_file_lock(target_file: Path, timeout_seconds: float = 30.0) -> Iterator[None]:
    """
    Acquire an exclusive thread + cross-process lock on `<target_file>.lock`.

    Uses `fcntl.flock` on POSIX systems and `msvcrt.locking` on Windows, paired with a
    per-path re-entrant `threading.RLock` so concurrent threads and concurrent processes
    both serialize safely across read-modify-write cycles.
    """
    lock_path = target_file.with_suffix('.lock')
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    thread_lock = _get_thread_lock(lock_path)

    with thread_lock:
        fh = open(lock_path, 'a+b')
        locked = False
        try:
            if os.name == 'nt':
                import msvcrt

                # Ensure at least 1 byte exists for byte-range locking on Windows
                fh.seek(0, os.SEEK_END)
                if fh.tell() == 0:
                    fh.write(b'\x00')
                    fh.flush()
                deadline = time.monotonic() + max(0.1, float(timeout_seconds))
                while True:
                    try:
                        fh.seek(0)
                        msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                        locked = True
                        break
                    except OSError:
                        if time.monotonic() >= deadline:
                            raise TimeoutError(
                                f"Timed out waiting for file lock '{lock_path}' after {timeout_seconds}s."
                            )
                        time.sleep(0.02)
            else:
                import fcntl

                fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
                locked = True
            yield
        finally:
            if locked:
                try:
                    if os.name == 'nt':
                        import msvcrt

                        fh.seek(0)
                        msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                    else:
                        import fcntl

                        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                except OSError:
                    pass
            try:
                fh.close()
            except OSError:
                pass


def atomic_write_text(target_file: Path, content: str, chmod_mode: int | None = None) -> None:
    """Write `content` atomically to `target_file` via a unique temp file + `os.replace`."""
    target_file.parent.mkdir(parents=True, exist_ok=True)
    tmp_file = target_file.with_name(
        f"{target_file.name}.{os.getpid()}.{threading.get_ident()}.tmp"
    )
    try:
        with open(tmp_file, 'w', encoding='utf-8') as f:
            f.write(content)
            f.flush()
        if chmod_mode is not None:
            try:
                tmp_file.chmod(chmod_mode)
            except OSError:
                pass
        os.replace(tmp_file, target_file)
        if chmod_mode is not None:
            try:
                target_file.chmod(chmod_mode)
            except OSError:
                pass
    finally:
        if tmp_file.exists():
            try:
                tmp_file.unlink()
            except OSError:
                pass
