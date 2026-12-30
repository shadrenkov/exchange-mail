"""Text into passages, each about one thing.

Split Markdown at headings, blank lines and table rows. This gives the search
index focused passages and keeps signatures and quoted replies separate from
the main text where the document structure allows it.
"""

import re

#: Roughly one subject's worth of text. Not a token count: the model truncates at its own
#: limit anyway, and characters are what a person reading a passage back can reason about.
DEFAULT_PASSAGE_CHARACTERS = 1000

#: Below this, a trailing fragment is folded into the passage before it rather than standing
#: alone. A passage of four words carries no more meaning than the sentence it was cut from.
MINIMUM_PASSAGE_CHARACTERS = 80

#: A markdown heading: where a document says outright that the subject has changed.
HEADING_PATTERN = re.compile(r"^\s{0,3}#{1,6}\s")

#: Group consecutive table rows so a large spreadsheet cannot dominate the index.
TABLE_ROW_PATTERN = re.compile(r"^\s*\|")

#: Where a sentence ends, used to avoid cutting mid-sentence when a block must be divided.
SENTENCE_END_PATTERN = re.compile(r"(?<=[.!?…])\s+")


def _blocks(text: str) -> list[str]:
    """The text as its structural pieces, in order.

    A heading starts a new block. A run of table rows is one block. Otherwise a blank line
    separates blocks, which is what markdown means by a paragraph.
    """
    blocks: list[str] = []
    current: list[str] = []
    in_table = False

    def flush() -> None:
        nonlocal current, in_table
        if current:
            block = "\n".join(current).strip()
            if block:
                blocks.append(block)
        current = []
        in_table = False

    for line in text.splitlines():
        is_table_row = bool(TABLE_ROW_PATTERN.match(line))
        if HEADING_PATTERN.match(line):
            flush()
            current = [line]
            continue
        if not line.strip():
            flush()
            continue
        if is_table_row != in_table and current:
            # Entering or leaving a table is a change of shape, and so of subject.
            flush()
        current.append(line)
        in_table = is_table_row
    flush()
    return blocks


def _divide(block: str, max_characters: int) -> list[str]:
    """One oversized block, cut at sentence ends where there are any."""
    if len(block) <= max_characters:
        return [block]
    pieces: list[str] = []
    remaining = block
    while len(remaining) > max_characters:
        window = remaining[:max_characters]
        cut = max((match.end() for match in SENTENCE_END_PATTERN.finditer(window)), default=0)
        if cut < MINIMUM_PASSAGE_CHARACTERS:
            # No sentence boundary worth using — a table row, a wall of cells. Cut on length.
            cut = max_characters
        pieces.append(remaining[:cut].strip())
        remaining = remaining[cut:]
    if remaining.strip():
        pieces.append(remaining.strip())
    return [piece for piece in pieces if piece]


def split(text: str, max_characters: int = DEFAULT_PASSAGE_CHARACTERS) -> list[str]:
    """Text as passages, in reading order.

    Blocks are packed together up to `max_characters`, but a heading always starts a passage:
    what follows a heading is what the heading is about, and joining it to the previous
    section is exactly the mixing this module exists to prevent.
    """
    if not text or not text.strip():
        return []

    passages: list[str] = []
    current = ""
    for block in _blocks(text):
        starts_section = bool(HEADING_PATTERN.match(block))
        if current and (starts_section or len(current) + len(block) + 2 > max_characters):
            passages.append(current)
            current = ""
        if len(block) > max_characters:
            if current:
                passages.append(current)
                current = ""
            pieces = _divide(block, max_characters)
            passages.extend(pieces[:-1])
            current = pieces[-1]
            continue
        current = f"{current}\n\n{block}" if current else block

    if current:
        # A short tail carries little on its own; give it back to the passage it came from.
        if passages and len(current) < MINIMUM_PASSAGE_CHARACTERS \
                and not HEADING_PATTERN.match(current) \
                and len(passages[-1]) + len(current) + 2 <= max_characters:
            passages[-1] = f"{passages[-1]}\n\n{current}"
        else:
            passages.append(current)
    return passages
