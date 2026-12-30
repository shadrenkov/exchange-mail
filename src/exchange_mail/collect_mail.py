"""THE SCENARIO: collect mail from the configured mailboxes into the local store.

This is the file to open first — it says what the service does, in order, from all
mailboxes down to one message. Everything it needs is asked of `ews` (the protocol) and
`store` (persistence); neither calls back. Nothing here knows about timers, signals or
exit codes: that is `__main__`'s business.
"""

import io
import logging
import tempfile
import threading
import time
from collections.abc import Iterator
import zipfile
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path, PurePath

from exchangelib import Account
from exchangelib.folders import Folder

from . import (
    attachments,
    config,
    converter_process,
    ews,
    markdownify_attachment,
    markdownify_message,
    parse_mail,
    search_mail,
    store,
)

#: The Calendar folder files its cookie under a fixed name rather than a folder id.
#: There is one calendar per mailbox and its id is not needed to find it again.
CALENDAR_FOLDER_KEY = "calendar"
#: Limit the number of messages per request. Each message is committed separately.
FETCH_BATCH_SIZE = 50
#: Limit the size of the EWS response as well as the number of items.
FETCH_BATCH_BYTES = 8 * 1024 * 1024

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class CollectionResult:
    """What one pass over a mailbox achieved."""

    stored_count: int = 0
    skipped_count: int = 0

    def __add__(self, other: "CollectionResult") -> "CollectionResult":
        return CollectionResult(
            self.stored_count + other.stored_count,
            self.skipped_count + other.skipped_count,
        )


#: How long a mailbox may be out of contact before the owner is told, rather than only the
#: log. An hour, because that is long past a passing timeout and still inside the morning:
#: mail that is not arriving is worth interrupting someone about while the day can still be
#: rearranged around it. Below this the log is the right place — a server hiccup is not news.
TELL_THE_OWNER_AFTER_SECONDS = 3600

#: How long an unchanged failure goes unmentioned before the log says it again. An hour
#: gives at most 24 lines a day for a server that is down — against 1440 if every poll said
#: so, and against one for the whole outage, which is what hid a broken certificate for a day.
REPEAT_A_LASTING_FAILURE_AFTER_SECONDS = 3600


@dataclass
class MailboxState:
    """What the process remembers about one mailbox between passes.

    Deliberately not persisted: a restart re-tries every mailbox, which is what makes
    "fix the config and restart" the documented recovery (FR-022).
    """

    permanently_failed: bool = False
    #: The last failure's `ews.repeat_key`, not its text — see `_report_failure`.
    last_error: str | None = field(default=None, repr=False)
    #: When that failure first appeared, and when the log last mentioned it. Monotonic
    #: readings: the question they answer is how long it has gone on, and a duration must
    #: survive the clock being set.
    failing_since: float | None = field(default=None, repr=False)
    failure_last_logged_at: float | None = field(default=None, repr=False)
    #: Whether the owner has been told about *this* outage. One message per outage, however
    #: long it lasts; cleared the moment the mailbox answers again, so the next outage is
    #: told about afresh.
    owner_told_of_outage: bool = False
    #: When the server's own request to back off runs out, where it made one. Monotonic,
    #: like the readings above, and for the same reason. See `_asked_to_stay_away`.
    stay_away_until: float | None = field(default=None, repr=False)


def collect_all_mailboxes(
    settings: config.Settings,
    message_store: store.MessageStore,
    mailbox_states: dict[str, MailboxState],
    stop_requested: threading.Event,
    schedule_reader=None,
    dispatcher=None,
    tell_the_owner=None,
) -> None:
    """Visit every mailbox still worth visiting, once, in config order.

    Mailboxes are visited one after another and never concurrently (FR-009a): a handful
    of mailboxes against one Exchange server gains nothing from parallelism and would
    have to answer for both throttling and concurrent writes to the same database.

    A mailbox that fails ends its own turn and nothing more (FR-023). Whether it gets
    another turn depends on what kind of failure it was — see `_report_failure`.

    `stop_requested` is checked between mailboxes rather than acted on immediately, so
    the mailbox in flight finishes and commits before the service stops (FR-033).

    The document converter, if the pass started one, ends with the pass: what it took goes
    back to the system rather than waiting in the service for the next attachment.
    """
    try:
        _visit_every_mailbox(
            settings, message_store, mailbox_states, stop_requested,
            schedule_reader, dispatcher, tell_the_owner,
        )
    finally:
        converter_process.stop()


