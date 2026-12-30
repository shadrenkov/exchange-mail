"""THE SCENARIO: take one message apart into the pieces worth keeping.

Everything this service considers worth keeping about a message is decided here — which
addresses, which body, what counts as an attachment and what counts as decoration. The
raw message exists only inside this module; nothing downstream ever sees it.

Where `collect_mail` says what is collected, this says what a message *is*.
"""

import datetime
import email
import email.message
import email.header
import email.parser
import email.utils
import email.policy
import hashlib
import json
import re
import zoneinfo
from dataclasses import dataclass
from pathlib import PurePath
from email.headerregistry import Address

from exchangelib.winzone import MS_TIMEZONE_TO_IANA_MAP

from . import markdownify_message

#: A body part this service knows how to keep. Everything else — calendar invitations,
#: delivery receipts, signatures — is discarded with the rest of the message (FR-006).
TEXT_BODY_PREFERENCE = ("plain",)
HTML_BODY_PREFERENCE = ("html",)

#: File types whose real end can be located exactly, so that anything after it is known not
#: to be content. Keyed by extension: the declared content type is unreliable — real .docx
#: and .pdf arrive as application/octet-stream (research D10) — while the sender's own name
#: for the file carries the truth.
#:
#: Each entry is the closing marker and its length, found from the end of the file: a PNG's
#: IEND chunk with its CRC, a JPEG's end-of-image, a GIF trailer, a PDF's last %%EOF.
FORMATS_ENDING_AT_A_MARKER = {
    ".png": (b"IEND\xaeB`\x82", 8),
    ".jpg": (b"\xff\xd9", 2),
    ".jpeg": (b"\xff\xd9", 2),
    ".gif": (b";", 1),
    ".pdf": (b"%%EOF", 5),
}

#: ZIP containers end in a record whose own last bytes are zeros, so "strip the zeros" would
#: corrupt them. The end is computed instead: the record is 22 bytes plus a comment whose
#: length it states.
ZIP_EXTENSIONS = frozenset({".zip", ".docx", ".xlsx", ".pptx"})
ZIP_END_OF_CENTRAL_DIRECTORY = b"PK\x05\x06"
ZIP_RECORD_BYTES = 22


@dataclass(frozen=True)
class ParsedAttachment:
    """One attachment, decoded, before anything has decided where to put it."""

    content: bytes
    declared_name: str
    content_type: str
    content_id: str
    is_inline: bool


@dataclass(frozen=True)
class ParsedMessage:
    """A message reduced to what is worth keeping."""

    conversation_id: str
    sender_address: str
    sender_name: str
    recipients: str
    cc: str
    subject: str
    body_text: str
    body_html: str
    attachments: tuple[ParsedAttachment, ...]
    item_kind: str
    #: The `text/calendar` part verbatim, for a message that carries one. Kept rather than
    #: reduced to the two timestamps something wanted today: it also holds the recurrence
    #: rule, the location, the organiser's own identifier for the meeting and the sequence
    #: number that says which revision this is. None of that can be recovered later — the
    #: raw message is not stored, and Outlook deletes an invitation once it is answered, so
    #: it is not on the server either.
    #:
    #: Empty for ordinary mail. A few kilobytes where it is not.
    calendar_part: str
    #: The body as an agent sees it. Converted here, once, because conversion is stable and
    #: costs an HTML parse; the quotation is stripped on read instead, because those rules
    #: change every time a header pattern is added (research D2).
    content: str


#: What a message is, told from the calendar part it carries. A meeting-related message has
#: a text/calendar part whose METHOD says which kind it is; anything else is ordinary mail.
ITEM_KIND_MAIL = "mail"
ITEM_KIND_BY_METHOD = {
    "REQUEST": "meeting_request",
    "CANCEL": "meeting_cancellation",
    "REPLY": "meeting_reply",
    "COUNTER": "meeting_reply",
}


#: `DTSTART;TZID=...:20260912T150000` or `DTEND:20260912T120000Z`. The property name, any
#: parameters, then the value — which is all that is needed, because the zone is resolved
#: below from the `Z` or from the local reading.
CALENDAR_TIME = re.compile(
    r"^(DTSTART|DTEND)(;[^:]*)?:(\d{8}T\d{6}Z?|\d{8})\s*$", re.MULTILINE | re.IGNORECASE
)


