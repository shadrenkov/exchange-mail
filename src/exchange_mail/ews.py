"""Talk to Exchange over EWS.

Everything protocol-shaped lives here: the session, which folders are worth collecting,
what changed in them, and the raw message bytes. The scenario in collect_mail.py calls
into this module and never the other way round.
"""

import contextlib
import re
import threading
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime, time, timezone

import requests.adapters
from exchangelib import (
    DELEGATE,
    Account,
    Configuration,
    Credentials,
    EWSDateTime,
    HTMLBody,
    Message,
)
from exchangelib.extended_properties import ExtendedProperty
from exchangelib.items import MeetingCancellation, MeetingRequest, MeetingResponse
from exchangelib import transport as exchangelib_transport
from exchangelib import util as exchangelib_util
from exchangelib.protocol import BaseProtocol, FailFast, FaultTolerance, close_connections
from exchangelib.errors import (
    EWSError,
    ErrorAccessDenied,
    ErrorInvalidIdMalformed,
    ErrorInvalidServerVersion,
    ErrorItemNotFound,
    ErrorInvalidSyncStateData,
    ErrorNonExistentMailbox,
    RateLimitError,
    UnauthorizedError,
)
from exchangelib.folders import Folder
from exchangelib.services.common import EWSService

from . import config, markdownify_message

MAIL_FOLDER_CLASS = "IPF.Note"

#: How long to keep retrying one request before giving up on it. Deliberately shorter than
#: the poll interval: a mailbox that cannot be reached should hand the turn back rather than
#: hold the others up, and the loop will come round again anyway.
RETRY_BUDGET_SECONDS = 180

#: Fields the sync pass asks for. Deliberately not mime_content: the point of syncing
#: identifiers first is that a folder with nothing new transfers no message bodies (SC-002).
#: `size` is what a message weighs on the server, attachments included. It costs nothing to
#: ask for here and decides how many messages one fetch may carry — see FETCH_BATCH_BYTES.
SYNC_FIELDS = ("message_id", "datetime_received", "size")
#: The calendar sync asks only what it must. It wants the fact that something changed,
#: not the change, so one cheap field is enough (research D2).
CALENDAR_SYNC_FIELDS = ("subject",)

#: What the server calls an event that happens once. Everything else a range answer can
#: hold — `Occurrence` and `Exception`, both measured against the live server — is one of a
#: series. `RecurringMaster` never appears in one: a range query answers with the
#: occurrences it has expanded, not with the series they came from.
SINGLE_EVENT = "Single"

#: Changes per SyncFolderItems response. A page size, not a total — the server caps it at 512.
SYNC_PAGE_SIZE = 512

#: Only these changes carry message fields. Deletes and read flags carry an id instead.
CHANGES_WITH_MESSAGE = frozenset({"create", "update"})

PERMANENT_FAILURE = "permanent"
TRANSIENT_FAILURE = "transient"

#: Failures that will not fix themselves: the credentials, the account, or the endpoint is
#: wrong, and every retry would repeat a request the server has already refused. Everything
#: not listed here is treated as transient — see `classify`.
PERMANENT_FAILURE_ERRORS = (
    UnauthorizedError,
    ErrorAccessDenied,
    ErrorNonExistentMailbox,
    ErrorInvalidServerVersion,
)

#: Parts of an error text that differ between two occurrences of the same failure. urllib3
#: names the connection object it was holding — "<...HTTPSConnection object at 0x104e2fb90>"
#: — and the address is new every time, so comparing raw texts would call every retry a
#: different error and defeat the repeat suppression in `collect_mail._report_failure`.
VOLATILE_IN_ERROR_TEXT = re.compile(r"0x[0-9a-fA-F]+")


class SyncStateRejected(Exception):
    """The server would not accept the stored cookie. Drop it and sync the folder afresh."""


@dataclass(frozen=True)
class CandidateMessage:
    """One message the server reports as new or changed, before we decide to keep it."""

    item_id: str
    changekey: str
    message_id: str | None
    received_time: datetime
    #: What the server says it weighs, attachments included. Known before anything is
    #: downloaded, which is the point: it bounds a fetch by bytes rather than by count.
    size_bytes: int = 0
    change_type: str = "create"

    @property
    def dedupe_key(self) -> str:
        """What makes this message the same message next time round.

        The Internet Message-ID travels with the message, so it survives a move between
        folders; the EWS item id does not (research D4). A handful of items — drafts,
        some calendar-adjacent mail — carry no Message-ID, and for those the item id is
        the only handle there is.
        """
        return self.message_id or f"ews:{self.item_id}"