def _visit_every_mailbox(
    settings, message_store, mailbox_states, stop_requested, schedule_reader, dispatcher,
    tell_the_owner,
) -> None:
    reached_exchange = False
    for mailbox in settings.mailboxes:
        if stop_requested.is_set():
            return
        state = mailbox_states[mailbox.address]
        if state.permanently_failed:
            continue
        if _asked_to_stay_away(state):
            continue

        if not message_store.has_sync_state(mailbox.address):
            # A backfill can run far longer than the poll interval; silence would read
            # as a hang.
            log.info("[%s] first sync, backfill %dd", mailbox.address, settings.backfill_days)

        try:
            result = collect_mail(mailbox, message_store, settings, schedule_reader)
        except Exception as error:  # noqa: BLE001 — classify decides what it means
            _report_failure(
                mailbox.address, state, error, settings.poll_interval_seconds, tell_the_owner
            )
            continue

        reached_exchange = True
        # Recovered: let the next failure be reported even if it reads like the last one,
        # and let the next outage be worth telling the owner about again.
        state.last_error = None
        state.owner_told_of_outage = False
        state.stay_away_until = None

        _index_what_was_collected(message_store, settings)
        _dispatch_what_was_collected(message_store, mailbox.address, dispatcher)
        if result.stored_count:
            log.info("[%s] stored %d new", mailbox.address, result.stored_count)
        if result.skipped_count:
            log.error(
                "[%s] skipped %d message(s) the server refused",
                mailbox.address,
                result.skipped_count,
            )

    if reached_exchange and not stop_requested.is_set():
        _keep_the_schedule_warm(schedule_reader)


def _keep_the_schedule_warm(schedule_reader) -> None:
    """Read today and tomorrow into the schedule cache, once per pass.

    Here rather than next to `_follow_calendar`, for two reasons. It happens once however
    many mailboxes reported a change, so a change seen in three of them costs one range
    query rather than three. And a range query waits on Exchange for up to fifteen seconds,
    which is a thing to do after the mail is stored, never before it.

    This is the whole of the answer to "the first request after a change pays full price":
    the price is still paid, in a thread that is allowed to wait, instead of by whoever
    asked. Nothing is invalidated here and nothing is decided — a day already cached is not
    re-read, and which days are worth holding is `DAYS_KEPT_WARM`.

    Only after a pass that actually collected from a mailbox. A pass where every mailbox
    refused us, or where every one is being stayed away from, is no time to ask the same
    server for a calendar: it has just said no, and backing off is the point of the state
    the pass is in.

    A failure is logged and dropped, like the calendar following above: a cold cache costs
    the next reader fifteen seconds, and the mail of this pass is already stored.
    """
    if schedule_reader is None:
        return
    try:
        schedule_reader.warm_up()
    except Exception as error:  # noqa: BLE001 — the mail is already stored; this is extra
        log.warning("could not warm the schedule: %s", error)


def _dispatch_what_was_collected(message_store, mailbox_address: str, dispatcher) -> None:
    """Hand this mailbox's newly collected messages to the dispatcher, once each.

    Asked of the store rather than threaded down through fetching and storing, which buys
    two things. Collection genuinely knows nothing about what becomes of a message — it does
    not even carry a dispatcher through its call chain (FR-107). And a restart in the middle
    of a pass neither repeats a notification nor drops one, because what has been dispatched
    is a fact in the database rather than a position in a loop.

    Skip notifications for backfilled mail on the first sync.

    A failure here must not cost the mail. The messages are committed by the time this runs,
    so the worst case is a notification that never comes; a raised exception would abandon
    the mailbox instead (FR-108).
    """
    if dispatcher is None:
        return
    try:
        pending = message_store.messages_not_yet_dispatched(mailbox_address)
        if not pending:
            message_store.mark_first_sync_done(mailbox_address)
            message_store.commit()
            return

        backfilling = not message_store.first_sync_done(mailbox_address)
        if backfilling:
            log.info(
                "[%s] first sync, %d message(s) collected and not notified",
                mailbox_address,
                len(pending),
            )
        else:
            dispatcher.dispatch(pending)

        for message_id in pending:
            message_store.mark_dispatched(message_id)
        message_store.mark_first_sync_done(mailbox_address)
        message_store.commit()
    except Exception as error:  # noqa: BLE001 — collecting mail matters more than announcing it
        log.error("[%s] dispatch failed, mail is collected regardless — %s", mailbox_address, error)
        message_store.rollback()