def calendar_part_of(message: email.message.Message) -> str:
    """The `text/calendar` part this message carries, decoded, or an empty string.

    Kept whole rather than reduced on the way in. What a reader wants from it today is the
    date; what it also holds is the recurrence rule, the location and the meeting's own
    identifier, and none of that survives anywhere else — the raw message is not stored, and
    Outlook deletes an invitation from the mailbox once it has been answered.
    """
    for part in message.walk():
        if part.get_content_type() != "text/calendar":
            continue
        try:
            return part.get_payload(decode=True).decode("utf-8", "replace")
        except (AttributeError, UnicodeError):
            return ""
    return ""


def meeting_times_in(calendar_text: str) -> tuple[str, str]:
    """When the meeting starts and ends, from the calendar part, as ISO text.

    A time written with a `TZID` carries its zone through: Exchange writes the zone's Windows
    name — `DTSTART;TZID=Pacific Standard Time:20260909T160000` — and that name maps to an
    IANA zone through the table `exchangelib` already ships. Resolving it is reading what the
    sender wrote, not guessing: without it every invitation is a bare wall-clock time that
    cannot be placed on anyone else's clock.

    A genuinely floating time — no `TZID`, no trailing `Z` — is still kept exactly as written.
    There is nothing to resolve it against, and inventing an offset would move a meeting.
    """
    found = {
        property_name.upper(): _calendar_moment(written, parameters or "")
        for property_name, parameters, written in CALENDAR_TIME.findall(calendar_text or "")
    }
    return found.get("DTSTART", ""), found.get("DTEND", "")


def _calendar_moment(written: str, parameters: str = "") -> str:
    """One iCalendar time as the store holds times: ISO 8601, with a zone where one is known."""
    try:
        if written.endswith("Z"):
            moment = datetime.datetime.strptime(written, "%Y%m%dT%H%M%SZ")
            return moment.replace(tzinfo=datetime.timezone.utc).isoformat()
        if len(written) == 8:  # an all-day event: a date with no time at all
            return datetime.datetime.strptime(written, "%Y%m%d").date().isoformat()
        moment = datetime.datetime.strptime(written, "%Y%m%dT%H%M%S")
        zone = _zone_named(parameters)
        return (moment.replace(tzinfo=zone) if zone else moment).isoformat()
    except ValueError:
        return ""


#: `;TZID=Pacific Standard Time` on a DTSTART or DTEND. Quoted forms appear too.
_TZID = re.compile(r";TZID=\"?([^\";:]+)\"?", re.IGNORECASE)


def _zone_named(parameters: str):
    """The zone a `TZID` parameter names, or None when it names nothing we know.

    Exchange writes Windows zone names. `exchangelib` carries the CLDR mapping to IANA names
    for its own use, so no table is added here and no dependency with it.
    """
    found = _TZID.search(parameters or "")
    if not found:
        return None
    iana_name = MS_TIMEZONE_TO_IANA_MAP.get(found.group(1).strip())
    if not iana_name:
        return None
    try:
        return zoneinfo.ZoneInfo(iana_name)
    except Exception:  # noqa: BLE001 — an unknown zone is one to ignore, not to fail on
        return None


def item_kind_of(message: email.message.Message) -> str:
    """Invitation, cancellation, reply, or ordinary mail.

    Read from the message itself rather than from an Exchange field, because the calendar
    part is already in front of the parser and this is a judgement about the message, not
    about the protocol (research D8, Constitution XIII).
    """
    for part in message.walk():
        if part.get_content_type() == "text/calendar":
            method = str(part.get_param("method") or "").upper()
            return ITEM_KIND_BY_METHOD.get(method, ITEM_KIND_MAIL)
    return ITEM_KIND_MAIL


