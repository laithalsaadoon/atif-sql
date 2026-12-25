# SPDX-License-Identifier: Apache-2.0

"""An exclusive lock between the processes that write one corpus.

A reader needs none: every artifact path holds a whole previous version or a
whole new one (:mod:`atif_corpus.infrastructure.atomic`). Two writers that
each read a file, change what they read and write it back do need one, or
the second write undoes the first. :func:`exclusive_lock` is that lock: an
advisory ``flock`` on a file of its own, which the kernel releases when the
holder exits, however it exits.
"""

from __future__ import annotations

import contextlib
import fcntl
import os
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Generator
    from pathlib import Path


@contextlib.contextmanager
def exclusive_lock(path: Path) -> Generator[None]:
    """Hold the lock file at ``path`` until the block ends, waiting while another holder has it.

    The file is created when it is missing and is never removed: a lock that
    is unlinked while a second process waits on it leaves that process
    holding a lock no third one can see.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


__all__ = ["exclusive_lock"]