def _index_what_was_collected(message_store, settings) -> None:
    """Make what this pass collected searchable, before the next pass begins.

    Runs here so that a message is searchable without a separate step (FR-019), and silently:
    steady state writes nothing to the log, because the collection lines already say what
    arrived (FR-023c).

    A failure indexing must never cost the mail. The messages are committed by the time this
    runs, so the worst case is that they are searchable one pass later — where a raised
    exception here would abandon the mailbox (FR-023, FR-047).
    """
    quiet = logging.getLogger(f"{__name__}.indexing")
    quiet.setLevel(logging.WARNING)
    try:
        search_mail.build_full_text_index(message_store, settings, quiet)
        search_mail.build_semantic_index(message_store, settings, quiet)
    except Exception as error:  # noqa: BLE001 — collected mail matters more than indexed mail
        log.warning("could not index what was collected: %s", ews.describe(error))


def collect_mail(
    mailbox: config.MailboxConfig,
    message_store: store.MessageStore,
    settings: config.Settings,
    schedule_reader=None,
) -> CollectionResult:
    """Collect everything new from one mailbox, and notice whether the calendar moved.

    Opening the session says so when it fails, which is the first thing a reader needs to
    know: the server would not talk to us at all, rather than one request being too heavy
    for it. Between them the four notes partition every way a pass can fail — `connecting`,
    nothing at all for the folder tree that would not list, `listing <folder>` for a
    folder's own sync, and the request itself for a fetch — so the line always says how far
    the service got before the connection broke.
    """
    try:
        account = ews.connect(mailbox)
    except Exception as error:
        error.add_note("connecting")
        raise
    result = CollectionResult()
    for folder in ews.collectable_folders(account, mailbox.exclusions):
        result += _collect_folder(account, folder, mailbox, message_store, settings)
    _follow_calendar(account, mailbox, message_store, schedule_reader)
    return result


def _follow_calendar(account, mailbox, message_store, schedule_reader) -> None:
    """Ask whether the Calendar folder changed, and discard the schedule cache if it did.

    The owner can add, move or delete a meeting with no message sent, so invitations are
    not a signal (FR-026). This asks one question and builds nothing: how the schedule
    actually looks is only ever answered by a range query (FR-027).

    A failure here is logged and dropped. Mail collection has already succeeded by this
    point, and a stale cache is worth far less than the messages just stored.
    """
    if schedule_reader is None:
        return
    try:
        previous_cookie = message_store.get_sync_cookie(mailbox.address, CALENDAR_FOLDER_KEY)
        changed, cookie = ews.calendar_changed(account, previous_cookie)
        message_store.set_sync_cookie(mailbox.address, CALENDAR_FOLDER_KEY, cookie)
        # The answer arrived, so a day already read is current as of now, whichever way the
        # answer went. Recorded before the discard below: what this says is "Exchange was
        # reachable at this moment", and that is true the instant the answer is in hand.
        schedule_reader.calendar_checked(mailbox.address)
        if changed and previous_cookie is not None:
            # On the very first pass everything reads as a change, and there is nothing
            # cached to discard anyway.
            schedule_reader.forget_everything()
    except Exception as error:  # noqa: BLE001 — the mail is already stored; this is extra
        log.warning("[%s] could not follow the calendar: %s", mailbox.address, error)


def _collect_folder(
    account: Account,
    folder: Folder,
    mailbox: config.MailboxConfig,
    message_store: store.MessageStore,
    settings: config.Settings,
) -> CollectionResult:
    """Sync one folder, fetch only what is worth keeping, store it, then record how far we got.

    Three things happen in a deliberate order.

    First the sync carries identifiers and dates alone, so what to keep is decided before
    any message body crosses the network. Then the messages are written and committed.
    Only then is the new cookie recorded — if the process dies in between, the next run
    re-reports those messages and the store drops them as duplicates, so there is no
    partial state to repair (FR-024).
    """
    previous_cookie = message_store.get_sync_cookie(mailbox.address, folder.id)
    try:
        candidate_messages, new_cookie = ews.sync_folder(folder, previous_cookie)
    except ews.SyncStateRejected:
        # The cookie aged out. Forget it and start the folder over on the next cycle;
        # dedupe makes the re-sync cost bandwidth and nothing else.
        message_store.clear_sync_cookie(mailbox.address, folder.id)
        return CollectionResult()
    except Exception as error:
        error.add_note(f"listing {folder.name}")
        raise

    messages_to_fetch = _select_messages_to_fetch(
        candidate_messages,
        mailbox,
        message_store,
        settings.backfill_days,
        is_first_sync=previous_cookie is None,
    )

    result = CollectionResult()
    for batch in _fetch_batches(messages_to_fetch):
        try:
            result += _collect_batch(account, folder, mailbox, message_store, settings, batch)
        except Exception as error:
            # How far the folder got is the question the cookie answers an hour later, and
            # the one an operator asks first: a pass that stores nothing before failing is a
            # pass that will fail in the same place next time, because the cookie below is
            # never reached and the batch is rebuilt from the same unstored messages.
            error.add_note(
                f"{result.stored_count} of {len(messages_to_fetch)} message(s) stored "
                f"before it, in {folder.name}"
            )
            raise

    message_store.set_sync_cookie(mailbox.address, folder.id, new_cookie)
    return result