def connect(mailbox: config.MailboxConfig, retrying: bool = True) -> Account:
    """Open a session against the mailbox's EWS endpoint.

    The endpoint is taken from the config verbatim — no Autodiscover (FR-002). The
    authentication method is left for exchangelib to negotiate with the server rather
    than hard-coded here: it probes once and caches the result, which is both shorter
    and more forgiving than a hand-written NTLM-then-Basic fallback.

    `retrying=False` is for writing, and asks for less than it looks. `exchangelib` keeps
    one protocol per endpoint and credentials and hands the cached one back whole, its retry
    policy included (`protocol.py`, `CachingProtocol.__call__` returns on a cache hit and
    drops the configuration it was passed). The `FailFast` asked for here therefore takes
    effect only when writing is what opens the session first — and the collector, which runs
    every interval from startup, always gets there before any reply does.

    What actually keeps a `CreateItem` from being posted twice is the session pool of one.
    `exchangelib` re-posts a request whose answer never arrived only when it has a second
    session to try it on; with one it re-raises instead (`services/common.py`, the
    `ErrorTimeoutExpired` branch), and the outcome is then recorded as unknown rather than
    tried again (research D2). Every retry it does perform is of a request the server
    refused in an answer of its own, which means the item was never created.

    So the pool is checked here rather than trusted: it is a library default that nothing in
    this file sets, and the day it grows, a lost answer becomes a second mail nobody can
    recall — with nothing to connect the two.
    """
    exchange_config = Configuration(
        service_endpoint=mailbox.ews_url,
        credentials=Credentials(mailbox.username, mailbox.password),
        # Without this exchangelib uses FailFast, and one hiccup — a read timeout, a
        # connection the server closed while we were converting documents — ends the whole
        # mailbox's pass. Both were observed against the real server. FaultTolerance backs
        # off and retries within a budget, which is what a library is for (Constitution X).
        retry_policy=FaultTolerance(max_wait=RETRY_BUDGET_SECONDS) if retrying else FailFast(),
    )
    account = Account(
        primary_smtp_address=mailbox.address,
        config=exchange_config,
        autodiscover=False,
        access_type=DELEGATE,
    )
    if not retrying:
        _refuse_a_session_that_would_repeat_a_write(account.protocol)
    return account


#: Sessions a mailbox may hold open and still be written through safely — see `connect`.
#: `exchangelib`'s own default, and the only value at which a request whose answer never
#: arrived is re-raised rather than sent again.
SESSIONS_A_WRITE_CAN_TRUST = 1


class WriteWouldBeRepeated(Exception):
    """This session would send a write again whose answer never arrived. Do not write."""


def _refuse_a_session_that_would_repeat_a_write(protocol) -> None:
    """Refuse a session whose pool is large enough for `exchangelib` to retry a write.

    A clear refusal rather than a quiet downgrade: there is no safe way to send a reply
    through a session that may send it twice, and a mailbox whose replies fail loudly is a
    far smaller fault than one that answers correspondence twice over.
    """
    sessions = protocol.config.max_connections or protocol.SESSION_POOLSIZE
    if sessions != SESSIONS_A_WRITE_CAN_TRUST:
        raise WriteWouldBeRepeated(
            f"{sessions} sessions in the pool: a write whose answer is lost would be sent "
            f"again. Writing needs a pool of {SESSIONS_A_WRITE_CAN_TRUST}."
        )


#: What ends a back-off early. Replaced by the service's own stop flag at startup.
_stop_waiting = threading.Event()


class BackOffAbandoned(Exception):
    """The service is stopping, so the wait for the server was given up. Transient by nature."""


def abandon_back_offs_on(stop_requested: threading.Event) -> None:
    """Give up any wait for the server as soon as this event is set."""
    global _stop_waiting
    _stop_waiting = stop_requested


def _back_off_unless_stopping(back_off_until) -> float:
    """`exchangelib`'s `_back_off_if_needed`, waiting on an event instead of `time.sleep`.

    It is the only way the library sleeps, for as long as 160 seconds at a time and over
    five minutes across one request. A thread cannot be interrupted from outside, so without
    this a collector in a back-off holds up a new configuration for all of that, and that is
    the very moment a new password is wanted: every one of those retries is another failed
    login with the old one.

    Still returns the time waited, because the caller renews its session after a long wait.
    """
    if not back_off_until:
        return 0
    seconds = (back_off_until - datetime.now()).total_seconds()
    if seconds <= 0:
        return 0
    exchangelib_util.log.warning(
        "Server requested back off until %s. Sleeping %s seconds", back_off_until, seconds
    )
    if _stop_waiting.wait(seconds):
        raise BackOffAbandoned(f"gave up a back-off of {seconds:.0f}s, the service is stopping")
    return seconds


