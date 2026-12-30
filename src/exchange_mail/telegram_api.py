"""Talking to Telegram: the calls, the formatting rules, and the polling loop.

Everything here is about Telegram and nothing about mail. Given a token it will answer a
person, send them files, split what does not fit, and hold a long poll open until asked to
stop — and it neither knows nor asks what any of it is for. Lift the file into another
project and it works there.

**No bot framework.** The whole surface Telegram needs is seven HTTP calls, made with
`requests` from an ordinary thread. The two obvious libraries are async-first, so either
would put a second concurrency model into a threaded service in order to marshal seven JSON
bodies (research D1).

Escape HTML and check tag nesting with `well_formed` before sending.
Telegram can reject an entire message if its formatting is invalid.
"""

import html
import json
import logging
import random
import re
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath

import requests

log = logging.getLogger(__name__)

API_ROOT = "https://api.telegram.org/bot{token}/{method}"
MESSAGE_CHARACTER_LIMIT = 4096
#: A bot may upload this much. Being told a file is too large is better than a failed upload
#: nobody explains.
DOCUMENT_BYTE_LIMIT = 50 * 1024 * 1024
#: Above this many parts, a caller offering a long form gets the opening plus a file instead.
#: Thirty-four notifications for one message is not reading.
MAX_MESSAGE_PARTS = 8
#: How long Telegram holds an empty poll open before answering. Long enough that an idle bot
#: makes two or three requests a minute, short enough that a stop is acted on promptly.
LONG_POLL_SECONDS = 25
#: Beyond the long poll, so a held-open request is never mistaken for a hung one.
REQUEST_TIMEOUT_SECONDS = LONG_POLL_SECONDS + 15
#: After a network failure. Long enough not to hammer a server that is down, short enough
#: that a passing outage costs one gap rather than the rest of the day.
RETRY_AFTER_SECONDS = 10

PARSE_MODE = "HTML"

#: Maximum characters in one rich message.
RICH_CHARACTER_LIMIT = 40000

#: Telegram counts UTF-8 bytes and rejects the whole message on overflow.
CALLBACK_DATA_LIMIT = 64


class TelegramError(Exception):
    """Telegram refused a call. Carries Telegram's own description, not our guess at it."""


#: How many pictures one rich message carries. Telegram sets no documented limit, so this is
#: ours: past a handful the message is an album with a note attached rather than a letter with
#: illustrations, and every picture is bytes uploaded on a poll cycle.
MAX_INLINE_PHOTOS = 10

#: The largest picture worth inlining. Above this it is still in the store, still listed as an
#: attachment, and still offered as a file — but it is not worth holding up a notification for.
MAX_INLINE_PHOTO_BYTES = 5 * 1024 * 1024


@dataclass(frozen=True)
class InlinePhoto:
    """One picture travelling inside a rich message."""

    #: What the message's HTML calls it: `<img src="tg://photo?id=THIS">`. Telegram allows
    #: `A-Z a-z 0-9 _ -` here and nothing else, which is why it is a counter and not a name.
    reference: str
    filename: str
    content: bytes


class PhotoAlbum:
    """The pictures a message body refers to, gathered as its markdown is converted.

    A rich message names a picture with `tg://photo?id=...` and carries the bytes beside it in
    the same multipart request. That is the only way this service can show one inline: the
    alternative Telegram offers is a media URL it fetches itself, and the only URL here is on
    the loopback interface, where Telegram cannot reach (the same wall `send_photo_group` ran
    into).

    One entry per distinct path, so a picture used twice is uploaded once.
    """

    def __init__(self, load, limit: int = MAX_INLINE_PHOTOS):
        #: path -> bytes, or None where the file is gone. Injected rather than read here: this
        #: module knows Telegram and nothing about where this service keeps its attachments.
        self._load = load
        self._limit = limit
        self.photos: list[InlinePhoto] = []
        self._references: dict[str, str] = {}

    def reference(self, path: str) -> str | None:
        """The id to write into the message for this picture, or None if it cannot be sent."""
        if path in self._references:
            return self._references[path]
        if len(self.photos) >= self._limit:
            return None
        content = self._load(path)
        if not content or len(content) > MAX_INLINE_PHOTO_BYTES:
            return None
        reference = f"photo{len(self.photos)}"
        self.photos.append(InlinePhoto(reference, PurePosixPath(path).name, content))
        self._references[path] = reference
        return reference


def _callback_data_of(message: dict) -> list[str]:
    """Every `callback_data` on a message, from both places Telegram keeps buttons.

    A rich message can carry buttons written into its HTML — they come back under
    `rich_message.blocks[].buttons[]` — and buttons attached beneath it, which come back under
    `reply_markup.inline_keyboard`. Verified live against the owner's own bot: a reply to a
    card carried both (research D7).

    This is how a reply says which mail it means, and it is deliberately the only way: the
    buttons are on the card already, so nothing has to be written down when one is sent.
    """
    found = []
    for block in ((message.get("rich_message") or {}).get("blocks") or []):
        for button in (block.get("buttons") or []):
            if isinstance(button, dict) and button.get("callback_data"):
                found.append(button["callback_data"])
    for row in ((message.get("reply_markup") or {}).get("inline_keyboard") or []):
        for button in row:
            if isinstance(button, dict) and button.get("callback_data"):
                found.append(button["callback_data"])
    return found