def _fetch_batches(messages: list[ews.CandidateMessage]) -> Iterator[list[ews.CandidateMessage]]:
    """Group messages into requests the server can actually answer.

    Two bounds, and a batch closes on whichever comes first: the number of messages, which
    keeps a request from carrying thousands of tiny items, and their combined weight, which
    is what a read timeout is really about.

    A message heavier than the whole budget goes on its own rather than being skipped. It is
    still one request, and the smallest one that can carry it.
    """
    batch: list[ews.CandidateMessage] = []
    batch_bytes = 0
    for message in messages:
        too_many = len(batch) >= FETCH_BATCH_SIZE
        too_heavy = batch_bytes + message.size_bytes > FETCH_BATCH_BYTES
        if batch and (too_many or too_heavy):
            yield batch
            batch, batch_bytes = [], 0
        batch.append(message)
        batch_bytes += message.size_bytes
    if batch:
        yield batch


def _what_the_fetch_was_asking_for(batch: list[ews.CandidateMessage]) -> str:
    """The request a fetch died on, in one line, heaviest message first.

    This is what tells an operator which message a server keeps cutting the connection on.
    Without it the log said a connection broke and left the reader with the mailbox's name
    and nothing else — while that mailbox stopped collecting altogether, because the sync
    cookie is written only once every batch is stored and the next pass rebuilds the same
    batch from the same unstored messages.

    Heaviest first, because that is the suspect: a response the server begins and abandons
    mid-stream is a response it could not finish, and the batch's own order — the order the
    mail arrived in — says nothing about weight.

    Sizes are in kilobytes throughout, one unit for every message, so that two of them can
    be compared at a glance; in megabytes the median message rounds to 0.0 and the
    comparison is lost.

    A message is named by its dedupe key — the Internet Message-ID where there is one. That
    is what the store files it under and what a person can search for, here or in Outlook.
    The EWS item id is a few hundred characters of base64 and would bury the line.
    """
    total_bytes = sum(message.size_bytes for message in batch)
    heaviest_first = sorted(batch, key=lambda message: message.size_bytes, reverse=True)
    each = "; ".join(
        f"{message.size_bytes // 1024} KB {message.dedupe_key} "
        f"received {message.received_time.isoformat(timespec='seconds')}"
        for message in heaviest_first
    )
    return f"fetching {len(batch)} message(s), {total_bytes // 1024} KB: {each}"


def _collect_batch(
    account: Account,
    folder: Folder,
    mailbox: config.MailboxConfig,
    message_store: store.MessageStore,
    settings: config.Settings,
    batch: list[ews.CandidateMessage],
) -> CollectionResult:
    """Fetch one batch, then store each message in it as a transaction of its own.

    Batching limits memory use. Each message and its attachment links are committed
    together, so a crash cannot leave a partially stored message.
    """
    try:
        message_bodies = ews.fetch_mime(account, batch)
    except Exception as error:
        # Re-raised as it is, not wrapped: the class is what `ews.classify` reads to decide
        # whether this mailbox is worth another turn, and only the context travels with it.
        error.add_note(_what_the_fetch_was_asking_for(batch))
        raise

    stored_count = 0
    skipped_count = 0
    for message in batch:
        mime_content = message_bodies.get(message.item_id)
        if mime_content is None:
            # Refused by the server — too large, or withdrawn between the sync and the
            # fetch. The folder carries on; the count is logged so that mail silently
            # missing from the store is never a surprise.
            skipped_count += 1
            continue
        try:
            parsed = parse_mail.parse_message(
                mime_content,
                settings.attachment_min_image_bytes,
                settings.attachment_min_image_pixels,
            )
        except Exception:  # noqa: BLE001 — one unparseable message must not cost the rest
            skipped_count += 1
            continue
        if _store_parsed(mailbox, message_store, settings, folder, message, parsed) is not None:
            stored_count += 1
        # One message, one transaction: everything before this is already durable, so a
        # crash here costs this message and no other.
        message_store.commit()

    return CollectionResult(stored_count, skipped_count)


