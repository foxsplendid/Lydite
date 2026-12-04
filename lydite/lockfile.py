# -*- coding: utf-8 -*-
"""Cross-platform kernel file lock for serialized Lydite store mutations."""

from __future__ import annotations

import errno
import os
from pathlib import Path


class LockBusy(RuntimeError):
    """Another writer already holds the Lydite kernel lock."""


class LockStateError(RuntimeError):
    """Lock file could not be opened or validated safely."""


class LockReleaseError(LockStateError):
    """A held kernel lock did not release cleanly."""


LOCK_MAGIC = b"lydite-kernel-lock-v1\n"
LOCK_OFFSET = len(LOCK_MAGIC)


def _initialize_lock_file(fd: int) -> None:
    os.lseek(fd, 0, os.SEEK_SET)
    written = 0
    while written < len(LOCK_MAGIC):
        count = os.write(fd, LOCK_MAGIC[written:])
        if count <= 0:
            raise OSError("short lock marker write")
        written += count
    os.fsync(fd)


def _acquire_file_lock(fd: int) -> None:
    try:
        os.lseek(fd, LOCK_OFFSET, os.SEEK_SET)
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        if isinstance(exc, BlockingIOError) or exc.errno in (errno.EACCES, errno.EAGAIN):
            raise LockBusy("another Lydite writer is active") from None
        raise LockStateError("kernel lock could not be acquired") from exc


def _release_file_lock(fd: int) -> None:
    os.lseek(fd, LOCK_OFFSET, os.SEEK_SET)
    if os.name == "nt":
        import msvcrt

        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    else:
        import fcntl

        fcntl.flock(fd, fcntl.LOCK_UN)


class KernelLock:
    """Cross-platform non-blocking kernel lock backed by a persistent lock file."""

    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)
        self.fd: int | None = None

    def __enter__(self) -> KernelLock:
        created = False
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            try:
                self.fd = os.open(
                    str(self.path),
                    os.O_CREAT | os.O_EXCL | os.O_RDWR | getattr(os, "O_BINARY", 0),
                )
                created = True
            except FileExistsError:
                self.fd = os.open(
                    str(self.path),
                    os.O_RDWR | getattr(os, "O_BINARY", 0),
                )
        except OSError as exc:
            raise LockStateError("kernel lock file could not be opened") from exc

        try:
            if created:
                _initialize_lock_file(self.fd)
            _acquire_file_lock(self.fd)
            os.lseek(self.fd, 0, os.SEEK_SET)
            existing = os.read(self.fd, len(LOCK_MAGIC) + 1)
            if existing != LOCK_MAGIC:
                raise LockBusy("unrecognized lock file header; manual inspection required")
        except (OSError, LockBusy, LockStateError) as exc:
            try:
                os.close(self.fd)
            except OSError:
                pass
            self.fd = None
            if isinstance(exc, (LockBusy, LockStateError)):
                raise
            raise LockStateError("kernel lock file could not be initialized") from exc
        return self

    def __exit__(self, *exc_info) -> bool:
        release_error = None
        if self.fd is not None:
            try:
                _release_file_lock(self.fd)
            except OSError as exc:
                release_error = exc
            try:
                os.close(self.fd)
            except OSError as exc:
                release_error = release_error or exc
            self.fd = None
        if release_error is not None:
            if exc_info[1] is not None:
                message = "The kernel lock also failed to release cleanly."
                if hasattr(exc_info[1], "add_note"):
                    exc_info[1].add_note(message)
            elif exc_info[0] is None:
                raise LockReleaseError("kernel lock could not be released") from release_error
        return False