# Twice, because `transport` imported the function by name and holds its own reference.
exchangelib_util._back_off_if_needed = _back_off_unless_stopping
exchangelib_transport._back_off_if_needed = _back_off_unless_stopping


def close_sessions() -> None:
    """End every session with Exchange, so that the next `connect` logs in from scratch.

    `exchangelib` caches a protocol per endpoint and credentials for the life of the process,
    which would otherwise keep a replaced password in memory and its connections open.
    """
    close_connections()


#: What `trust_ca_bundle` puts back: the setting outlives the configuration that asked for it.
_PLAIN_HTTP_ADAPTER = BaseProtocol.HTTP_ADAPTER_CLS


def trust_ca_bundle(bundle_path: str) -> None:
    """Verify the server against this bundle of certificate authorities. `""` uses certifi's.

    Needed where the Exchange front-end's certificate is signed by an authority private to
    the organisation. macOS trusts such a root from its keychain, which is why Outlook and
    `openssl` are content, but Python never consults the keychain: `requests` verifies
    against `certifi`'s bundle of public roots alone, and a private root is not in it. The
    handshake then fails with `unable to get local issuer certificate` — a name that sounds
    like a server fault and is a local trust gap.

    The bundle holds the public roots *and* the private one, so this narrows nothing: it is
    the opposite of `exchangelib`'s own `NoVerifyHTTPAdapter`, which is why that is not used
    here. Only the sessions `exchangelib` opens are affected; nothing else in the process
    changes what it trusts.

    Build the bundle with `scripts/make-ca-bundle.sh`. It is not a tracked file: a private
    root names the organisation that issued it (Constitution XIV), so it lives in `mailbox/`.
    """
    if not bundle_path:
        BaseProtocol.HTTP_ADAPTER_CLS = _PLAIN_HTTP_ADAPTER
        return

    class VerifyAgainstBundle(requests.adapters.HTTPAdapter):
        """`requests` reads `verify` per request, so the bundle is substituted per request.

        Both methods, because `requests` changed where it reads `verify` in 2.32.3 and
        `exchangelib`'s own adapter overrides both for the same reason.
        """

        def cert_verify(self, conn, url, verify, cert):
            super().cert_verify(conn=conn, url=url, verify=bundle_path, cert=cert)

        def get_connection_with_tls_context(self, request, verify, proxies=None, cert=None):
            return super().get_connection_with_tls_context(
                request=request, verify=bundle_path, proxies=proxies, cert=cert
            )

    BaseProtocol.HTTP_ADAPTER_CLS = VerifyAgainstBundle


#: MailboxCulture controls the header labels in Exchange-generated replies.
_mailbox_culture: str | None = None
_original_wrap = EWSService.wrap


def use_mailbox_culture(culture: str) -> None:
    """Ask Exchange to speak this language in the text it writes itself. `""` asks nothing."""
    global _mailbox_culture
    _mailbox_culture = culture.strip() or None


def _wrap_with_culture(self, content, api_version=None):
    """`EWSService.wrap`, with `MailboxCulture` added when one is configured.

    Inserted before `RequestServerVersion` because that is where the EWS schema puts it, and
    by string rather than by rebuilding the envelope: the header is the only part being
    changed, and reimplementing `wrap` would mean tracking every future change to it.
    """
    envelope = _original_wrap(self, content, api_version=api_version)
    if _mailbox_culture is None:
        return envelope
    marker = b"<t:RequestServerVersion"
    if marker not in envelope:
        return envelope
    culture = f"<t:MailboxCulture>{_mailbox_culture}</t:MailboxCulture>".encode("utf-8")
    return envelope.replace(marker, culture + marker, 1)


EWSService.wrap = _wrap_with_culture


class ItemGone(Exception):
    """Exchange no longer has the item that id names — it was moved or deleted."""


class ReplyFailed(Exception):
    """Exchange answered, and the answer was that it did not send."""


class ReplyOutcomeUnknown(Exception):
    """No answer arrived. The reply may or may not have gone; it is never sent again."""


class FlagStatus(ExtendedProperty):
    """Outlook's follow-up flag, as the property Outlook itself reads.

    `exchangelib` 5.6 has no flag field, so the MAPI property is declared here: tag 0x1090,
    `PR_FLAG_STATUS`. Two is "flagged"; clearing it deletes the property rather than writing
    zero, because some clients treat a present zero differently from an absent one
    (research D5).
    """

    property_tag = 0x1090
    property_type = "Integer"