#: Why an attachment carries no Markdown. Empty text has six meanings and only two of them
#: are worth a log line; without this an operator cannot tell a policy decision from a
#: broken converter (data-model.md).
MARKDOWN_CONVERTED = "converted"
MARKDOWN_UNSUPPORTED = "unsupported"
MARKDOWN_UNTRUSTED = "untrusted"
MARKDOWN_TOO_LARGE = "too_large"
MARKDOWN_FAILED = "failed"
MARKDOWN_UNAVAILABLE = "unavailable"


#: Bounds on what an archive may expand to, checked before a byte is extracted. A ZIP
#: declares its uncompressed sizes in its own directory, so a bomb costs nothing to refuse
#: (research D5).
MAX_ARCHIVE_ENTRIES = 100
MAX_ARCHIVE_TOTAL_BYTES = 100 * 1024 * 1024

ARCHIVE_SUFFIXES = frozenset({".zip"})


TEMPORARY_DIRNAME = "tmp"


@dataclass(frozen=True)
class AttachmentToStore:
    """An attachment on its way to the store, whether it arrived directly or inside an archive."""

    content: bytes
    declared_name: str
    content_type: str
    content_id: str
    is_inline: bool
    from_archive: str = ""

    @classmethod
    def from_parsed(cls, attachment: parse_mail.ParsedAttachment) -> "AttachmentToStore":
        return cls(
            content=attachment.content,
            declared_name=attachment.declared_name,
            content_type=attachment.content_type,
            content_id=attachment.content_id,
            is_inline=attachment.is_inline,
        )


@dataclass(frozen=True)
class ExtractedEntry:
    """One file taken out of an archive, on its way to becoming an attachment."""

    content: bytes
    declared_name: str


def is_archive(filename: str) -> bool:
    return PurePath(filename).suffix.lower() in ARCHIVE_SUFFIXES


def extract_archive_entries(content: bytes, working_root: Path) -> list[ExtractedEntry]:
    """Everything inside an archive, or nothing if the archive cannot be trusted.

    Refused before a byte is written when the archive declares more than the limits allow.
    A ZIP states each entry's uncompressed size in its own directory, so a bomb is turned
    away without expanding it — an archive of 48 KB claiming 50 MB is visible for what it
    is (research D5).

    An entry that is itself an archive is returned as a file, not unpacked: one level, no
    recursion, no depth counter to get wrong (FR-016).

    Raises on an archive that cannot be opened — encrypted or corrupt — so the caller can
    record the failure and keep the file as an ordinary attachment (FR-017).
    """
    with zipfile.ZipFile(io.BytesIO(content)) as archive:
        members = [info for info in archive.infolist() if not info.is_dir()]

        if len(members) > MAX_ARCHIVE_ENTRIES:
            raise ArchiveRefused(f"{len(members)} entries, over the {MAX_ARCHIVE_ENTRIES} limit")
        declared_total = sum(info.file_size for info in members)
        if declared_total > MAX_ARCHIVE_TOTAL_BYTES:
            raise ArchiveRefused(
                f"declares {declared_total} bytes, over the {MAX_ARCHIVE_TOTAL_BYTES} limit"
            )

        working_root.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=working_root) as directory:
            extraction_root = Path(directory).resolve()
            entries = []
            for info in members:
                written = Path(archive.extract(info, path=extraction_root)).resolve()
                # zipfile already neutralises "../../escape.txt" and "/absolute.txt", which
                # research D5 verified. It is checked anyway: a guarantee being depended
                # upon is worth asserting, and the cost is one comparison (FR-014).
                if not written.is_relative_to(extraction_root):
                    raise ArchiveRefused(f"entry {info.filename!r} escapes the extraction directory")
                entries.append(
                    ExtractedEntry(content=written.read_bytes(), declared_name=PurePath(info.filename).name)
                )
            return entries


class ArchiveRefused(Exception):
    """The archive was not trustworthy enough to unpack."""


