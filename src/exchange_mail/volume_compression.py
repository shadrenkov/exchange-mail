"""Optional transparent filesystem compression for immutable attachment files."""

import hashlib
import os
import sqlite3
import stat
import subprocess
import sys
import tempfile
from collections import Counter
from contextlib import closing
from pathlib import Path

# macOS ditto skips files up to 16 KiB.
MINIMUM_FILE_BYTES = 16 * 1024 + 1


def _same_bytes(left: Path, right: Path) -> bool:
    with left.open("rb") as original, right.open("rb") as candidate:
        while True:
            block = original.read(1024 * 1024)
            if candidate.read(1024 * 1024) != block:
                return False
            if not block:
                return True


def compress(path: Path) -> int:
    """Return the number of allocated bytes saved. Any failure leaves the file usable."""
    if sys.platform != "darwin":
        return 0
    try:
        info = path.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or info.st_size < MINIMUM_FILE_BYTES or info.st_flags):
            return 0

        # The source link keeps user-supplied paths off the command line. The output
        # is on the same volume, so the only change visible to readers is atomic.
        with tempfile.TemporaryDirectory(dir=path.parent, prefix=".compress-") as work:
            source, packed = Path(work) / "source", Path(work) / "packed"
            os.link(path, source, follow_symlinks=False)
            linked = source.lstat()
            if not os.path.samestat(info, linked):
                return 0
            subprocess.run(
                ["/usr/bin/ditto", "--hfsCompression", "source", "packed"],
                cwd=work, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL, check=True, timeout=60,
            )
            result = packed.lstat()
            if (not stat.S_ISREG(result.st_mode) or not result.st_flags & stat.UF_COMPRESSED
                    or result.st_blocks >= info.st_blocks or result.st_size != info.st_size
                    or result.st_mtime_ns != info.st_mtime_ns or result.st_mode != info.st_mode
                    or result.st_uid != info.st_uid or result.st_gid != info.st_gid
                    or not _same_bytes(source, packed)):
                return 0
            current = path.lstat()
            if not os.path.samestat(linked, current) or linked.st_ctime_ns != current.st_ctime_ns:
                return 0
            packed.replace(path)
            return (info.st_blocks - result.st_blocks) * 512
    except (OSError, subprocess.SubprocessError):
        # Unsupported volumes, missing tools and full disks must not stop collection.
        return 0


def compress_archive(mailbox: Path) -> tuple[int, int, int]:
    """Compress recorded files in place, counting path conflicts and missing files."""
    database = mailbox / "mail.db"
    root = mailbox / "attachments"
    if mailbox.is_symlink() or root.is_symlink() or database.is_symlink():
        raise ValueError("Expected a local mailbox, database and attachment directory.")
    if not database.is_file():
        raise ValueError("Run make start to create the mailbox first.")
    root = root.resolve()
    with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        rows = db.execute(
            "SELECT relative_path, content_hash, markdown_path FROM attachment_file"
        ).fetchall()

    # SQLite distinguishes capitalization even when the volume does not. Skip all
    # references to ambiguous files, including the one whose hash still matches.
    candidates = []
    skipped = 0
    for original, digest, markdown in rows:
        for name, expected in ((original, digest), (markdown, None)):
            if not name:
                continue
            path = root / name
            try:
                if (not path.is_relative_to(root) or path.resolve() != path
                        or not path.is_file() or Path(name).is_absolute()):
                    skipped += 1
                    continue
                info = path.stat()
                candidates.append((path, expected, (info.st_dev, info.st_ino)))
            except OSError:
                skipped += 1
    counts = Counter(key for _, _, key in candidates)
    compressed = saved = 0
    for path, expected, key in candidates:
        try:
            if counts[key] != 1:
                skipped += 1
                continue
            if expected:
                with path.open("rb") as file:
                    if hashlib.file_digest(file, "sha256").hexdigest() != expected:
                        skipped += 1
                        continue
            amount = compress(path)
            if amount:
                compressed += 1
                saved += amount
        except OSError:
            skipped += 1
    return compressed, saved, skipped


if __name__ == "__main__":
    try:
        files, savings, skipped = compress_archive(Path("mailbox"))
    except (OSError, ValueError, sqlite3.Error) as error:
        sys.exit(f"Cannot read the attachment archive. {error}")
    print(f"Compressed {files} files and saved {savings / 1024**2:.1f} MiB.")
    if skipped:
        print(f"Skipped {skipped} missing, changed or ambiguous file references.")
