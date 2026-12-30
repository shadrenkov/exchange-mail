"""Daily service logs with a calendar-based retention window."""

import logging
import os
import re
import stat
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

RETENTION_DAYS = 30
AUXILIARY_LOGS = ("startup.log", "launchd.err", "unknown_quote_headers.log")


def utc_day() -> date:
    return datetime.now(timezone.utc).date()


def _archive(path: Path, day: date) -> None:
    """Move a completed log and reconnect any standard streams writing to it."""
    if not path.is_file() or path.is_symlink() or not path.stat().st_size:
        return
    attached = []
    for fd in (1, 2):
        try:
            if os.path.samestat(os.fstat(fd), path.stat()):
                attached.append(fd)
        except OSError:
            continue
    archive = path.with_name(f"{path.name}.{day.isoformat()}")
    # A clock change or restoration can leave a previous segment of the same day.
    number = 0
    while os.path.lexists(archive):
        number += 1
        archive = path.with_name(f"{path.name}.{day.isoformat()}.{number}")
    path.rename(archive)
    if attached:
        with path.open("ab") as stream:
            for fd in attached:
                os.dup2(stream.fileno(), fd)


def _expire(path: Path, today: date) -> None:
    cutoff = today - timedelta(days=RETENTION_DAYS - 1)
    pattern = re.compile(re.escape(path.name) + r"\.(\d{4}-\d{2}-\d{2})(?:\.\d+)?")
    for candidate in path.parent.glob(path.name + ".*"):
        match = pattern.fullmatch(candidate.name)
        if match is None or candidate.is_symlink() or not candidate.is_file():
            continue
        try:
            day = date.fromisoformat(match[1])
        except ValueError:
            continue
        if day < cutoff:
            candidate.unlink(missing_ok=True)


class DailyLog(logging.FileHandler):
    """Keep today's UTC log and the preceding 29 days, including across restarts."""

    def __init__(self, filename: str):
        super().__init__(filename, encoding="utf-8", delay=True)
        self.day = None
        self.maintain()

    def maintain(self) -> None:
        # The watcher calls this on quiet days. An emit also checks before writing.
        with self.lock:
            today = utc_day()
            if self.day == today:
                return
            if self.stream is not None:
                self.stream.close()
                self.stream = None
            primary = Path(self.baseFilename)
            for path in (primary, *(primary.with_name(name) for name in AUXILIARY_LOGS)):
                if path.exists() and stat.S_ISREG(path.lstat().st_mode):
                    previous = self.day or datetime.fromtimestamp(
                        path.stat().st_mtime, timezone.utc
                    ).date()
                    if previous < today:
                        _archive(path, previous)
                _expire(path, today)
            self.day = today

    def emit(self, record):
        try:
            self.maintain()
        except OSError:
            self.handleError(record)
        super().emit(record)
