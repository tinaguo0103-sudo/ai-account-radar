"""在稳定的父目录上互斥，锁文件替换或删除时仍能保护同一临界区。"""
from __future__ import annotations

import fcntl
import json
import os
import socket
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator


@contextmanager
def directory_lock(directory: Path, *, blocking: bool = True) -> Iterator[bool]:
    descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        except BlockingIOError:
            if blocking:
                raise
            yield False
        else:
            yield True
    finally:
        os.close(descriptor)


def write_owner(path: Path, owner: dict) -> None:
    # 同目录独占创建，替换时不会沿旧锁或固定临时文件的符号链接写入。
    pending = tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False)
    try:
        with pending:
            json.dump(owner, pending, sort_keys=True)
            pending.flush()
            os.fsync(pending.fileno())
        os.replace(pending.name, path)
    except BaseException:
        Path(pending.name).unlink(missing_ok=True)
        raise


def owner_alive(pid: int, host: str) -> bool:
    if host != socket.gethostname() or pid <= 0:
        return True
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