def is_trusted_sender(sender_address: str, trusted_domains: frozenset[str]) -> bool:
    """Whether this sender's attachments may be handed to a document parser.

    The domain is the part after the final `@`, lowercased. A subdomain does not match its
    parent — `mail.example.com` is not `example.com` — so a list entry means exactly itself and
    nothing broader.

    This is not authentication. The address is not verified and could be forged; the list
    bounds accidental exposure, not a determined attacker (FR-009, FR-010).
    """
    _, separator, domain = (sender_address or "").rpartition("@")
    if not separator:
        return False
    return domain.strip().lower() in trusted_domains


def _convert_attachment(
    message_store: store.MessageStore,
    settings: config.Settings,
    content: bytes,
    declared_name: str,
    content_hash: str,
    relative_path: str,
) -> None:
    """Turn one stored attachment into Markdown, or record why it stayed unconverted.

    Every path through here ends in a state, because "no Markdown" is not one answer but
    several and a reader needs to tell them apart. Only two are logged: a document skipped
    for size, and a conversion that failed. The rest are ordinary — a log line for every
    unconverted signature image is a log nobody reads.
    """
    models_root = markdownify_attachment.models_for(message_store.database_path)

    if len(content) > settings.attachment_max_convert_bytes:
        # The one state in this feature worth a log line. An operator looking for a
        # document's text needs to find out why it is missing; the other five are ordinary
        # and stay silent (FR-006d).
        log.info(
            "[%s] not converted: %d bytes, over the %d limit",
            declared_name,
            len(content),
            settings.attachment_max_convert_bytes,
        )
        message_store.set_markdown(content_hash, "", "", MARKDOWN_TOO_LARGE)
        return

    if not markdownify_attachment.is_convertible(declared_name):
        message_store.set_markdown(content_hash, "", "", MARKDOWN_UNSUPPORTED)
        return

    try:
        # Inside the guard with the conversion itself: a converter that fails to load is as
        # much one document's failure as a document that fails to convert, and outside it
        # the error failed the whole message and the cycle retried that message forever.
        if not markdownify_attachment.is_installed():
            message_store.set_markdown(content_hash, "", "", MARKDOWN_UNAVAILABLE)
            return
        markdown = converter_process.extract(content, declared_name, models_root)
    except Exception as error:  # noqa: BLE001 — one bad document must not cost the message
        log.error("[%s] conversion failed: %s", declared_name, ews.describe(error))
        message_store.set_markdown(content_hash, "", "", MARKDOWN_FAILED)
        return

    if markdown is None:
        message_store.set_markdown(content_hash, "", "", MARKDOWN_UNSUPPORTED)
        return

    markdown_path = attachments.write_markdown(message_store, relative_path, markdown)
    message_store.set_markdown(content_hash, markdown, markdown_path, MARKDOWN_CONVERTED)


def _store_parsed(
    mailbox: config.MailboxConfig,
    message_store: store.MessageStore,
    settings: config.Settings,
    folder: Folder,
    message: ews.CandidateMessage,
    parsed: parse_mail.ParsedMessage,
) -> bool:
    """Put the attachments in place, then the message that refers to them.

    Attachments come first because the HTML body cannot be finished until their paths are
    known. Storing them for a message that turns out to be already held costs nothing: the
    content is found by hash and no file is written.
    """
    sender_folder = attachments.folder_name_for(parsed.sender_name, parsed.sender_address)
    sender_is_trusted = is_trusted_sender(parsed.sender_address, settings.trusted_domains)
    stored_attachments = []
    paths_by_content_id = {}

    for attachment in _attachments_and_archive_entries(parsed.attachments, mailbox, message_store):
        stem, extension = attachments.split_file_name(attachment.declared_name)
        relative_path, content_hash = attachments.store_attachment(
            message_store,
            attachment.content,
            attachment.content_type,
            sender_folder,
            stem,
            extension,
            from_archive=attachment.from_archive,
        )
        if message_store.markdown_state_unset(content_hash):
            if not sender_is_trusted:
                # Not a failure and not logged: mail from outside the list is the ordinary
                # case, and a line for each would drown the log it is meant to keep useful.
                message_store.set_markdown(content_hash, "", "", MARKDOWN_UNTRUSTED)
            else:
                _convert_attachment(
                    message_store,
                    settings,
                    attachment.content,
                    attachment.declared_name,
                    content_hash,
                    relative_path,
                )
        stored_attachments.append((content_hash, attachment))
        if attachment.content_id:
            paths_by_content_id[attachment.content_id] = relative_path

    # The content is built here rather than during parsing, because only now is it known where
    # each inline image was stored. Built earlier it would carry `cid:` references, which name a
    # part of a MIME message nobody keeps — so the pictures would be dropped from the markdown
    # and the message would read as if they had never been there.
    body_html = parse_mail.rewrite_inline_references(parsed.body_html, paths_by_content_id)
    content = (
        markdownify_message.to_content(body_html, parsed.body_text)
        if paths_by_content_id
        else parsed.content
    )

    message_id = message_store.add_message(
        mailbox_address=mailbox.address,
        # What every later write to Exchange acts on: the server's own handle for this item,
        # as the sync reported it (research D4).
        item_id=message.item_id,
        dedupe_key=message.dedupe_key,
        folder_name=folder.name,
        received_time=message.received_time,
        conversation_id=parsed.conversation_id,
        sender_address=parsed.sender_address,
        sender_name=parsed.sender_name,
        recipients=parsed.recipients,
        cc=parsed.cc,
        subject=parsed.subject,
        body_text=parsed.body_text,
        body_html=body_html,
        content=content,
        item_kind=parsed.item_kind,
        calendar_part=parsed.calendar_part,
    )
    if message_id is None:
        return None

    for content_hash, attachment in stored_attachments:
        message_store.link_attachment(
            message_id, content_hash, attachment.declared_name, attachment.is_inline
        )
    return message_id