def parse_message(
    raw_bytes: bytes,
    minimum_image_bytes: int,
    minimum_image_pixels: int,
) -> ParsedMessage:
    """Take a raw RFC 5322 message apart. Raises on a message that cannot be parsed at all."""
    message = email.message_from_bytes(raw_bytes, policy=email.policy.default)
    # A second, headers-only pass that hands back header values as they arrived. Decoding
    # the bytes with surrogateescape first keeps raw eight-bit headers recoverable, which
    # parsing the bytes directly does not — that route replaces them and the text is gone.
    # It stops at the blank line, so it costs the same for a two-kilobyte message as for a
    # twenty-megabyte one.
    raw_headers = email.parser.HeaderParser().parsestr(
        raw_bytes.decode("utf-8", "surrogateescape")
    )

    sender_name, sender_address = _first_address(raw_headers, "from")
    html_part = message.get_body(preferencelist=HTML_BODY_PREFERENCE)
    text_part = message.get_body(preferencelist=TEXT_BODY_PREFERENCE)
    body_html = _text_of(html_part)
    attachments = _attachments_of(
        message, body_html, minimum_image_bytes, minimum_image_pixels, (html_part, text_part)
    )

    return ParsedMessage(
        conversation_id=_usable_text(_conversation_id(message, raw_bytes)),
        sender_address=_usable_text(sender_address),
        sender_name=_usable_text(sender_name),
        recipients=_addresses_json(raw_headers, "to"),
        cc=_addresses_json(raw_headers, "cc"),
        subject=_usable_text(str(message["subject"] or "")),
        body_text=_usable_text(_text_of(text_part)),
        body_html=_usable_text(body_html),
        attachments=attachments,
        item_kind=item_kind_of(message),
        calendar_part=calendar_part_of(message),
        content=markdownify_message.to_content(
            _usable_text(body_html), _usable_text(_text_of(text_part))
        ),
    )


def rewrite_inline_references(body_html: str, paths_by_content_id: dict[str, str]) -> str:
    """Point the HTML body's `cid:` references at the stored files.

    The Content-ID token is replaced directly rather than by parsing the HTML. A Content-ID
    is unique within a message and appears in exactly one shape, so substituting the token
    works the same in `src="cid:x"`, `background="cid:x"` and `url(cid:x)` — and mail HTML
    is frequently malformed enough that any parser re-serializing it would make it worse
    (research D2).

    A reference whose part is missing, or whose image was dropped as decoration, is left as
    it is: a visibly broken image is honest where a path to a missing file would not be.
    """
    if not body_html:
        return body_html
    for content_id, relative_path in paths_by_content_id.items():
        body_html = body_html.replace(f"cid:{content_id}", relative_path)
    return body_html


def _usable_text(value: str) -> str:
    """Make a decoded value storable, recovering what the decoder had to smuggle.

    The parser can represent raw eight-bit header bytes as Unicode
    surrogates, which SQLite refuses and which no reader could use. Re-encoding them and
    decoding as UTF-8 usually recovers the text exactly; where it does not, replacement is
    still better than losing the message.
    """
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return value.encode("utf-8", "surrogateescape").decode("utf-8", "replace")
    return value


def _conversation_id(message: email.message.Message, raw_bytes: bytes) -> str:
    """What ties this message to the rest of its conversation.

    `References` is ordered oldest-first, so its first entry is the conversation's root and
    every reply in a well-behaved thread resolves to the same value. A message carrying no
    threading information at all threads with itself (FR-008, research D5).
    """
    references = str(message["references"] or "").split()
    if references:
        return references[0]
    in_reply_to = str(message["in-reply-to"] or "").strip()
    if in_reply_to:
        return in_reply_to
    own_id = str(message["message-id"] or "").strip()
    if own_id:
        return own_id
    return f"sha256:{hashlib.sha256(raw_bytes).hexdigest()}"


def _first_address(raw_headers: email.message.Message, header: str) -> tuple[str, str]:
    addresses = _addresses(raw_headers, header)
    return addresses[0] if addresses else ("", "")


def _addresses(raw_headers: email.message.Message, header: str) -> list[tuple[str, str]]:
    """Every (name, address) in the header, read from the header as it arrived.

    RFC 2047 drops the whitespace between adjacent encoded words. Decode the raw
    header to avoid inserting spaces in the middle of a display name.
    """
    values = raw_headers.get_all(header)
    if not values:
        return []
    return [
        (_decoded_header(raw_name), address)
        for raw_name, address in email.utils.getaddresses(values)
        if raw_name or address
    ]


def _decoded_header(value: str) -> str:
    """One header value as text, adjacent encoded-words joined with nothing between them."""
    if not value:
        return ""
    try:
        return str(email.header.make_header(email.header.decode_header(value)))
    except (UnicodeDecodeError, LookupError, ValueError):
        # A charset the server invented, or a length that is not valid base64. The
        # undecoded form is worth more than nothing, and _usable_text will make it storable.
        return value