#: Every item class a collected message can come back as. The flag is registered on each,
#: because Outlook flags an invitation exactly as it flags a letter — and a mailbox's recent
#: mail is full of invitations. The meeting classes do not subclass `Message` (checked), so
#: registering on `Message` alone left flagging a meeting request failing with "not a valid
#: attribute", which is what the first live attempt hit.
FLAGGABLE_ITEM_CLASSES = (Message, MeetingRequest, MeetingResponse, MeetingCancellation)

for _item_class in FLAGGABLE_ITEM_CLASSES:
    _item_class.register("flag_status", FlagStatus)

FLAG_STATUS_FLAGGED = 2


class MailboxAccounts:
    """One account per mailbox for writing, opened on first use, used one write at a time.

    Separate from the collector's accounts because these never retry (research D2), and
    shared by everything that writes — the bots and the MCP server — because an account is a
    session worth keeping rather than opening per action.

    `using(address)` holds that mailbox's lock for the duration, so two replies to the same
    mailbox queue instead of racing inside `exchangelib`'s session pool. Different mailboxes
    do not wait on each other.
    """

    def __init__(self, mailboxes):
        self._mailboxes = {mailbox.address: mailbox for mailbox in mailboxes}
        self._accounts: dict[str, Account] = {}
        self._locks = {address: threading.Lock() for address in self._mailboxes}
        self._opening = threading.Lock()

    @contextlib.contextmanager
    def using(self, address: str):
        """The account for this mailbox, with that mailbox's write lock held."""
        if address not in self._mailboxes:
            raise KeyError(f"no mailbox configured for {address}")
        with self._locks[address]:
            with self._opening:
                if address not in self._accounts:
                    self._accounts[address] = connect(self._mailboxes[address], retrying=False)
            yield self._accounts[address]


def fetch_item(account: Account, item_id: str):
    """The item that id names, or raise `ItemGone`.

    By id alone: the change key is not stored because it changes whenever the item does — a
    flag included — and the item this returns carries a fresh one for the write that follows
    (research D4).
    """
    try:
        return account.fetch(ids=[(item_id, None)], only_fields=None).__next__()
    except (ErrorItemNotFound, ErrorInvalidIdMalformed):
        raise ItemGone(item_id) from None


def set_flag(item, flagged: bool) -> None:
    """Set or clear Outlook's follow-up flag on an item already fetched."""
    item.flag_status = FLAG_STATUS_FLAGGED if flagged else None
    item.save(update_fields=["flag_status"])


def is_plain_mail(item) -> bool:
    """True for a message, false for a meeting invitation, cancellation or response.

    Exactly `Message`: the meeting classes do not subclass it, and asking the fetched item
    beats trusting the stored `item_kind`, which is `unknown` for rows collected before it
    existed (research D6).
    """
    return type(item) is Message


def create_reply_all(item, reply_html: str):
    """Exchange's own reply-all, unsent, with the addresses it worked out.

    The server composes the quotation and the subject; this only supplies the new text. The
    recipients come back so the guard can be asked about them *before* anything is sent.
    """
    reply = item.create_reply_all(subject=None, body=HTMLBody(reply_html))
    recipients = [
        recipient.email_address.strip().lower()
        for field in ("to_recipients", "cc_recipients", "bcc_recipients")
        for recipient in (getattr(reply, field, None) or ())
        if recipient.email_address
    ]
    return reply, recipients


def send_reply(reply) -> None:
    """Send it once, and never again.

    An error response means Exchange decided not to send: that is `ReplyFailed`, and it does
    not count against the daily cap. Anything else — a timeout, a dropped connection — means
    nobody knows, which is `ReplyOutcomeUnknown`: it counts, and the owner is told to look in
    Sent Items rather than being offered a retry (research D2).
    """
    try:
        reply.send()
    except EWSError as error:
        raise ReplyFailed(describe(error)) from None
    except Exception as error:
        raise ReplyOutcomeUnknown(describe(error)) from None


def collectable_folders(account: Account, excluded_folders: frozenset[str]) -> Iterator[Folder]:
    """Yield the mail folders this mailbox should be collected from.

    Excludes, in order of how they are ruled out:

    - the in-place archive, which is a separate tree (``account.archive_root``) this
      function never touches, so ``"archive"`` in the exclusion list costs nothing;
    - any folder excluded by its distinguished id *or* by its display name, and
      everything below it — a subfolder of Deleted Items still holds deleted mail;
    - calendars, contacts and tasks, which are out of scope for this feature.

    A system folder is matched by its distinguished id, which is a protocol constant, so
    the default exclusions hold in a mailbox presented in any language (FR-011). A folder
    the user created has no such id — a mailbox may well contain an ordinary folder named
    "Archive" — so display names are matched too. Names are the only handle those folders
    have (FR-006).
    """
    yield from _descend_folders(account.msg_folder_root, excluded_folders)


