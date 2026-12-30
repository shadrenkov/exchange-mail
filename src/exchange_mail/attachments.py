"""The attachment store: bytes in, a path out.

Infrastructure alongside `store.py`. It knows about folders, names and hashes, and nothing
about mail — which attachment is worth keeping is decided in `parse_mail`, not here.
"""

import hashlib
import itertools
import os
import re
from pathlib import Path, PurePath

from . import store, volume_compression

#: Characters a filesystem cannot carry, or that would change the meaning of a path.
#: Deliberately narrow: a letter is never removed for being non-Latin, because folders are
#: named after people and must stay readable in their own script (FR-017a, research D4).
UNSAFE_CHARACTERS = re.compile(r'[/\\:*?"<>|\x00-\x1f]')

#: Reserve space for a collision suffix within the 255-byte component limit.
MAX_FILE_NAME_BYTES = 200
MAX_FOLDER_CHARACTERS = 100

#: Restrict extensions to short ASCII strings.
VALID_EXTENSION = re.compile(r"^[A-Za-z0-9]{1,8}$")

FALLBACK_STEM = "attachment"


def folder_name_for(display_name: str, address: str) -> str:
    """The folder a sender's attachments go in: their name, or their address failing that."""
    for candidate in (display_name, address):
        safe = _make_safe(candidate)[:MAX_FOLDER_CHARACTERS].strip(". ")
        if safe:
            return safe
    return "unknown"


def split_file_name(declared_name: str) -> tuple[str, str]:
    """Split a filename from a message into a stem and an extension, safely.

    Any directory component is dropped, so a name like `../../escape.txt` cannot cause a
    write outside the store (FR-018).
    """
    # Drop the directory part first, then make what is left safe. The other order turns
    # "../../escape.txt" into "_.._escape.txt" — safe, but needlessly ugly.
    bare = _make_safe(PurePath((declared_name or "").replace("\\", "/")).name)
    if not bare:
        return FALLBACK_STEM, ""

    stem, dot, extension = bare.rpartition(".")
    if not dot or not VALID_EXTENSION.match(extension):
        stem, extension = bare, ""
    else:
        extension = f".{extension}"

    return _truncate(stem or FALLBACK_STEM, MAX_FILE_NAME_BYTES - len(extension.encode())), extension


def store_attachment(
    message_store: store.MessageStore,
    content: bytes,
    content_type: str,
    folder_name: str,
    stem: str,
    extension: str,
    from_archive: str = "",
) -> tuple[str, str]:
    """Put this content in the store if it is not there already. Returns (path, hash).

    Content already held is returned untouched: no file is written, no folder is chosen and
    no name is derived (FR-013). Storage rules apply only to content the store has never
    seen.

    Check both the filesystem and the unique database path. On a case-insensitive
    volume, separate SQLite paths can refer to the same file.
    """
    content_hash = hashlib.sha256(content).hexdigest()

    existing_path = message_store.find_attachment(content_hash)
    if existing_path is not None:
        return existing_path, content_hash

    for number in itertools.count():
        relative_path = f"{folder_name}/{stem}{_counter_suffix(number)}{extension}"
        path = message_store.attachments_root / relative_path
        if os.path.lexists(path):
            continue
        if message_store.claim_attachment_path(
            content_hash, relative_path, len(content), content_type, from_archive=from_archive
        ):
            _write(path, content)
            return relative_path, content_hash


def write_markdown(message_store: store.MessageStore, relative_path: str, markdown: str) -> str:
    """Write a document's Markdown beside the document, and return its relative path.

    Same stem, `.md` extension, so the pairing is obvious in a file listing and the counter
    that distinguishes duplicate attachments carries across: `Report-01.pdf` yields
    `Report-01.md` (FR-002).

    Returns `""` without writing if that path is taken. A sender who attached both
    `report.pdf` and `report.md` must not have theirs overwritten (FR-004).
    """
    markdown_relative = str(PurePath(relative_path).with_suffix(".md"))
    target = message_store.attachments_root / markdown_relative
    try:
        _write(target, markdown.encode("utf-8"))
    except FileExistsError:
        return ""
    return markdown_relative


def _counter_suffix(number: int) -> str:
    """Nothing for the first file to claim a name; then -01 … -09, -10 … -99, -100 …

    The number counts duplicates rather than versions, so the second file is `-01`. It is
    unbounded on purpose: a document system sending one name repeatedly would exhaust two
    fixed digits in under three years (research D10).
    """
    if number == 0:
        return ""
    return f"-{number:02d}" if number < 10 else f"-{number}"


def _write(path: Path, content: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("xb") as file:
        file.write(content)
    volume_compression.compress(path)


def _make_safe(value: str) -> str:
    collapsed = " ".join(UNSAFE_CHARACTERS.sub("_", value or "").split())
    return collapsed.strip(". ")


def _truncate(value: str, limit_bytes: int) -> str:
    """Trim to a byte budget without splitting a character in half."""
    encoded = value.encode()
    if len(encoded) <= limit_bytes:
        return value
    return encoded[:limit_bytes].decode(errors="ignore") or FALLBACK_STEM
