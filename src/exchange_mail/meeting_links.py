"""What a meeting's joining link is, and where it is allowed to come from.

A pure function of two strings — the «where» field and the invitation's own text — with no
idea that a calendar, a day or an HTTP route exists.

Both of those strings are written by whoever called the meeting, and anybody can call a
meeting. So nothing here trusts them: a host is matched as a host and never as a substring,
and only `https` is followed. Whatever comes out of this module is opened in a browser on
the owner's machine, which is the whole reason it is this strict.
"""

import html
import re
from urllib.parse import urlsplit

#: Hostnames accepted when extracting a link from free-form invitation text.
MEETING_HOSTS = ("teams.microsoft.com", "teams.live.com", "meet.google.com", "zoom.us", "webex.com")

#: An https URL as it occurs in a «where» field or in HTML. It stops at whitespace, at the
#: quote or angle bracket that closes an attribute, and at the brackets a link is often
#: written inside. Only https: a joining link offered unencrypted is not followed.
HTTPS_URL = re.compile(r"https://[^\s<>\"'()\[\]]+")

#: Punctuation that ends the sentence rather than the URL.
SENTENCE_ENDINGS = ".,;:!?»…"


def join_url(location: str, invitation_text: str) -> str:
    """The link for joining this meeting, or `""` when it has none.

    The «where» field is read first and the invitation text second: the field is where an
    organiser puts the link deliberately, while the text is prose that may carry a dozen
    links for reasons of its own.

    Prefer a known meeting host. Otherwise use only the first location URL.
    Invitations often contain unrelated links in the footer.
    """
    in_location = urls_in(location)
    for candidate in (first_meeting_link(in_location), first_meeting_link(urls_in(invitation_text))):
        if candidate:
            return candidate
    return in_location[0] if in_location else ""


def urls_in(text: str) -> list[str]:
    """Every https URL in it, in the order they occur, whether it is HTML or plain text.

    Entities are resolved first, so a URL written `…?a=1&amp;b=2` in an HTML invitation is
    read as the URL it stands for rather than as the markup it was written in.
    """
    unescaped = html.unescape(text or "")
    return [match.group().rstrip(SENTENCE_ENDINGS) for match in HTTPS_URL.finditer(unescaped)]


def first_meeting_link(urls: list[str]) -> str:
    """The first of these URLs on a meeting host, or `""` if none of them does."""
    return next((url for url in urls if is_meeting_host(urlsplit(url).hostname or "")), "")


def is_meeting_host(host: str) -> bool:
    """Match a complete hostname or subdomain to reject lookalike domains."""
    folded = host.lower()
    return any(folded == known or folded.endswith(f".{known}") for known in MEETING_HOSTS)