def _attachments_and_archive_entries(
    parsed_attachments: tuple[parse_mail.ParsedAttachment, ...],
    mailbox: config.MailboxConfig,
    message_store: store.MessageStore,
) -> list["AttachmentToStore"]:
    """Every attachment, with archive contents unpacked alongside them.

    An archive yields its entries *and* stays an attachment itself: it is a container, so
    it is stored but never converted (FR-013b). An entry that is itself an archive is left
    as a file — one level, no recursion (FR-016).

    An archive that cannot be trusted or cannot be opened stays a plain attachment and the
    reason is logged; it never costs the message (FR-017, FR-022).
    """
    working_root = message_store.database_path.parent / TEMPORARY_DIRNAME
    to_store = []

    for attachment in parsed_attachments:
        to_store.append(AttachmentToStore.from_parsed(attachment))
        if not is_archive(attachment.declared_name):
            continue
        try:
            entries = extract_archive_entries(attachment.content, working_root)
        except (ArchiveRefused, zipfile.BadZipFile, RuntimeError, OSError) as error:
            log.error("[%s] archive not unpacked: %s", attachment.declared_name, error)
            continue
        for entry in entries:
            to_store.append(
                AttachmentToStore(
                    content=entry.content,
                    declared_name=entry.declared_name,
                    content_type="application/octet-stream",
                    content_id="",
                    is_inline=False,
                    from_archive=attachment.declared_name,
                )
            )
    return to_store


def _select_messages_to_fetch(
    candidate_messages: list[ews.CandidateMessage],
    mailbox: config.MailboxConfig,
    message_store: store.MessageStore,
    backfill_days: int,
    is_first_sync: bool,
) -> list[ews.CandidateMessage]:
    """Narrow the server's report down to the messages actually worth downloading.

    The first sync takes a snapshot within the backfill window. After that only a
    creation can bring new mail. An update can refer to a message deliberately left
    outside that snapshot, for example when the owner marks old mail read. A creation
    can be older than the window if the service was down (FR-012, FR-017).

    Deduplicate before any message body crosses the network (FR-015, SC-002).

    Process the oldest messages first. Using the newest-first ordering from
    `SyncFolderItems` would reverse a backfill.

    An inline image shared by several messages is filed under whoever is stored first,
    so a picture sent in the morning and quoted back in the afternoon was filed under the
    afternoon's sender. The store is meant to be browsable by a person, and a picture
    belongs to whoever sent it first.
    """
    if is_first_sync:
        cutoff_time = datetime.now(timezone.utc) - timedelta(days=backfill_days)
        candidate_messages = [
            message for message in candidate_messages if message.received_time >= cutoff_time
        ]
    else:
        candidate_messages = [
            message for message in candidate_messages if message.change_type == "create"
        ]

    already_stored = message_store.known_keys(
        mailbox.address, [message.dedupe_key for message in candidate_messages]
    )
    wanted = [
        message for message in candidate_messages if message.dedupe_key not in already_stored
    ]
    return sorted(wanted, key=lambda message: message.received_time)


