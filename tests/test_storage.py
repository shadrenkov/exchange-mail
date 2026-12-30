"""Exercise log retention and attachment storage using synthetic local data."""

import hashlib
import logging
import os
import stat
import subprocess
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from exchange_mail import attachments, config, log_rotation, mcp_server, store, volume_compression


def test_thirty_calendar_days_including_today(tmp_path, monkeypatch):
    current = date(2026, 12, 10)
    monkeypatch.setattr(log_rotation, "utc_day", lambda: current)
    active = tmp_path / "sync.log"
    handler = log_rotation.DailyLog(str(active))
    logger = logging.Logger("rotation")
    logger.addHandler(handler)
    try:
        for offset in range(35):
            logger.info("entry %d", offset)
            if offset < 34:
                current += timedelta(days=1)
        archives = sorted(tmp_path.glob("sync.log.*"))
        assert len(archives) == 29
        assert archives[0].name == "sync.log.2026-12-15"
        assert archives[0].read_text() == "entry 5\n"
        assert active.read_text() == "entry 34\n"
        current += timedelta(days=30)
        handler.maintain()
        assert not list(tmp_path.glob("sync.log*"))
    finally:
        handler.close()


def test_cleanup_after_downtime_is_limited_to_known_logs(tmp_path, monkeypatch):
    today = date(2026, 3, 1)
    monkeypatch.setattr(log_rotation, "utc_day", lambda: today)
    for name in ("sync.log", "launchd.err", "startup.log"):
        path = tmp_path / name
        path.write_text("earlier error")
        stamp = datetime(2026, 2, 28, tzinfo=timezone.utc).timestamp()
        os.utime(path, (stamp, stamp))
        (tmp_path / (name + ".2026-01-30")).touch()
        (tmp_path / (name + ".2026-01-31")).touch()
    safe = ["sync.log.2025-02-30", "sync.log.2025-01-01.extra", "other.log.2025-01-01"]
    for name in safe:
        (tmp_path / name).touch()
    link = tmp_path / "sync.log.2025-01-01"
    link.symlink_to(tmp_path / safe[0])
    log_rotation.DailyLog(str(tmp_path / "sync.log")).close()
    for name in ("sync.log", "launchd.err", "startup.log"):
        assert (tmp_path / (name + ".2026-02-28")).read_text() == "earlier error"
        assert (tmp_path / (name + ".2026-01-31")).exists()
        assert not (tmp_path / (name + ".2026-01-30")).exists()
    assert all((tmp_path / name).exists() for name in safe)
    assert link.is_symlink()


def test_background_stderr_follows_rotation(tmp_path):
    program = """
from datetime import date
import os
from exchange_mail import log_rotation
log_rotation.utc_day = lambda: date(2026, 9, 12)
logs = log_rotation.DailyLog('sync.log')
os.write(2, b'first')
log_rotation.utc_day = lambda: date(2026, 9, 13)
logs.maintain()
os.write(2, b'second')
"""
    with (tmp_path / "launchd.err").open("ab") as stderr:
        subprocess.run([sys.executable, "-c", program], cwd=tmp_path, stderr=stderr, check=True)
    assert (tmp_path / "launchd.err.2026-09-12").read_bytes() == b"first"
    assert (tmp_path / "launchd.err").read_bytes() == b"second"


def test_new_files_and_existing_archive_use_the_same_compressor(tmp_path, monkeypatch):
    visited = []
    monkeypatch.setattr(volume_compression, "compress", lambda p: visited.append(p.name) or 0)
    with store.MessageStore(tmp_path / "mail.db") as db:
        args = (db, b"invoice", "text/plain", "Example", "Report", ".txt")
        path, digest = attachments.store_attachment(*args)
        attachments.store_attachment(*args)
        markdown = attachments.write_markdown(db, path, "converted")
        db.set_markdown(digest, "converted", markdown, "converted")
        db.commit()
        assert visited == ["Report.txt", "Report.md"]
    visited.clear()
    assert volume_compression.compress_archive(tmp_path) == (0, 0, 0)
    assert sorted(visited) == ["Report.md", "Report.txt"]
    (tmp_path / "attachments" / path).write_bytes(b"changed")
    visited.clear()
    assert volume_compression.compress_archive(tmp_path) == (0, 0, 1)
    assert visited == ["Report.md"]


def test_existing_path_and_alias_are_never_overwritten(tmp_path, monkeypatch):
    with store.MessageStore(tmp_path / "mail.db") as db:
        folder = db.attachments_root / "Example"
        folder.mkdir(parents=True)
        (folder / "Report.txt").write_bytes(b"keep")
        rel, _ = attachments.store_attachment(db, b"new", "text/plain", "Example", "Report", ".txt")
        assert rel == "Example/Report-01.txt"
        assert (folder / "Report.txt").read_bytes() == b"keep"
        os.link(folder / "Report-01.txt", folder / "alias.txt")
        db.claim_attachment_path("other", "Example/alias.txt", 3, "text/plain")
        db.commit()
    monkeypatch.setattr(volume_compression, "compress", lambda _: pytest.fail("ambiguous file"))
    assert volume_compression.compress_archive(tmp_path) == (0, 0, 2)


@pytest.mark.parametrize("failure", ["unavailable", "timeout", "truncated"])
def test_failed_compression_preserves_the_original(tmp_path, monkeypatch, failure):
    def fake(command, cwd, **kwargs):
        assert command == ["/usr/bin/ditto", "--hfsCompression", "source", "packed"]
        if failure == "unavailable":
            raise FileNotFoundError()
        if failure == "timeout":
            raise subprocess.TimeoutExpired(command, 60)
        (Path(cwd) / "packed").write_bytes(b"incomplete")

    monkeypatch.setattr(subprocess, "run", fake)
    original = tmp_path / "document"
    payload = b"payload" * 10000
    original.write_bytes(payload)
    assert volume_compression.compress(original) == 0
    assert original.read_bytes() == payload
    assert list(tmp_path.iterdir()) == [original]


def test_download_returns_the_exact_original_bytes(tmp_path):
    settings = config.load(Path(__file__).resolve().parents[1] / "config.example.toml")
    payload = b"Repeated text to compress\n" * 12000
    with store.MessageStore(tmp_path / "mail.db") as db:
        rel, digest = attachments.store_attachment(db, payload, "text/plain", "Example", "test", ".txt")
        db.commit()
        assert hashlib.sha256(payload).hexdigest() == digest
        path = db.attachments_root / rel
        assert path.read_bytes() == payload
        if getattr(path.stat(), "st_flags", 0) & getattr(stat, "UF_COMPRESSED", 0):
            assert path.stat().st_blocks * 512 < len(payload)
        server = mcp_server.build_server(db, settings)
        client = TestClient(server.streamable_http_app())
        url = "/" + db.attachment_download_secret() + "/attachments/1"
        response = client.get(url)
        assert response.status_code == 200 and response.content == payload
        assert int(response.headers["content-length"]) == len(payload)