def sync_folder(folder: Folder, sync_cookie: str | None) -> tuple[list[CandidateMessage], str]:
    """Ask the server what changed in this folder since ``sync_cookie``.

    Returns the candidates and the new cookie to store *after* their messages are safely
    written. Only identifiers and dates cross the network here.

    Raises SyncStateRejected if the server refuses the cookie, which happens when it has
    aged out. Re-syncing the folder from scratch is then harmless: everything already
    stored collides with its dedupe key and is dropped.
    """
    try:
        folder_changes = list(
            folder.sync_items(
                sync_state=sync_cookie,
                only_fields=SYNC_FIELDS,
                max_changes_returned=SYNC_PAGE_SIZE,
            )
        )
    except ErrorInvalidSyncStateData as error:
        raise SyncStateRejected(str(error)) from None

    candidate_messages = [
        CandidateMessage(
            item_id=item.id,
            changekey=item.changekey,
            message_id=item.message_id,
            received_time=_as_plain_datetime(item.datetime_received),
            size_bytes=item.size or 0,
            change_type=change_type,
        )
        for change_type, item in folder_changes
        if change_type in CHANGES_WITH_MESSAGE and item.datetime_received is not None
    ]
    return candidate_messages, folder.item_sync_state


@dataclass(frozen=True)
class CalendarEventSummary:
    """One event as the server reports it for a range. Nothing here is interpreted.

    Exchange expands recurring series into their occurrences and applies exceptions before
    it answers, which is the whole reason this feature asks it rather than reading the
    Calendar folder itself (research D1).
    """

    #: The handle an agent is given. It carries the change key as well as the identifier,
    #: because reading one event needs both — see `_event_handle`. Opaque above this module.
    event_id: str
    start: datetime
    end: datetime
    is_all_day: bool
    subject: str
    organizer_name: str
    organizer_address: str
    #: The UID every occurrence of one series shares, or "" for a meeting that happens once.
    #: See `_series_uid` for how the server is asked which it is.
    series_id: str = ""
    #: Everyone on the invitation as (name, address), the required before the optional, in
    #: the order it lists them.
    #: The organiser and this mailbox's own owner are in it like anybody else. Who is worth
    #: showing is decided where there is a configuration to decide it with.
    attendees: tuple[tuple[str, str], ...] = ()
    #: What this mailbox's owner answered the invitation, in the server's own words:
    #: `Organizer`, `Accept`, `Tentative`, `Decline`, `NoResponseReceived` or `Unknown`.
    #: Uninterpreted here — what counts as having accepted is decided in
    #: `calendar_schedule`, because it is a judgement rather than a protocol fact.
    own_response: str = ""
    #: How the meeting shows in the owner's own calendar, in the server's own words:
    #: `Busy`, `Tentative`, `Free`, `OOF`, `WorkingElsewhere` or `NoData`. This is the
    #: «Show As» a person sets on their copy, not anybody else's view of them.
    free_busy_status: str = ""
    #: Whether the organiser called this meeting off. Such a meeting stays in the calendar
    #: until the mailbox's owner removes it, so a range answer holds it like any other.
    is_cancelled: bool = False
    #: The «where» field, verbatim: a room, a link, or whatever else was typed into it.
    location: str = ""
    #: The invitation's own text, as the server sends it — HTML for nearly every meeting
    #: here. Uninterpreted, and not meant to be shown to anybody: it is carried out of this
    #: module only so that a joining link can be read out of it. It costs no extra request
    #: (the range query already pays for it) and nothing keeps it — `calendar_schedule`
    #: drops it as soon as it has taken the link.
    invitation_text: str = ""


def calendar_events(
    account: Account, start: datetime, end: datetime, calendar_zone
) -> list[CalendarEventSummary]:
    """Every event overlapping the range, occurrences of recurring series included.

    The range query is the only calendar API used here. Its results are passed through: no
    recurrence is computed, no series expanded, no exception applied (FR-001).

    exchangelib's own datetime type is converted away at this boundary, as it is for mail,
    so nothing downstream has to know the library (research D1).
    """
    view = account.calendar.view(start=_as_ews_datetime(start), end=_as_ews_datetime(end))
    events = []
    for item in view:
        organizer = item.organizer
        events.append(
            CalendarEventSummary(
                event_id=_event_handle(item.id, item.changekey),
                start=_as_moment(item.start, calendar_zone),
                end=_as_moment(item.end, calendar_zone),
                is_all_day=bool(item.is_all_day),
                subject=_plain_text(item.subject),
                organizer_name=_plain_text(organizer.name if organizer else ""),
                organizer_address=_plain_text(organizer.email_address if organizer else ""),
                series_id=_series_uid(item),
                attendees=_invited_to(item),
                own_response=_plain_text(item.my_response_type),
                free_busy_status=_plain_text(item.legacy_free_busy_status),
                is_cancelled=bool(item.is_cancelled),
                location=_plain_text(item.location),
                invitation_text=_plain_text(item.body),
            )
        )
    return events


