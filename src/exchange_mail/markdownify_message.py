"""A message body as content: structure kept, presentation thrown away.

The pair to `markdownify_attachment`, which does the same job to an attached document. Both turn
something meant for a human's eyes into something worth spending an agent's context on.

What survives is what carries meaning — tables with their rows and columns, headings, lists, links.
What goes is everything about how it looked: colours, fonts, sizes, alignment, and the layout tables
mail clients emit to position things (FR-002).
"""

import logging
import re

from bs4 import BeautifulSoup, Comment
from markdownify import markdownify

log = logging.getLogger("exchange_mail")

#: Elements whose text is machinery rather than message. `style` and `script` are obvious; `head`
#: carries the same and is not always where a mail client puts it.
NOISE_TAGS = ("script", "style", "head", "meta", "link")

#: Keep only local images rewritten by the collector. External images can track views.
KEPT_IMAGE_SOURCE = re.compile(r"^(?!cid:|data:|https?:)\S", re.I)


#: Insert newlines at block boundaries, preserving inline text.
LINE_ENDING_TAGS = (
    "p", "div", "tr", "li", "h1", "h2", "h3", "h4", "h5", "h6",
    "blockquote", "table", "ul", "ol", "pre", "hr",
)


def to_plain_text(body_html: str) -> str:
    """A body as plain text: no markup at all, one line per paragraph, no blank lines.

    The pair to `to_content`, for a reader that wants the words and none of the syntax — not
    even Markdown's. A menu bar drawing a meeting on a timeline is such a reader: it has no
    renderer, so `**bold**` and `[text](url)` would be shown as written.
    """
    if not body_html.strip():
        return ""
    try:
        soup = BeautifulSoup(body_html, "lxml")
        for comment in soup.find_all(string=lambda text: isinstance(text, Comment)):
            comment.extract()
        for tag in soup(NOISE_TAGS):
            tag.decompose()
        for linebreak in soup("br"):
            # Replaced rather than appended to: `br` is void, so nothing inside it is text.
            linebreak.replace_with("\n")
        for tag in soup(LINE_ENDING_TAGS):
            tag.append("\n")
        return _as_lines(soup.get_text(""))
    except Exception as error:  # noqa: BLE001 — any parser failure, and the body is still wanted
        log.warning("could not read an HTML body as plain text: %s", error)
        return _as_lines(_plain_fallback(body_html))


def to_content(body_html: str, body_text: str) -> str:
    """The message body as content, from its HTML if it has one and its text otherwise.

    Which source was used is not recorded: it is not the agent's concern, and the raw bodies are
    still in the store for anyone who needs to know (FR-003).
    """
    if body_html.strip():
        return _from_html(body_html)
    return body_text.strip()


def _from_html(body_html: str) -> str:
    """Convert, and return the HTML's own text if conversion fails.

    A converter failure costs tidiness. It must never cost content, so the fallback is the text the
    parser can still see rather than nothing at all.
    """
    try:
        soup = BeautifulSoup(body_html, "lxml")
        # HTML comments can contain stylesheets that would leak into the text.
        for comment in soup.find_all(string=lambda text: isinstance(text, Comment)):
            comment.extract()
        for tag in soup(NOISE_TAGS):
            tag.decompose()
        for image in soup("img"):
            # `alt` is what the sender's client called the picture, and markdownify carries it
            # into the link text, where it is the only description a reader gets.
            if not KEPT_IMAGE_SOURCE.match(str(image.get("src") or "")):
                image.decompose()
        converted = markdownify(str(soup), heading_style="ATX")
    except Exception as error:  # noqa: BLE001 — any parser failure, and the body is still wanted
        log.warning("could not convert an HTML body: %s", error)
        return _plain_fallback(body_html)

    return _without_blank_runs(converted)


def _plain_fallback(body_html: str) -> str:
    """The visible text of an HTML body, for when conversion itself failed."""
    try:
        return BeautifulSoup(body_html, "lxml").get_text("\n").strip()
    except Exception:  # noqa: BLE001 — nothing left to try; the raw body is still in the store
        return body_html.strip()


def _as_lines(text: str) -> str:
    """One line per paragraph, with the indentation HTML was written with thrown away.

    Blank lines go entirely rather than collapsing to one: mail HTML is full of empty
    paragraphs and spacer cells, and a reader that joins paragraphs with a single newline
    has no use for the gaps between them.
    """
    return "\n".join(line for line in (line.strip() for line in text.splitlines()) if line)


def _without_blank_runs(content: str) -> str:
    """Collapse the empty lines conversion leaves behind.

    Mail HTML is full of empty paragraphs and spacer cells, and each becomes a blank line. They cost
    an agent tokens and tell it nothing.
    """
    lines = [line.rstrip() for line in content.splitlines()]
    kept: list[str] = []
    for line in lines:
        if line or (kept and kept[-1]):
            kept.append(line)
    return "\n".join(kept).strip()