def _asked_to_stay_away(state: MailboxState) -> bool:
    """Whether the server's own request to leave this mailbox alone still stands.

    Exchange answers a client that is asking too much by naming the seconds it should be
    silent for, and `exchangelib` serves such a sentence itself while it fits inside one
    request's retry budget. Past that it gives up and reports how long the wait would have
    been, which is what put the deadline here — and from that moment honouring it is ours
    to do.

    A poll before the back-off period expires can prolong throttling.

    The other mailboxes are not held up meanwhile — the pass simply moves on to them, which
    is why the wait is recorded rather than slept through.
    """
    return state.stay_away_until is not None and time.monotonic() < state.stay_away_until


def _tell_the_owner_of_a_lasting_outage(
    mailbox_address: str, state: MailboxState, now: float, tell_the_owner
) -> None:
    """Interrupt the owner once, an hour into one mailbox being out of contact.

    Once per outage and not once per hour: the second message says nothing the first did not,
    and a message that repeats while nothing changes is one the reader learns to ignore. The
    log is where an outage is followed; this is only the moment it stops being the log's
    business alone.

    Sent while the outage is still going on, so it says how long rather than how long it
    lasted. Recovery is silent — `collect_all_mailboxes` clears the flag, and the next
    outage is told about afresh.
    """
    if tell_the_owner is None or state.owner_told_of_outage:
        return
    lasted = now - state.failing_since
    if lasted < TELL_THE_OWNER_AFTER_SECONDS:
        return
    state.owner_told_of_outage = True
    tell_the_owner(
        f"⚠️ Unable to reach {mailbox_address} for {lasted / 3600:.0f} h. "
        f"Collection is paused for this mailbox. Check sync.log."
    )


def _report_failure(
    mailbox_address: str,
    state: MailboxState,
    error: Exception,
    poll_interval_seconds: int,
    tell_the_owner=None,
) -> None:
    """Log a failure, tell the owner if it has lasted, and decide whether to try again.

    Three different audiences, so three different thresholds. The log gets every distinct
    failure at once. The log gets a lasting one again hourly, because silence reads as health.
    The owner gets interrupted once per outage, and only after an hour — long past a passing
    timeout, and while a day whose mail is not arriving can still be rearranged.

    `tell_the_owner` takes one sentence and returns at once. It is passed in rather than
    reached for, so this file still knows nothing about Telegram, and a service configured
    with no interface simply has nobody to tell.
    """
    description = ews.describe(error)

    if ews.classify(error) == ews.PERMANENT_FAILURE:
        state.permanently_failed = True
        log.error("[%s] permanent, mailbox abandoned — %s", mailbox_address, description)
        return

    # Compared on the exception rather than on the line that gets logged: the text carries
    # the addresses of the objects urllib3 was holding, new on every attempt, and the context
    # attached to it names a batch that grows as mail arrives. Neither of those makes this a
    # different outage — see `ews.repeat_key`.
    seen_before = ews.repeat_key(error)
    now = time.monotonic()

    # When the server has named its own interval, that is the one that gets honoured and the
    # one the log quotes. Saying "retry in 60s" while obeying 320 would be the log describing
    # a service other than this one.
    requested_back_off = ews.requested_back_off(error)
    if requested_back_off is None:
        retry_in_seconds = poll_interval_seconds
    else:
        retry_in_seconds = requested_back_off
        state.stay_away_until = now + requested_back_off

    if state.last_error == seen_before:
        _tell_the_owner_of_a_lasting_outage(mailbox_address, state, now, tell_the_owner)
        # Same failure as last time. Saying so every interval would cost 1440 lines a day for
        # one unreachable server and destroy the log's usefulness (FR-027) — but saying it
        # once and then nothing made a mailbox that had been failing for a day look like a
        # mailbox with no new mail, which is how a broken certificate went unnoticed for 22
        # hours. So it is repeated rarely, and says how long it has been going on: the thing
        # a reader actually needs and the thing one line at the start cannot tell them.
        if now - state.failure_last_logged_at < REPEAT_A_LASTING_FAILURE_AFTER_SECONDS:
            return
        state.failure_last_logged_at = now
        log.error(
            "[%s] still failing after %.1f h, retry in %ds — %s",
            mailbox_address,
            (now - state.failing_since) / 3600,
            retry_in_seconds,
            description,
        )
        return
    state.last_error = seen_before
    state.failing_since = now
    state.failure_last_logged_at = now
    log.error(
        "[%s] transient, retry in %ds — %s", mailbox_address, retry_in_seconds, description
    )