def _addresses_json(raw_headers: email.message.Message, header: str) -> str:
    """Every address individually readable, without a join (FR-002, research D6)."""
    return json.dumps(
        [
            {"name": _usable_text(name), "address": _usable_text(address)}
            for name, address in _addresses(raw_headers, header)
        ],
        ensure_ascii=False,
    )


def _text_of(part: email.message.Message | None) -> str:
    """Decode a body part, surviving a charset the message lies about.

    Real mail declares charsets it does not use. A mostly-readable body is worth more than
    no message at all, so an undecodable part is decoded with replacement rather than
    allowed to fail the whole message (research D8).
    """
    if part is None:
        return ""
    try:
        content = part.get_content()
    except (LookupError, UnicodeDecodeError):
        payload = part.get_payload(decode=True) or b""
        return _decode_with_replacement(payload, part.get_content_charset())
    return content if isinstance(content, str) else _decode_with_replacement(content, None)


def _decode_with_replacement(payload: bytes, charset: str | None) -> str:
    try:
        return payload.decode(charset or "utf-8", errors="replace")
    except LookupError:
        return payload.decode("utf-8", errors="replace")


def _attachments_of(
    message: email.message.Message,
    body_html: str,
    minimum_image_bytes: int,
    minimum_image_pixels: int,
    body_parts: tuple[email.message.Message | None, ...],
) -> tuple[ParsedAttachment, ...]:
    declared = declared_images(body_html)
    attachments = []
    for part in _attachment_parts(message, body_parts):
        declared_name = _usable_text(part.get_filename() or "")
        content = _bytes_of(part, declared_name)
        if content is None:
            continue
        content_type = part.get_content_type()
        content_id = str(part["content-id"] or "").strip().strip("<>")
        if _is_decoration(content_type, content, minimum_image_bytes,
                          minimum_image_pixels, declared.get(content_id)):
            continue
        attachments.append(
            ParsedAttachment(
                content=content,
                declared_name=declared_name,
                content_type=content_type,
                content_id=content_id,
                is_inline=bool(content_id) and f"cid:{content_id}" in body_html,
            )
        )
    return tuple(attachments)


def _attachment_parts(
    message: email.message.Message, body_parts: tuple[email.message.Message | None, ...]
) -> list[email.message.Message]:
    """Every part that is neither a body nor an alternative rendering of one.

    `iter_attachments()` cannot be used for this. Outlook nests a `multipart/alternative`
    inside a `multipart/related` inside a `multipart/mixed`, and asking the top level for
    its attachments returns nothing at all — the inline images sit a level below what it
    looks at. Skipping those images leaves unresolved `cid:` references.

    The rule instead: walk to the leaves and take everything except the two chosen bodies
    and the children of a `multipart/alternative`. Those children are competing renderings
    of the same body — the plain-text twin of an HTML message, a calendar invitation, an
    RTF copy — never files a reader would open (research D10).
    """
    chosen = {id(part) for part in body_parts if part is not None}
    return [
        part
        for part, parent_type in _leaves(message, None)
        if id(part) not in chosen and parent_type != "multipart/alternative"
    ]


def _leaves(
    part: email.message.Message, parent_type: str | None
) -> list[tuple[email.message.Message, str | None]]:
    if not part.is_multipart():
        return [(part, parent_type)]
    found = []
    for child in part.iter_parts():
        found.extend(_leaves(child, part.get_content_type()))
    return found


#: An `<img>` in a mail body, and the three things it declares about itself. Read with a
#: regular expression rather than a parser for the reason given in `rewrite_inline_references`:
#: mail HTML is malformed often enough that re-serializing it makes it worse (research D2).
_IMG_TAG = re.compile(r"<img\b[^>]*>", re.I)
_IMG_SOURCE = re.compile(r"""src\s*=\s*["']?\s*cid:([^"'\s>]+)""", re.I)
_IMG_WIDTH = re.compile(r"""\bwidth\s*=\s*["']?(\d+)""", re.I)
_IMG_HEIGHT = re.compile(r"""\bheight\s*=\s*["']?(\d+)""", re.I)
_IMG_ALT = re.compile(r"""\balt\s*=\s*["']([^"']*)["']""", re.I)

