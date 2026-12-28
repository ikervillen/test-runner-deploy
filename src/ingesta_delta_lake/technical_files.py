"""Interruptible directory inventories. A name is never permission to unlink."""

import os
from time import monotonic

from .common import IntegrityError


class FileQueue:
    """One scandir per folder, without caching stat results across writer turns."""

    def __init__(self, directory, suffix=".json"):
        self.directory = directory
        self.suffix = suffix
        self.names = []
        self.position = 0
        self.deleted = 0
        self.started = None
        self.entries = None
        self.ready = False
        self.ordered = False
        self.after = ""

    def prepare(self, check):
        if self.ready:
            return True
        if self.entries is None:
            if self.directory.resolve() != self.directory or self.directory.is_symlink():
                raise IntegrityError("Unsafe technical directory")
            try:
                self.entries = os.scandir(self.directory)
            except FileNotFoundError:
                self.ready = True
                return True
        while check() is not False:
            entry = next(self.entries, None)
            if entry is None:
                self.entries.close()
                self.entries = None
                self.ready = True
                if self.ordered:
                    self.names.sort()
                self.started = monotonic()
                return True
            if (
                entry.name.endswith(self.suffix)
                and entry.name != "current.json"
                and entry.name > self.after
            ):
                self.names.append(entry.name)
        return False

    def take(self):
        if self.position == len(self.names):
            return None
        name = self.names[self.position]
        self.position += 1
        return self.directory / name

    def progress(self):
        total = len(self.names) if self.ready else None
        n = self.position
        eta = None
        if self.ready and total == n:
            eta = 0
        elif self.started is not None and n:
            eta = round((monotonic() - self.started) * (total - n) / n, 1)
        return {
            "directory": self.directory.as_posix(),
            "total_files": total,
            "deleted_files": self.deleted,
            "discovered_files": len(self.names),
            "analyzed_files": n,
            "percent": round(100 * n / total, 2) if total else (100 if self.ready else None),
            "eta_seconds": eta,
        }


def pin_stamp(*paths):
    """Fingerprint just the small mutable pin directories, never their payloads."""
    result = []
    for path in paths:
        try:
            info = path.lstat()
        except FileNotFoundError:
            result.append(None)
        else:
            result.append((info.st_dev, info.st_ino, info.st_mtime_ns, info.st_size))
    return tuple(result)