def escape_html(text: str) -> str:
    """Escape the three characters Telegram's HTML mode reserves.

    `html.escape` with quotes left alone: Telegram parses attribute quoting itself and
    escaping quotes in body text would put `&quot;` in front of the reader.
    """
    return html.escape(text or "", quote=False)


#: Where a part may end, best first: a blank line, then a line break, then a sentence.
#: Splitting mid-word is the last resort and never preferred.
_SPLIT_BOUNDARIES = ("\n\n", "\n", ". ")
#: `<b>`, `</i>`, `<a href="…">`, `<tg-button-row>`. The hyphen is not decoration: Telegram's
#: own elements are all hyphenated, and a name pattern of `\w+` silently truncated
#: `</tg-button>` to `</tg>` — which the parser then refused, taking every inline button in
#: the message with it.
_TAG = re.compile(r"<(/?)([\w-]+)([^>]*)>")
#: Tags Telegram treats as self-contained; nothing needs closing after them. `img` is one:
#: closed as a pair it becomes `<img ...></img>`, and the stray close is markup Telegram did
#: not ask for in a message it may refuse whole.
_VOID_TAGS = frozenset({"br", "img", "hr"})


def split_for_telegram(text: str, limit: int = MESSAGE_CHARACTER_LIMIT) -> list[str]:
    """One message's text as the parts Telegram will accept, each marked `1/3`.

    Splitting prefers a paragraph boundary, then a line, then a sentence, and only cuts a
    word when a single line is longer than the whole limit.

    Tags open at a cut are closed at the end of the part and reopened at the start of the
    next. Without that, a message split inside `<b>` would leave Telegram parsing an
    unclosed tag and reject the part.
    """
    if len(text) <= limit:
        return [text]

    # Reserved for the `\n\n1/12` marker added at the end. Twelve characters covers three
    # digits either side, which is far more parts than any real message produces.
    body_limit = limit - 12
    parts: list[str] = []
    open_tags: list[str] = []
    remaining = text
    while remaining:
        reopened = "".join(open_tags)
        if len(reopened) + len(remaining) <= body_limit:
            parts.append(reopened + remaining)
            break
        chunk, remaining = _cut_at_boundary(remaining, body_limit - len(reopened))
        chunk = reopened + chunk
        chunk, open_tags = _close_open_tags(chunk)
        parts.append(chunk)

    total = len(parts)
    # Each part made well formed on its own: a part is a whole message to Telegram, and one
    # whose tags do not nest is refused outright. The final part goes through this too —
    # what was reopened at its start is closed at its end by the same rule.
    return [
        f"{well_formed(part)}\n\n{number}/{total}" for number, part in enumerate(parts, 1)
    ]


def _cut_at_boundary(text: str, limit: int) -> tuple[str, str]:
    """The longest prefix within `limit` that ends somewhere a reader would pause."""
    window = text[:limit]
    for boundary in _SPLIT_BOUNDARIES:
        cut = window.rfind(boundary)
        # Past halfway, or the "boundary" is so early that the part would be mostly empty
        # and the message would take twice as many parts as it needs.
        if cut > limit // 2:
            return text[:cut].rstrip(), text[cut:].lstrip()
    cut = _outside_a_tag(text, limit)
    return text[:cut], text[cut:]


def _outside_a_tag(text: str, cut: int) -> int:
    """The cut moved back out of a tag, if it landed inside one.

    A long URL has no paragraph, line or sentence boundary in it, so the last-resort cut is
    the one that lands mid-tag — splitting `<a href="…` in half and leaving a bare `<` at
    the end of one part and an orphan `</a>` in the next.

    Returns at least 1. A tag longer than the whole limit cannot be kept intact by moving
    backwards — there is nowhere to move to — and refusing to make progress would be an
    endless loop. That case cuts where it must: the fragment stops being markup, `well_formed`
    drops the orphan that follows, and a link of four thousand characters was not going to be
    usable either way.
    """
    opened = text.rfind("<", 0, cut)
    if opened > text.rfind(">", 0, cut) and opened > 0:
        return opened
    return cut


def _close_open_tags(chunk: str) -> tuple[str, list[str]]:
    """Close whatever this part left open, and say what to reopen in the next one.

    The reopening form is kept verbatim — `<a href="…">` must come back with its href, or
    the continuation would be a link to nowhere.
    """
    open_tags: list[str] = []
    for closing, name, attributes in _TAG.findall(chunk):
        if name in _VOID_TAGS:
            continue
        if closing:
            for index in range(len(open_tags) - 1, -1, -1):
                if open_tags[index].startswith(f"<{name}"):
                    del open_tags[index]
                    break
        else:
            open_tags.append(f"<{name}{attributes}>")
    closing_tags = "".join(
        f"</{tag[1:].split(' ')[0].rstrip('>')}>" for tag in reversed(open_tags)
    )
    return chunk + closing_tags, open_tags