@dataclass(frozen=True)
class CalendarEventDetail:
    """One event read in full, straight from the server. Nothing is stored."""

    event_id: str
    subject: str
    start: datetime
    end: datetime
    is_all_day: bool
    organizer_name: str
    organizer_address: str
    #: The description as an agent sees it, converted here rather than at write: an event is
    #: never stored. The quote split is not applied — a meeting description is not a reply
    #: chain (research D7).
    content: str
    #: Name and type of each attachment. Their contents are deliberately not fetched: this
    #: path writes nothing, so there is nowhere to put them and nothing to link to (DR-001).
    attachment_names: tuple[tuple[str, str], ...]
    #: Who was invited: name, whether they are required, and what they answered. Who has
    #: accepted is half of what anyone wants to know before a meeting, and it is not in the
    #: schedule — a listing is compact by design, and this is the path that opens one.
    attendees: tuple[tuple[str, bool, str], ...] = ()


def fetch_calendar_event(account: Account, event_id: str) -> CalendarEventDetail | None:
    """Read one event by the identifier a schedule gave. None if the server has lost it.

    Occurrences of recurring series are not guaranteed to have been collected, so this is
    the only way to open one (FR-030). It reads and returns; it stores nothing (FR-031).
    """
    try:
        item_id, changekey = _split_handle(event_id)
    except ValueError:
        # Something that was never one of our handles. Refused before it reaches the wire.
        return None

    try:
        items = list(account.fetch(ids=[(item_id, changekey)]))
    except (ErrorItemNotFound, ErrorInvalidIdMalformed):
        return None
    if not items or isinstance(items[0], Exception):
        return None

    item = items[0]
    organizer = item.organizer
    body = item.body
    is_html = getattr(body, "body_type", "") == "HTML"
    rendered = _plain_text(body)
    content = markdownify_message.to_content(rendered if is_html else "", "" if is_html else rendered)
    return CalendarEventDetail(
        event_id=event_id,
        subject=_plain_text(item.subject),
        start=_as_plain_datetime(item.start),
        end=_as_plain_datetime(item.end),
        is_all_day=bool(item.is_all_day),
        organizer_name=_plain_text(organizer.name if organizer else ""),
        organizer_address=_plain_text(organizer.email_address if organizer else ""),
        content=content,
        attachment_names=tuple(
            (_plain_text(attachment.name), _plain_text(attachment.content_type))
            for attachment in (item.attachments or ())
        ),
        attendees=_attendees_of(item),
    )


#: What a response means, in the words a person would use.
#:
#: `Unknown` maps to nothing said at all, and that is the important entry. Exchange fills in
#: responses only on the *organiser's* copy of a meeting; read from an attendee's mailbox —
#: which is every meeting the owner did not call — every response comes back `Unknown`.
#: An unknown response differs from an explicit lack of reply.
RESPONSE_WORDS = {
    "Accept": "accepted",
    "Tentative": "tentative",
    "Decline": "declined",
    "Organizer": "organizer",
    "NoResponseReceived": "no response",
    "Unknown": "",
}


def _attendees_of(item) -> tuple[tuple[str, bool, str], ...]:
    """Everyone invited, required first, each with what they answered.

    Required and optional are kept apart rather than merged, because the distinction is the
    one a person uses to decide whether a meeting needs them.
    """
    collected = []
    invitations = (
        (True, getattr(item, "required_attendees", None)),
        (False, getattr(item, "optional_attendees", None)),
    )
    for required, invited in invitations:
        for attendee in invited or ():
            mailbox = getattr(attendee, "mailbox", None)
            name = _plain_text(getattr(mailbox, "name", "") or getattr(mailbox, "email_address", ""))
            if not name:
                continue
            answered = str(getattr(attendee, "response_type", "") or "")
            collected.append((name, required, RESPONSE_WORDS.get(answered, answered)))
    return tuple(collected)


def calendar_changed(account: Account, sync_cookie: str | None) -> tuple[bool, str]:
    """Has anything in the Calendar folder changed? Returns that, and the new cookie.

    Deliberately returns no events. This tells the service that a schedule may be stale; how
    the schedule actually looks is only ever answered by `calendar_events` (FR-027).

    A rejected cookie is not raised here as it is for mail folders. There is nothing to
    replay and nothing to lose: syncing afresh reports change, the cache is discarded, and
    the next request re-reads from Exchange, which is the correct outcome anyway.
    """
    folder = account.calendar
    try:
        changes = list(folder.sync_items(sync_state=sync_cookie, only_fields=CALENDAR_SYNC_FIELDS))
    except ErrorInvalidSyncStateData:
        changes = list(folder.sync_items(sync_state=None, only_fields=CALENDAR_SYNC_FIELDS))
    return bool(changes), folder.item_sync_state


