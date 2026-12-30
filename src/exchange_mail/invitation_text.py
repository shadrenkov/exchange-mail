"""Separate an invitation's description from its conferencing instructions."""

import re

from . import markdownify_message

CONFERENCE_OPENERS = (
    "meeting id:", "join the meeting now", "join zoom meeting",
    "join with google meet", "join by phone", "sip link:",
)
ONLY_A_LINK = re.compile(r"^\s*https?://\S+\s*$", re.I)

#: How much of an agenda a reader is given. Four thousand characters is about two pages —
#: most readers can open the original event to see the rest.
MAX_DESCRIPTION_CHARACTERS = 4000


def description_of(invitation_html: str) -> str:
    """Keep the agenda and remove standalone links."""
    written = above_the_appended_block(markdownify_message.to_plain_text(invitation_html or ""))
    prose = [line for line in written.splitlines() if not ONLY_A_LINK.match(line)]
    return "\n".join(prose).strip()[:MAX_DESCRIPTION_CHARACTERS]


def above_the_appended_block(written: str) -> str:
    """Everything before the first line that begins the video system's block."""
    kept = []
    for line in written.splitlines():
        if line.strip().lower().startswith(CONFERENCE_OPENERS):
            break
        kept.append(line)
    return "\n".join(kept).strip()