#: Markdown produced by `markdownify_message`, turned into the small tag set Telegram
#: renders. Applied to text that has already been escaped, so these patterns can never
#: match a `<` a sender wrote.
_MARKDOWN_HEADING = re.compile(r"^#{1,6}\s+(.+)$", re.M)
#: Emphasis pairs within one line. Prose written by people uses `*` as a footnote marker,
#: and without the line bound those strays pair across paragraphs, producing
#: emphasis nobody wrote and, worse, tags that interleave.
_MARKDOWN_BOLD = re.compile(r"\*\*(\S(?:[^*\n]*\S)?)\*\*")
_MARKDOWN_ITALIC = re.compile(r"(?<![\w*])[*_](\S(?:[^*_\n]*\S)?)[*_](?![\w*])")
_MARKDOWN_CODE = re.compile(r"`([^`\n]+)`")
_MARKDOWN_LINK = re.compile(r"\[([^\]\n]+)\]\((https?://[^)\s]+)\)")
#: An image, which must be matched before the link pattern above: `![alt](path)` is a link
#: pattern with a `!` in front of it, and matched as one it would leave the `!` behind and
#: point a reader at a path they cannot open.
_MARKDOWN_IMAGE = re.compile(r"!\[([^\]\n]*)\]\(([^)\n]+)\)")
_MARKDOWN_RULE = re.compile(r"^\s*([-*_])\1{2,}\s*$", re.M)
#: A run of table rows. Telegram has no table, and a wrapped one is unreadable, so the block
#: is kept monospaced and allowed to scroll sideways instead of reflowing into nonsense.
_MARKDOWN_TABLE = re.compile(r"(?:^\|.*\|\s*$\n?){2,}", re.M)


def markdown_to_telegram_html(text: str, photos: "PhotoAlbum | None" = None) -> str:
    """Message content as Telegram will render it.

    The store already holds readable markdown — that is what feature 006 built — so this is
    a translation between two small formats and not a parser. What Telegram cannot show
    (tables) is preserved as monospace rather than flattened, because a wrapped table is
    worse than a scrollable one.
    """
    rendered = escape_html(text)
    # Blank lines either side, so the block below lays it out on its own rather than folding
    # it into whatever paragraph it happened to touch.
    rendered = _MARKDOWN_TABLE.sub(
        lambda block: f"\n\n<pre>{block.group(0).rstrip()}</pre>\n\n", rendered
    )
    rendered = _MARKDOWN_RULE.sub("— — —", rendered)
    rendered = _MARKDOWN_HEADING.sub(r"<b>\1</b>", rendered)
    rendered = _MARKDOWN_IMAGE.sub(lambda found: _as_photo(found, photos), rendered)
    rendered = _MARKDOWN_LINK.sub(r'<a href="\2">\1</a>', rendered)
    rendered = _MARKDOWN_BOLD.sub(r"<b>\1</b>", rendered)
    rendered = _MARKDOWN_ITALIC.sub(r"<i>\1</i>", rendered)
    rendered = _MARKDOWN_CODE.sub(r"<code>\1</code>", rendered)
    return well_formed(_as_blocks(rendered.strip()))


def _as_photo(found, photos: "PhotoAlbum | None") -> str:
    """A markdown image as the picture itself, where the picture can be sent.

    Where it cannot — no album, the file gone, too many already — nothing is written. The
    alternative is leaving `![](path)` in the message, a path the reader has no way to open;
    the picture is still listed among the attachments either way.
    """
    path = html.unescape(found.group(2)).strip()
    reference = photos.reference(path) if photos is not None else None
    return f'<img src="tg://photo?id={reference}">' if reference else ""


#: Blocks that stand on their own and must not be folded into a paragraph: a table kept as
#: monospace, and a picture. Telegram is explicit that images "can be specified only as
#: separate media blocks", so an `<img>` left inside a `<p>` is a message it refuses.
_PREFORMATTED = re.compile(r"<pre>.*?</pre>|<img [^>]*>", re.S)


def _as_blocks(rendered: str) -> str:
    """Text laid out so that it reads the way it was written.

    A rich message is compiled from HTML, where a newline in the source is whitespace:
    use `<br>` to preserve explicit breaks.

    One paragraph holding the breaks, rather than a `<p>` per paragraph. Two paragraph blocks
    render against each other with no blank line between them — measured, not assumed — so
    the paragraphs of a message ran together even once the lines within them did not. Inside
    a single block, `<br><br>` is a blank line and the shape of the text survives.

    Preformatted text is lifted out, because a table is a block of its own and must not be
    folded into the prose around it.
    """
    kept: list[str] = []

    def set_aside(found):
        kept.append(found.group(0))
        return f"\x00{len(kept) - 1}\x00"

    rendered = _PREFORMATTED.sub(set_aside, rendered)
    written = "<p>" + rendered.strip().replace("\n", "<br>") + "</p>" if rendered.strip() else ""
    for index, block in enumerate(kept):
        # Out of the paragraph entirely: `</p><pre>…</pre><p>` rather than a block inside one.
        # The breaks either side go with it — a block provides its own separation, and the
        # blank lines that marked it off in the source would otherwise be left behind as gaps.
        written = re.sub(rf"(?:<br>)*\x00{index}\x00(?:<br>)*", f"</p>{block}<p>", written)
    return _TRAILING_EMPTY.sub("", written)