def fetch_mime(account: Account, candidate_messages: list[CandidateMessage]) -> dict[str, bytes]:
    """Fetch the raw RFC 5322 message for each candidate, keyed by item id.

    The bytes are stored exactly as the server returns them, attachments included — the
    message is never parsed or re-serialized, which is what makes a stored message
    byte-identical to the server's copy (FR-013, SC-007).

    Items the server refuses are left out rather than failing the folder: one oversized
    or rejected message must not block the ones after it. exchangelib reports those in
    the result stream instead of raising, which is why the loop tests for an exception.
    """
    if not candidate_messages:
        return {}
    item_references = [(message.item_id, message.changekey) for message in candidate_messages]

    message_bodies = {}
    for item in account.fetch(ids=item_references, only_fields=["mime_content"]):
        if isinstance(item, Exception):
            continue
        message_bodies[item.id] = item.mime_content
    return message_bodies


def classify(error: Exception) -> str:
    """Decide whether this failure is worth retrying.

    Anything unrecognized is transient. The costs are not symmetric: calling a transient
    error permanent silently stops collecting a mailbox until somebody notices, while
    calling a permanent one transient costs a single wasted request per interval
    (research D5).
    """
    return PERMANENT_FAILURE if isinstance(error, PERMANENT_FAILURE_ERRORS) else TRANSIENT_FAILURE


def _the_error_itself(error: Exception) -> str:
    """The exception's class and message on one line, with nothing attached to it."""
    error_text = " ".join(str(error).split())
    return f"{type(error).__name__}: {error_text}" if error_text else type(error).__name__


def requested_back_off(error: Exception) -> float | None:
    """How many seconds the server asked us to stay away, where that is what failed.

    A request to back off that fits inside one request's retry budget is slept out by
    `FaultTolerance` and the caller never hears of it. Past the budget it gives up and
    raises this instead, carrying the wait it would have had to serve — and it records that
    wait nowhere (`protocol.py`, `FaultTolerance.back_off` raises before it sets
    `back_off_until`). So unless the caller honours it, nobody does, and the next poll
    walks straight back into the throttle.

    None means the failure says nothing about when to come back, and the poll interval
    decides as it always did.
    """
    return error.wait if isinstance(error, RateLimitError) else None


def describe(error: Exception) -> str:
    """The whole failure on one line, fit for the log.

    Keeps the exception class, which is the part that identifies the failure, and the whole
    message with it. Nothing is trimmed: a connection error arrives as a nested urllib3
    report, and the nested part is exactly where the cause is named — which host, which
    port, which certificate. Truncating it left the log saying a connection failed and not
    why, and the operator with nothing to act on (FR-027).

    Whatever the frames below attached with `add_note` follows the message, innermost
    first, so the line reads outwards from the request that failed. A protocol error names
    the host and nothing else — which folder, which messages, how far the pass had got are
    known where the call was made, and this is where they are written down. The exception
    travels on unchanged, so `classify` still sees what the server actually raised.

    Only the line breaks go, folded into spaces, so that one event is still one line and
    the log stays greppable.
    """
    attached = [" ".join(note.split()) for note in getattr(error, "__notes__", ())]
    return " — ".join([_the_error_itself(error), *attached])


def repeat_key(error: Exception) -> str:
    """What makes two failures the same failure, for suppression purposes.

    Only ever compared, never written down — `describe` is what the log gets. It exists
    because the error text carries the addresses of the objects involved, and an
    unreachable server would otherwise write a line per poll instead of one.

    Built from the exception alone, and deliberately not from the context attached to it.
    That context is the useful half of a log line and the volatile half: the batch a fetch
    asks for changes as soon as one more message arrives, so keying on it would call a
    stuck mailbox a fresh failure every pass — a line per poll again, the outage clock
    restarted each time, and the hour's notice to the owner postponed indefinitely.
    Whether this is the same outage is a question about the server, not about the request.
    """
    return VOLATILE_IN_ERROR_TEXT.sub("0x…", _the_error_itself(error))


#: Separates the two halves of an event handle. EWS identifiers and change keys are
#: base64, so this cannot occur inside either.
HANDLE_SEPARATOR = "|"