#: Some mail clients label decorative images in their alt text.
_SAYS_IT_IS_DECORATION = re.compile(r"signature|logo", re.I)


@dataclass(frozen=True)
class DeclaredImage:
    """What the body's HTML says about an inline image, before it is decoded."""

    #: Width times height as the sender's client wrote them, or None if it wrote neither.
    area: int | None
    #: The `alt` text, which is often the only place a signature admits to being one.
    alt: str


def declared_images(body_html: str) -> dict[str, DeclaredImage]:
    """What each `cid:` image claims about itself in the body HTML, keyed by Content-ID."""
    found: dict[str, DeclaredImage] = {}
    for tag in _IMG_TAG.findall(body_html or ""):
        source = _IMG_SOURCE.search(tag)
        if not source:
            continue
        width = _IMG_WIDTH.search(tag)
        height = _IMG_HEIGHT.search(tag)
        area = int(width.group(1)) * int(height.group(1)) if width and height else None
        alt = _IMG_ALT.search(tag)
        found[source.group(1)] = DeclaredImage(area=area, alt=alt.group(1) if alt else "")
    return found


def _is_decoration(
    content_type: str,
    content: bytes,
    minimum_image_bytes: int,
    minimum_image_pixels: int,
    declared: DeclaredImage | None,
) -> bool:
    """Tracking pixels, spacers and signature logos, told apart from pictures that mean something.

    Three questions, in order of how much they know.

    First, what the image says it is. A client that writes `alt="signature_..."` or `alt="logo"`
    has labelled the decoration for us, and no measurement beats being told.

    Prefer the dimensions declared in HTML. A screenshot can compress to a few KB.
    With no geometry available, fall back to file size.
    """
    if not content_type.startswith("image/"):
        return False
    if declared is not None and _SAYS_IT_IS_DECORATION.search(declared.alt):
        return True
    if len(content) >= minimum_image_bytes:
        return False
    if declared is not None and declared.area is not None:
        return declared.area < minimum_image_pixels
    return True


def _bytes_of(part: email.message.Message, declared_name: str) -> bytes | None:
    """The attachment as the sender attached it, or None if it cannot be decoded.

    A text attachment is taken as bytes and never decoded. Decoding trusts the declared
    charset, and Outlook declares none for a .md or a meeting transcript: the library then
    reads UTF-8 as ASCII, each non-ASCII byte becomes U+FFFD, and what is stored
    is no longer what was sent. The bytes are the file; which encoding they are in is for
    whoever opens it.
    """
    try:
        if part.get_content_maintype() == "text":
            content = part.get_payload(decode=True)
        else:
            content = part.get_content()
    except Exception:  # noqa: BLE001 — one bad part must not cost the whole message
        return None
    if isinstance(content, bytes):
        return _without_transfer_padding(content, declared_name)
    return None


def _without_transfer_padding(content: bytes, declared_name: str) -> bytes:
    """Drop trailing bytes the transfer added rather than the sender.

    Exchange may append different amounts of NUL padding to copies of the same
    image. Removing that padding allows the copies to share a content hash.

    The file's real end is *located*, never guessed at by stripping zeros. A ZIP — and so
    every .docx and .xlsx — legitimately ends in zeros of its own, and stripping those would
    corrupt the archive. Only what lies beyond a located end, and only if it is all zeros,
    is dropped; an unrecognised type keeps every byte exactly as it arrived.
    """
    end = _true_end_of(content, PurePath(declared_name).suffix.lower())
    if end is None or end >= len(content):
        return content
    return content[:end] if not content[end:].strip(b"\x00") else content


def _true_end_of(content: bytes, extension: str) -> int | None:
    """Where this file really ends, or None when its type gives no way to tell."""
    marker = FORMATS_ENDING_AT_A_MARKER.get(extension)
    if marker is not None:
        terminator, length = marker
        found = content.rfind(terminator)
        return found + length if found >= 0 else None

    if extension in ZIP_EXTENSIONS:
        start = content.rfind(ZIP_END_OF_CENTRAL_DIRECTORY)
        if start < 0 or len(content) - start < ZIP_RECORD_BYTES:
            return None
        comment_length = int.from_bytes(content[start + 20 : start + 22], "little")
        return start + ZIP_RECORD_BYTES + comment_length

    return None