#: `<p></p>`, or one holding nothing but breaks. Left behind wherever a block was lifted out
#: of the prose, and Telegram renders each as a blank line nobody asked for.
_TRAILING_EMPTY = re.compile(r"<p>(?:<br>)*</p>")


def well_formed(html: str) -> str:
    """The same markup, guaranteed to nest properly.

    Telegram refuses a whole message whose tags interleave — `<b><i>x</b>` fails outright and
    the entire card disappears. Repair tags after applying formatting patterns.

    A tag closed out of order closes what is open above it and reopens it afterwards, which
    is what a browser does with the same input and preserves the emphasis actually intended.
    Anything still open at the end is closed.
    """
    out: list[str] = []
    open_tags: list[tuple[str, str]] = []  # (name, the opening tag verbatim)
    position = 0
    for found in _TAG.finditer(html):
        out.append(html[position : found.start()])
        position = found.end()
        closing, name, attributes = found.groups()
        if name in _VOID_TAGS:
            out.append(found.group(0))
        elif not closing:
            open_tags.append((name, found.group(0)))
            out.append(found.group(0))
        elif any(opened == name for opened, _ in open_tags):
            # Close everything opened after it, close it, and open those again.
            reopened = []
            while open_tags[-1][0] != name:
                above, opening = open_tags.pop()
                out.append(f"</{above}>")
                reopened.append((above, opening))
            open_tags.pop()
            out.append(f"</{name}>")
            for above, opening in reversed(reopened):
                open_tags.append((above, opening))
                out.append(opening)
        # A closing tag for nothing that is open is dropped: there is nothing it could close.
    out.append(html[position:])
    out.extend(f"</{name}>" for name, _opening in reversed(open_tags))
    return "".join(out)


