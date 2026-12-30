"""What the sender wrote, apart from the conversation quoted under it.

Done when a message is read rather than when it is stored, and that is the whole reason the patterns
live in a file. They will grow — this service records the headers it fails to recognise — and a
split computed once would leave every message already collected divided by rules since corrected
(research D2).

The patterns are in `quote_headers.toml` beside this module. They are the correctness of the split,
so they are version-controlled and reviewed like code rather than left as an operator's setting.
"""

import re
import tomllib
from pathlib import Path

#: What a message's new text turned out to be.
CONTENT_WRITTEN = "written"           # the sender's own words, quotation removed
CONTENT_NOTHING_WRITTEN = "nothing_written"   # a forward with nothing added
CONTENT_WHOLE_MESSAGE = "whole_message"       # no quotation found; this is all of it
CONTENT_SEE_FULL = "see_full"                 # the sender wrote inside the quotation

PATTERNS_FILENAME = "quote_headers.toml"


class PatternsUnusable(Exception):
    """The header patterns cannot be used. The message names what is wrong.

    Raised at startup rather than swallowed: a service that silently splits nothing looks exactly
    like a service with nothing to split (FR-018).
    """


class QuotePatterns:
    """The compiled header patterns, read once."""

    def __init__(self, raw: dict):
        self.strong = _compiled(raw, "strong")
        self.field = _compiled(raw, "field")
        self.points_into_quotation = _compiled(raw, "points_into_quotation")
        if not self.strong:
            raise PatternsUnusable(f"{PATTERNS_FILENAME}: 'strong' is empty, nothing would split")
        self.separator = _compiled_one(raw, "separator")
        self.separator_lookahead = int(raw.get("separator_lookahead", 4))


def _compiled(raw: dict, key: str) -> list[re.Pattern]:
    patterns = []
    for expression in raw.get(key, []):
        try:
            patterns.append(re.compile(expression, re.IGNORECASE))
        except re.error as error:
            raise PatternsUnusable(f"{PATTERNS_FILENAME}: {key} {expression!r}: {error}") from None
    return patterns


def _compiled_one(raw: dict, key: str) -> re.Pattern | None:
    expression = raw.get(key)
    if not expression:
        return None
    try:
        return re.compile(expression)
    except re.error as error:
        raise PatternsUnusable(f"{PATTERNS_FILENAME}: {key} {expression!r}: {error}") from None


def load_patterns(path: Path | None = None) -> QuotePatterns:
    """Read the patterns from beside this module.

    Located relative to the package, not to the working directory: the service runs with `mailbox/` as
    its current directory and the patterns are not part of the operator's state.
    """
    path = Path(__file__).with_name(PATTERNS_FILENAME) if path is None else path
    try:
        raw = tomllib.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise PatternsUnusable(f"{path} not found") from None
    except (OSError, tomllib.TOMLDecodeError) as error:
        raise PatternsUnusable(f"{path}: {error}") from None
    return QuotePatterns(raw)


_patterns: QuotePatterns | None = None


def patterns() -> QuotePatterns:
    """The patterns, read on first use and kept."""
    global _patterns
    if _patterns is None:
        _patterns = load_patterns()
    return _patterns


def quote_boundary(content: str, using: QuotePatterns | None = None) -> int | None:
    """Where the quotation begins, or None if this message carries none.

    A separator line is not a boundary on its own. Meeting invitations open with a run of
    underscores, and treating that as a boundary emptied them; it counts only when a header field
    follows it (FR-011, research D5).
    """
    using = using or patterns()
    lines = content.splitlines(keepends=True)
    offset = 0
    for index, line in enumerate(lines):
        stripped = line.strip()
        if any(pattern.match(stripped) for pattern in using.strong):
            return offset
        if using.separator and using.separator.match(line):
            ahead = [l.strip() for l in lines[index + 1 : index + 1 + using.separator_lookahead]
                     if l.strip()]
            if ahead and any(pattern.match(ahead[0]) for pattern in using.field):
                return offset
        offset += len(line)
    return None


def strip_quotation(content: str, using: QuotePatterns | None = None) -> tuple[str, str]:
    """The sender's own words, and what kind of answer that turned out to be.

    No minimum length is applied. "I agree" is an answer, and the short ones are often the
    decisions (FR-013).
    """
    using = using or patterns()
    boundary = quote_boundary(content, using)
    if boundary is None:
        return content.strip(), CONTENT_WHOLE_MESSAGE

    new_text = content[:boundary].strip()
    if not new_text:
        return "", CONTENT_NOTHING_WRITTEN
    if any(pattern.search(new_text) for pattern in using.points_into_quotation):
        return new_text, CONTENT_SEE_FULL
    return new_text, CONTENT_WRITTEN