def _event_handle(item_id: str, changekey: str | None) -> str:
    """One string an agent can hold and hand back.

    Reading a single item needs both halves, measured against the server: a bare identifier
    is refused with "Id is malformed", and an empty change key with ErrorInvalidChangeKey.
    A *wrong* change key is accepted on a read, so a handle kept across an edit still opens
    its event rather than failing.
    """
    return f"{item_id}{HANDLE_SEPARATOR}{changekey or ''}"


def _split_handle(event_handle: str) -> tuple[str, str]:
    item_id, separator, changekey = event_handle.rpartition(HANDLE_SEPARATOR)
    if not separator:
        raise ValueError(f"not an event handle: {event_handle!r}")
    return item_id, changekey


def _as_ews_datetime(moment: datetime) -> EWSDateTime:
    """A boundary the caller cannot get subtly wrong.

    Two things measured against the library: it refuses a fixed-offset zone outright —
    `timezone(timedelta(hours=3))` raises "No time zone found with key UTC+03:00" — and it
    accepts a naive datetime silently, which would send a request whose meaning nobody
    knows. Converting to UTC handles every aware zone, named or not; a naive one is refused
    here rather than turned into a wrong answer.
    """
    if moment.tzinfo is None:
        raise ValueError(f"calendar range needs an aware datetime, got {moment!r}")
    return EWSDateTime.from_datetime(moment.astimezone(timezone.utc))


def _as_moment(value, calendar_zone) -> datetime:
    """A calendar boundary as an ordinary datetime, whether it arrived as one or not.

    An all-day event carries plain dates, not datetimes — `EWSDate`, which has no
    `timestamp()` — so converting it the way a timed event is converted raised, and any
    range holding one failed entirely. The mailbox that first showed this had six such
    events; the one before it had none, which is why nothing caught it earlier.

    A bare date means that day in the calendar's own zone, so that is what it becomes. The
    end EWS reports is exclusive, and is left that way: an event ending at midnight belongs
    to the day before, which is what `split_by_day` already assumes.
    """
    if not isinstance(value, datetime):
        return datetime.combine(value, time.min, tzinfo=calendar_zone).astimezone(timezone.utc)
    return _as_plain_datetime(value)


def _invited_to(item) -> tuple[tuple[str, str], ...]:
    """Everyone on the invitation as (name, address), the required before the optional.

    Both lists come back as None rather than empty when there is nobody in them, which is
    what an appointment somebody made for themselves looks like.

    A name is whatever the invitation carries, which for an address outside the
    organisation is sometimes the address again. Nothing is substituted here: a reader that
    wants a name or the address failing that can see which it got.
    """
    invited = []
    for people in (item.required_attendees, item.optional_attendees):
        for person in people or ():
            invited.append((_plain_text(person.mailbox.name),
                            _plain_text(person.mailbox.email_address)))
    return tuple(invited)


def _series_uid(item) -> str:
    """The UID every occurrence of one series shares, or "" for a meeting that happens once.

    Measured against the live server: three days of one daily meeting come back as three
    items with three identifiers and one UID between them, so the UID is what says "these
    are the same meeting repeating" to somebody who wants to ignore all of it at once.

    `type` is what tells an occurrence from a meeting that happens only once. The
    recurrence rule cannot: a range answer carries none — every item in one has
    `recurrence` of None, the expanded occurrences included — because the server has
    already applied it (research D1).
    """
    if _plain_text(item.type) in ("", SINGLE_EVENT):
        return ""
    return _plain_text(item.uid)


def _plain_text(value) -> str:
    """A field the server may simply not have sent, as a string.

    Calendar values arrive already decoded from XML, so unlike mail headers they need no
    recovery — only a missing subject or organiser turned into an empty string rather than
    None, so that every event has the fields the agent is promised.
    """
    return str(value) if value else ""


def _as_plain_datetime(moment: datetime) -> datetime:
    """Strip exchangelib's datetime subclass, keeping the instant.

    EWSDateTime refuses a stdlib timezone in astimezone(), so letting one escape this
    module would force every module downstream to know about exchangelib. The protocol
    layer owns the library's types; everyone else gets ordinary ones.
    """
    return datetime.fromtimestamp(moment.timestamp(), timezone.utc)


def _descend_folders(parent: Folder, excluded_folders: frozenset[str]) -> Iterator[Folder]:
    for child in parent.children:
        if _is_excluded(child, excluded_folders):
            continue
        if child.folder_class == MAIL_FOLDER_CLASS:
            yield child
        yield from _descend_folders(child, excluded_folders)


def _is_excluded(folder: Folder, excluded_folders: frozenset[str]) -> bool:
    if folder.DISTINGUISHED_FOLDER_ID in excluded_folders:
        return True
    return (folder.name or "").strip().lower() in excluded_folders