def shorten(text: str, limit: int) -> str:
    """A subject or a name cut to fit a button, ending in a word wherever it can."""
    text = " ".join((text or "").split())
    if len(text) <= limit:
        return text
    cut = text[: limit - 1]
    space = cut.rfind(" ")
    return (cut[:space] if space > limit // 2 else cut).rstrip() + "…"


class TelegramClient:
    """One bot's connection to Telegram: what it can say, and who it will listen to.

    Holds the token, the accounts allowed to use this bot, and the update cursor. Everything
    above the raw calls is here because every bot needs it and none of it is about any
    particular bot's subject: splitting what does not fit, offering a long answer as a file,
    refusing strangers in silence, and surviving a network that comes and goes.

    `call` is injectable, which is what lets a bot be tested without a network at all.
    """

    def __init__(self, token: str, allowed_accounts=(), name: str = "telegram", call=None):
        self._token = token
        self.name = name
        #: Who may use *this* bot. Per client, so being allowed on one grants nothing on
        #: another. Empty means nobody, never everyone: read the other way, an unfilled
        #: allow-list would hand whatever this bot serves to whoever found it.
        self.allowed_accounts = tuple(allowed_accounts)
        self._call = call or self._post_to_telegram
        self._offset: int | None = None

    def __repr__(self) -> str:
        """Partial on purpose: the token is a credential and this object reaches tracebacks."""
        return f"TelegramClient(name={self.name!r})"

    def _post_to_telegram(self, method: str, payload: dict, files: dict | None = None):
        url = API_ROOT.format(token=self._token, method=method)
        try:
            if files:
                response = requests.post(
                    url, data=payload, files=files, timeout=REQUEST_TIMEOUT_SECONDS
                )
            else:
                response = requests.post(url, json=payload, timeout=REQUEST_TIMEOUT_SECONDS)
        except requests.RequestException as error:
            # The text quotes the URL, and the token is part of the URL.
            raise TelegramError(f"{method}: {str(error).replace(self._token, '***')}") from None
        body = self._decoded(response, method)
        if not body.get("ok"):
            raise TelegramError(f"{method}: {body.get('description', 'refused, no reason given')}")
        return body.get("result")

    @staticmethod
    def _decoded(response, method: str) -> dict:
        """Telegram's own words for a failure, or the HTTP status when it did not speak."""
        try:
            return response.json()
        except ValueError:
            raise TelegramError(f"{method}: HTTP {response.status_code}") from None

    def get_updates(self, offset: int | None, timeout: int = LONG_POLL_SECONDS):
        payload = {"timeout": timeout}
        if offset is not None:
            payload["offset"] = offset
        return self._call("getUpdates", payload) or []

    def drafting(self, chat_id: int) -> "Draft":
        """A message this bot will write a piece at a time."""
        return Draft(self, chat_id)

    def send_rich(self, chat_id: int, html: str, buttons=None, inline_buttons=None,
                  draft_id: int | None = None, photos: "list[InlinePhoto] | None" = None,
                  reply_to: int | None = None):
        """A rich message: HTML compiled by Telegram into headings, quotes and lists.

        `sendRichMessage` takes HTML far beyond what `sendMessage` parses — `<h1>` becomes a
        heading, `<mark>` a highlight, `<blockquote expandable>` a block the reader unfolds,
        `<hr>` a divider, `<ul>` a list — and it carries forty thousand characters rather
        than four thousand. All of that was measured against the live API rather than assumed.
        """
        # A bare newline is whitespace in HTML, so text written as lines — a status report,
        # a help screen — arrived as one run-on paragraph. Everything that lays itself out in
        # blocks joins with no newline at all, so any left here was meant as a line break.
        html = html.replace("\n", "<br>")
        if inline_buttons:
            html += buttons_html(inline_buttons)
        rich: dict = {"html": well_formed(html)}
        files = None
        if photos:
            # Each `tg://photo?id=X` in the HTML is answered here by an entry whose id is X,
            # pointing at a part of this same multipart request. Telegram never fetches
            # anything: the bytes are already in its hands when it parses the message.
            rich["media"] = [
                {"id": photo.reference,
                 "media": {"type": "photo", "media": f"attach://{photo.reference}"}}
                for photo in photos
            ]
            files = {photo.reference: (photo.filename, photo.content) for photo in photos}
        payload = {
            "chat_id": chat_id,
            "rich_message": json.dumps(rich, ensure_ascii=False),
        }
        if reply_to is not None:
            # So an explanation of what went wrong sits under the message it is about.
            payload["reply_parameters"] = json.dumps({"message_id": reply_to})
        if draft_id is not None:
            # Names the draft this message completes, so the reader sees it settle rather
            # than a second message arriving beneath the one they were watching.
            payload["draft_id"] = draft_id
        payload.update(_markup(buttons))
        return self._call("sendRichMessage", payload, files) if files \
            else self._call("sendRichMessage", payload)

    def send_photo_group(self, chat_id: int, files: list[tuple[str, bytes]], caption: str = ""):
        """Several images as one collage rather than as a stack of file attachments.

        `sendMediaGroup`, uploaded from disk: a rich message's `<tg-collage>` takes image URLs
        and Telegram fetches them itself, which cannot work here — the only URL this service
        offers is on the loopback interface, where Telegram cannot reach it.
        """
        media = [{"type": "photo", "media": f"attach://p{index}"} for index in range(len(files))]
        if caption:
            media[0]["caption"] = caption
        return self._call(
            "sendMediaGroup",
            {"chat_id": chat_id, "media": json.dumps(media, ensure_ascii=False)},
            files={f"p{index}": file for index, file in enumerate(files)},
        )

    def typing(self, chat_id: int) -> None:
        """Show that the bot is composing an answer.

        Telegram clears it after a few seconds or when a message arrives, so it is sent at
        the start of anything that reaches Exchange — a calendar read takes the better part
        of a second uncached, and silence for that long looks like a bot that died.
        """
        try:
            self._call("sendChatAction", {"chat_id": chat_id, "action": "typing"})
        except TelegramError:
            # Cosmetic. It is never worth failing an answer over the notice that it is coming.
            pass

    def send_message(self, chat_id: int, text: str, buttons=None):
        payload = {"chat_id": chat_id, "text": well_formed(text), "parse_mode": PARSE_MODE}
        payload.update(_markup(buttons))
        return self._call("sendMessage", payload)

    def edit_message(self, chat_id: int, message_id: int, text: str, buttons=None):
        payload = {
            "chat_id": chat_id,
            "message_id": message_id,
            "text": well_formed(text),
            "parse_mode": PARSE_MODE,
        }
        payload.update(_markup(buttons))
        return self._call("editMessageText", payload)

    def answer_callback(self, callback_id: str, text: str | None = None):
        payload = {"callback_query_id": callback_id}
        if text:
            payload["text"] = text
        return self._call("answerCallbackQuery", payload)

    def send_document(self, chat_id: int, file_path, caption: str | None = None, content=None):
        """A file from disk, or one built in memory when `content` is given.

        Both, because the two kinds of file this bot sends are genuinely different: an
        attachment exists on disk already, and a long message is text that never should.
        """
        payload = {"chat_id": chat_id}
        if caption:
            payload["caption"] = caption
        if content is not None:
            return self._call("sendDocument", payload, files={"document": (str(file_path), content)})
        file_path = Path(file_path)
        with open(file_path, "rb") as document:
            return self._call(
                "sendDocument", payload, files={"document": (file_path.name, document)}
            )

    # --- What a bot actually does with those calls ----------------------------------------

    def say(self, chat_id: int, text: str, buttons=None, long_form=None, attached=None,
            draft_id: int | None = None, photos: "list[InlinePhoto] | None" = None,
            reply_to: int | None = None) -> None:
        """Send one answer, as however many messages Telegram needs to carry it.

        Buttons go on the last part: they act on the whole answer, and the end is where a
        reader looking for the next step will be.

        `long_form` is a (filename, text) pair offered by callers whose answer can be
        arbitrarily long. Past `MAX_MESSAGE_PARTS` the opening is sent and the rest arrives
        as that file — thirty-four notifications for one message is not reading, and a
        message that size is a document.

        Never raises. A bot that died on a refused send would be a bot that is reliably
        absent after the first outage.
        """
        if not (text or "").strip():
            # Telegram refuses an empty message, and a caller with nothing to say is a bug
            # here rather than something the reader should be told about.
            log.warning("telegram %s: asked to send an empty message", self.name)
            return
        if len(text) <= RICH_CHARACTER_LIMIT:
            try:
                # Inline buttons sit in the text itself, where they can follow each entry of
                # a listing rather than all pile up at the end. The fallback below cannot do
                # that, so there they go back to being an attached keyboard.
                inline = buttons if isinstance(buttons, list) else None
                # `attached` is a keyboard under the message rather than markup inside it.
                # A long message is cut off before its end, and an inline button at the
                # bottom would be cut off with it.
                self.send_rich(chat_id, text, attached or (None if inline else buttons),
                               inline_buttons=inline, draft_id=draft_id, photos=photos,
                               reply_to=reply_to)
                return
            except TelegramError as error:
                # Falling back to the plain path rather than losing the answer. Worth a line,
                # because a rich message refused is usually markup this code produced.
                log.warning("telegram %s: rich message refused — %s", self.name, error)

        parts = split_for_telegram(text)
        if long_form and len(parts) > MAX_MESSAGE_PARTS:
            filename, whole = long_form
            self._say_opening_and_file(chat_id, parts[0], filename, whole, len(parts),
                                       buttons, attached)
            return
        for index, part in enumerate(parts):
            last = index == len(parts) - 1
            try:
                # Both, where both exist: the way back and the step along the thread are
                # different questions and one must not silently replace the other.
                self.send_message(chat_id, part, _together(attached, buttons) if last else None)
            except TelegramError as error:
                log.warning("telegram %s: send failed — %s", self.name, error)
                return
        if photos:
            # `sendMessage` cannot carry a picture inside the text, so on this path they
            # follow the words as a collage. Out of place rather than out of the message:
            # a reader who was sent a letter about a table should still see the table.
            try:
                self.send_photo_group(chat_id, [(p.filename, p.content) for p in photos])
            except TelegramError as error:
                log.warning("telegram %s: pictures not sent — %s", self.name, error)

    def _say_opening_and_file(self, chat_id, opening, filename, whole, part_count,
                              buttons=None, attached=None) -> None:
        """The beginning in the chat, and the whole thing as a file to open.

        Built in memory and never written to disk: a temporary file would be one more thing
        to create, name and clean up.
        """
        # The buttons ride on the opening. Dropping them here is how a message long enough
        # to need a file lost its way back and its step along the conversation.
        self.say(chat_id, opening, buttons, attached=attached)
        try:
            self.send_document(
                chat_id,
                filename,
                content=whole.encode("utf-8"),
                caption=f"Full text attached to avoid sending {part_count} messages.",
            )
        except TelegramError as error:
            log.warning("telegram %s: long answer not sent as a file — %s", self.name, error)
            # Falling back to the stream of parts: half an answer is worse than an
            # inconvenient whole one.
            for part in split_for_telegram(whole):
                self.say(chat_id, part)

    def offer_text_as_file(self, chat_id: int, filename: str, text: str, caption: str = "") -> bool:
        """Text as a file to open, built in memory and never written to disk."""
        try:
            self.send_document(chat_id, filename, caption=caption or None,
                               content=text.encode("utf-8"))
            return True
        except TelegramError as error:
            log.warning("telegram %s: text not sent as a file — %s", self.name, error)
            return False

    def offer_file(self, chat_id: int, file_path: Path, caption: str = "") -> bool:
        """Send a file from disk. False, with a line in the log, if it could not go."""
        try:
            self.send_document(chat_id, file_path, caption=caption or None)
            return True
        except TelegramError as error:
            log.warning("telegram %s: file not sent — %s", self.name, error)
            return False

    def may_use(self, account_id: int) -> bool:
        """Whether this account may use this bot.

        An account that may not learns nothing at all — not what the service is, not what it
        serves, not whether the bot is in use. Silence is the answer, because any reply
        would confirm that something is here. The attempt is logged for the operator.
        """
        if account_id in self.allowed_accounts:
            return True
        log.warning(
            "telegram %s: refused account %s, not on its allow-list", self.name, account_id
        )
        return False

    def poll(self, stop_requested, on_text, on_button, commands=None, between_polls=None) -> None:
        """Long-poll until asked to stop, handing each update to one of two callbacks.

        `on_text(chat_id, text, message_id, replied_to)` for something typed or a menu
        tapped — `replied_to` holding the `callback_data` of every button on the message
        this one replies to, empty when it replies to nothing. `on_button(chat_id, data,
        answer)` for an inline button, with a one-shot acknowledgement to call. Neither
        sees an update, a callback id, an offset or an account that should not be here.

        Every failure is logged and retried. Only `stop_requested` ends the loop: a bot that
        exits on the first refused request is a bot that is reliably absent after the first
        outage, which is worse than one that is briefly quiet.
        """
        if commands:
            try:
                self.set_my_commands(commands)
            except TelegramError as error:
                # Not fatal: the list is a convenience and every command can still be typed.
                # Being told matters, because a wrong token fails here first.
                log.warning("telegram %s: command list not set — %s", self.name, error)

        log.info("telegram %s: listening", self.name)
        while not stop_requested.is_set():
            try:
                if between_polls:
                    between_polls()
                for update in self.get_updates(self._offset):
                    self._offset = update["update_id"] + 1
                    self._deliver(update, on_text, on_button)
                if between_polls:
                    between_polls()
            except TelegramError as error:
                log.warning("telegram %s: %s", self.name, error)
                stop_requested.wait(RETRY_AFTER_SECONDS)
            except Exception as error:  # noqa: BLE001 — one bad update must not end the bot
                log.exception("telegram %s: update failed — %s", self.name, error)
        log.info("telegram %s: stopped", self.name)

    def _deliver(self, update: dict, on_text, on_button) -> None:
        """One update, reduced to what a handler needs, or dropped."""
        if "callback_query" in update:
            tapped = update["callback_query"]
            account_id = (tapped.get("from") or {}).get("id")
            chat_id = ((tapped.get("message") or {}).get("chat") or {}).get("id")
            if account_id is None or chat_id is None or not self.may_use(account_id):
                return
            # Every tap is acknowledged exactly once, and the handler chooses when. Until
            # the acknowledgement returns Telegram spins on the button, which is the wrong
            # signal for a tap that only opens a message and the right one for a tap that
            # writes to Exchange and must report what happened (research D9). So the handler
            # is handed a one-shot `answer`: call it first to stop the spinner, or call it
            # last with a notice — and if it calls neither, the tap is answered here.
            answered = False

            def answer(text: str | None = None) -> None:
                nonlocal answered
                if answered:
                    return
                answered = True
                try:
                    self.answer_callback(tapped["id"], text)
                except TelegramError as error:
                    log.warning("telegram %s: tap not acknowledged — %s", self.name, error)

            # A tap carries no moment of its own — the `date` beside it is the message the
            # button sits on — so the line's own time, when it arrived, is all there is.
            log.info("telegram %s: received a tap", self.name)
            on_button(chat_id, tapped.get("data") or "", answer)
            answer()
            return

        message = update.get("message") or {}
        account_id = (message.get("from") or {}).get("id")
        chat_id = (message.get("chat") or {}).get("id")
        text = (message.get("text") or "").strip()
        if account_id is None or chat_id is None:
            return
        replied_to = _callback_data_of(message.get("reply_to_message") or {})
        # A reply is delivered even with no text — a photo, a file — because "you replied to
        # a message but sent nothing to send" is an answer the caller must be able to give.
        # Anything else with no text is still nothing to route.
        if not text and not replied_to:
            return
        if self.may_use(account_id):
            self._log_received(message, "reply" if replied_to else "message")
            on_text(chat_id, text, message.get("message_id"), replied_to)

    def _log_received(self, message: dict, kind: str) -> None:
        """One line per message received, with the moment Telegram stamped on it.

        The line's own time is when the bot got the message, so the two together say where a
        late answer lost its time: before the bot heard of the message, or after. Without it,
        a reply handed to the bot an hour late and one handed to it a second after it was
        written looked the same — an hour of silence in the log fitted both. The text is never
        written: it is the owner's mail or the owner's search.
        """
        sent_at = message["date"]
        log.info(
            "telegram %s: received %s %s, sent at %s — %d s ago",
            self.name, kind, message.get("message_id"),
            datetime.fromtimestamp(sent_at, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            round(time.time() - sent_at),
        )

    def react(self, chat_id: int, message_id: int, emoji: str) -> None:
        """Put one reaction on a message, replacing whatever was there.

        Only Telegram's standard set is allowed to a bot — verified live: `✅`, `❌` and `⚠️`
        come back `REACTION_INVALID`, while `👍`, `👎` and `🤔` are accepted (research D8).
        """
        self._call("setMessageReaction", {
            "chat_id": chat_id,
            "message_id": message_id,
            "reaction": json.dumps([{"type": "emoji", "emoji": emoji}]),
        })

    def identity(self):
        """Return metadata for the configured bot."""
        return self._call("getMe", {})

    def set_my_commands(self, commands: list[dict]):
        return self._call("setMyCommands", {"commands": commands})


# --- Above the raw calls ------------------------------------------------------------------
#
# Everything a bot does that is not about its subject. A caller here supplies the words and
# gets back none of the machinery.


class Draft:
    """A message written in front of the reader, a piece at a time.

    Telegram calls this a draft: successive `sendRichMessageDraft` calls under one `draft_id`
    replace what is on the screen, and a final `sendRichMessage` with the same id turns it
    into an ordinary message. The id is chosen here — nothing is returned to carry.

    Worth it wherever an answer takes long enough to look like nothing happening. A drafted
    answer says what it is doing while it does it, which is a different thing from a typing
    notice: it is the answer itself, arriving.

    Every update is swallowed on failure. A draft is how an answer looks on the way, and
    losing that is never worth losing the answer.
    """

    def __init__(self, client, chat_id: int):
        self.client = client
        self.chat_id = chat_id
        self.draft_id = random.getrandbits(31)

    def show(self, html: str) -> None:
        """Put the answer so far in front of the reader."""
        try:
            self.client._call("sendRichMessageDraft", {
                "chat_id": self.chat_id,
                "draft_id": self.draft_id,
                "rich_message": json.dumps({"html": well_formed(html)}, ensure_ascii=False),
            })
        except TelegramError as error:
            log.info("telegram %s: draft not shown — %s", self.client.name, error)

    def finish(self, html: str, buttons=None, attached=None) -> None:
        """Turn what is on the screen into the answer, and hand the reader its buttons."""
        self.client.say(self.chat_id, html, buttons, attached=attached, draft_id=self.draft_id)


class RateLimit:
    """How often something may happen, counted over the last minute.

    Held in memory and deliberately not persisted: a restart is not a reason to have been
    quiet. One of these per bot, so one busy destination cannot silence another.
    """

    def __init__(self, per_minute: int):
        self.per_minute = per_minute
        self._moments: list[float] = []

    def take(self) -> bool:
        """Record one and return True, or return False because the allowance is spent."""
        now = time.monotonic()
        self._moments = [moment for moment in self._moments if now - moment < 60]
        if len(self._moments) >= self.per_minute:
            return False
        self._moments.append(now)
        return True

    def forget(self) -> None:
        """Start counting again — what a deliberate resume means."""
        self._moments = []


#: The colours a button written into a message may take. All seven were accepted by the live
#: API and echoed back, so the set is the server's rather than a guess.
BUTTON_STYLES = ("primary", "secondary", "success", "danger", "warning", "accent", "destructive")
#: What an *attached* keyboard accepts, which is three of those seven — measured the same way,
#: after one of the other four was refused with "Invalid button style specified" and took the
#: whole message with it.
ATTACHED_BUTTON_STYLES = ("primary", "success", "danger")


def buttons_html(rows: list) -> str:
    """Rows of inline buttons, as the markup a rich message carries.

    Inline rather than attached to the message, which is what makes a listing possible as one
    message: a button can follow the entry it belongs to instead of every button in the page
    piling up beneath the last of them.

    `type="callback_data"` is not optional and not guessable — every other spelling is
    refused with BUTTON_URL_INVALID, which names neither the button nor the reason.
    """
    written = []
    for row in rows:
        if not row:
            continue
        buttons = "".join(
            f'<tg-button type="callback_data" data="{escape_html(button["callback_data"])}"'
            + (f' style="{button["style"]}"' if button.get("style") in BUTTON_STYLES else "")
            + f">{escape_html(button['text'])}</tg-button>"
            for button in row
            if _carries_a_usable_payload(button)
        )
        if buttons:
            written.append(f'<tg-button-row align="left">{buttons}</tg-button-row>')
    return "".join(written)


def _together(attached, buttons):
    """One keyboard from the two kinds a caller may give, for the path that has only one."""
    if isinstance(buttons, dict) or not buttons:
        return attached or buttons
    return (attached or []) + buttons


def _markup(buttons) -> dict:
    """Inline buttons, a reply keyboard, or nothing — whichever this answer carries.

    A dict is a reply keyboard, already in Telegram's own shape. A list is rows of inline
    buttons. An empty list means "no buttons", exactly as None does: sending an empty
    keyboard is markup for nothing, and callers legitimately build empty lists — the last
    message in a conversation has nothing to offer after it.

    Serialized here, always, because `reply_markup` is "a JSON-serialized object" in Telegram's
    own words and only looks optional. A request carrying no file is posted as JSON, where a
    nested dict happens to survive; add one picture and the same request becomes
    multipart/form-data, where every value is turned into a string — and a Python dict becomes
    `{'inline_keyboard': [...]}`, with the quotes Python uses and JSON does not. Telegram
    answers `can't parse reply keyboard markup JSON object` and the whole message is refused.
    That is what happened to every message with an inline picture and a button.
    """
    if isinstance(buttons, dict):
        return {"reply_markup": json.dumps(buttons, ensure_ascii=False)}
    if not buttons:
        return {}
    rows = [[_as_attached(button) for button in row if _carries_a_usable_payload(button)]
            for row in buttons]
    rows = [row for row in rows if row]
    if not rows:
        return {}
    return {"reply_markup": json.dumps({"inline_keyboard": rows}, ensure_ascii=False)}


def _as_attached(button: dict) -> dict:
    """One button as an attached keyboard will take it.

    An attached keyboard has a narrower palette than a button written into a message, and a
    colour outside it is refused with "Invalid button style specified" — which names no button
    and takes the whole message with it. Dropped here rather than remembered at every call
    site; the colours it does take are kept, because that is how today is blue in the picker.
    """
    if button.get("style") in ATTACHED_BUTTON_STYLES:
        return button
    return {key: value for key, value in button.items() if key != "style"}


def _carries_a_usable_payload(button: dict) -> bool:
    """Whether Telegram will accept this button, and a loud line in the log if not.

    Losing one button is a great deal better than losing the message it was attached to, and
    a message refused for this says only BUTTON_DATA_INVALID — nothing about which button or
    why. This turns a silent, whole-message failure into a visible, local one.
    """
    payload = button.get("callback_data", "")
    if len(payload.encode("utf-8")) <= CALLBACK_DATA_LIMIT:
        return True
    log.error(
        "button %r dropped: callback_data is %d bytes, Telegram allows %d",
        button.get("text", ""),
        len(payload.encode("utf-8")),
        CALLBACK_DATA_LIMIT,
    )
    return False
