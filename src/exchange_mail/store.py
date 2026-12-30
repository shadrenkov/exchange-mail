"""The local SQLite store: collected mail, and how far each folder has been synced.

Append-only. Nothing here ever updates or deletes a stored message, so a change on the
server cannot remove mail that was already collected (FR-019).

The write ordering matters more than anything else in this module. Within a folder, the
messages are committed first and the sync cookie second. A crash between the two replays
some messages on the next run, and the unique constraint drops them — which is why a
half-finished cycle needs no resume bookkeeping (FR-024, research D4).
"""

import contextlib
import json
import secrets
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

#: How long a connection waits for a lock before giving up. Generous on purpose: the
#: alternative to waiting is failing, and nothing here is latency-sensitive enough to
#: prefer the failure.
LOCK_WAIT_MS = 5000
DATABASE_FILENAME = "mail.db"
ATTACHMENTS_DIRNAME = "attachments"
SECRET_FILENAME = "attachment_secret"

#: Long enough that guessing is hopeless, short enough to sit in a URL.
SECRET_BYTES = 32


class StaleDatabaseError(Exception):
    """The database on disk predates this version of the schema."""


class ReplyNotClaimed(Exception):
    """This reply may not be sent. Carries the sentence the owner is shown."""

#: SQLite takes at most 32766 bound parameters; stay far below it and batch.
KEY_LOOKUP_BATCH = 500

#: Columns the parsed message table must have. Checked on open so that a database from
#: before feature 002 fails with an instruction instead of a bare SQL error (research D7).
PARSED_COLUMNS = frozenset(
    {"conversation_id", "sender_address", "sender_name", "recipients", "cc", "subject",
     "body_text", "body_html"}
)

#: Columns the attachment table must have. Checked on open for the same reason as
#: PARSED_COLUMNS: a database from feature 002 must fail with an instruction, not with a
#: missing-column error deep inside an insert.
MARKDOWN_STATE_COLUMNS = frozenset({"markdown", "markdown_path", "markdown_state", "from_archive"})

SCHEMA = """
CREATE TABLE IF NOT EXISTS message (
  id             INTEGER PRIMARY KEY,
  mailbox        TEXT NOT NULL,
  -- The EWS item id, as SyncFolderItems reported it when the message was collected. Every
  -- write to Exchange -- a flag, a reply -- acts on this and nothing else: it is the handle
  -- the server itself hands out, and looking a message up by Message-ID instead would be a
  -- folder-by-folder scan on every action (research D4). Required, with no default: a row
  -- without one could not be acted on, and a store from before it is refused rather than
  -- migrated.
  item_id        TEXT NOT NULL,
  dedupe_key     TEXT NOT NULL,
  folder_name    TEXT NOT NULL,
  received_time  TEXT NOT NULL,
  collected_time TEXT NOT NULL,
  conversation_id TEXT NOT NULL,
  sender_address TEXT NOT NULL,
  sender_name    TEXT NOT NULL,
  recipients     TEXT NOT NULL,
  cc             TEXT NOT NULL,
  subject        TEXT NOT NULL,
  body_text      TEXT NOT NULL,
  body_html      TEXT NOT NULL,
  -- The body as an agent sees it: structure kept, presentation gone. Derived once, here,
  -- from body_html or body_text. Those two stay as the source to re-derive from when the
  -- conversion improves, and nothing above this module reads them (research D3).
  content        TEXT NOT NULL DEFAULT '',
  -- What kind of item this is. Rows written before this column existed read 'unknown',
  -- which is true: the raw message is not kept, so they cannot be classified without
  -- being collected again. Defaulting them to 'mail' would be a guess, and wrong for the
  -- invitations already stored.
  item_kind      TEXT NOT NULL DEFAULT 'unknown',
  -- The text/calendar part verbatim, for a message that carries one. Kept whole rather than
  -- reduced to the date something wanted first: it also holds the recurrence rule, the
  -- location and the meeting's own identifier, and none of that can be recovered later --
  -- the raw message is not stored, and Outlook deletes an invitation from the mailbox once
  -- it has been answered, so it is not on the server either. A few kilobytes when present.
  calendar_part  TEXT NOT NULL DEFAULT '',
  UNIQUE (mailbox, dedupe_key)
);

-- Leading on conversation_id finds a conversation without touching another row; carrying
-- received_time means the rows come back already ordered (FR-010, SC-003).
CREATE INDEX IF NOT EXISTS message_conversation ON message (conversation_id, received_time);

-- Every listing is a range over received_time ordered by it. message_conversation leads
-- on conversation_id and cannot serve that (research D8).
CREATE INDEX IF NOT EXISTS message_received ON message (received_time);

-- One attempt to send a reply that passed the guard. A refusal is not a row: it sends nothing
-- and counts against nothing, so the log is enough (FR-011). The row is written BEFORE the
-- send, inside the transaction that counts the cap, so two interfaces cannot both see the last
-- free slot and both use it (research D3).
CREATE TABLE IF NOT EXISTS message_replies (
  id           INTEGER PRIMARY KEY,
  claimed_at   TEXT NOT NULL,              -- UTC, ISO 8601
  interface    TEXT NOT NULL,              -- 'telegram' | 'mcp'
  message_id   INTEGER NOT NULL,           -- the stored message answered
  recipients   TEXT NOT NULL,              -- JSON list of addresses, as sent
  outcome      TEXT NOT NULL,              -- 'pending' | 'sent' | 'failed' | 'unknown'
  -- 'telegram:<bot>:<chat>:<owner message id>', NULL for MCP. UNIQUE, so the same Telegram
  -- update delivered twice collides here instead of sending a second reply (FR-018).
  request_key  TEXT UNIQUE
);

-- The cap is a count over the last 24 hours, and this is what it reads.
CREATE INDEX IF NOT EXISTS message_replies_claimed ON message_replies (claimed_at);

CREATE TABLE IF NOT EXISTS attachment_file (
  content_hash     TEXT PRIMARY KEY,
  relative_path    TEXT NOT NULL UNIQUE,
  byte_size        INTEGER NOT NULL,
  content_type     TEXT NOT NULL,
  first_seen_time  TEXT NOT NULL,
  -- Empty markdown has six different meanings; markdown_state says which, so that a
  -- silent policy decision is never mistaken for a broken converter.
  markdown         TEXT NOT NULL DEFAULT '',
  markdown_path    TEXT NOT NULL DEFAULT '',
  markdown_state TEXT NOT NULL DEFAULT '',
  from_archive     TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS message_attachment (
  message_id   INTEGER NOT NULL,
  content_hash TEXT NOT NULL,
  filename     TEXT NOT NULL,
  is_inline    INTEGER NOT NULL,
  PRIMARY KEY (message_id, content_hash)
);

CREATE INDEX IF NOT EXISTS message_attachment_message ON message_attachment (message_id);

CREATE TABLE IF NOT EXISTS sync_state (
  mailbox      TEXT NOT NULL,
  folder_id    TEXT NOT NULL,
  sync_cookie  TEXT NOT NULL,
  updated_time TEXT NOT NULL,
  PRIMARY KEY (mailbox, folder_id)
);

-- Search. Everything below is derived from the tables above and can be dropped and rebuilt
-- without losing mail, which is what the `search_` prefix is there to say at a glance.

-- FTS5 only maps terms to rowids. The text is already stored in `message`.
-- Both columns hold *stemmed* text; the query is stemmed the same way before it is matched.
-- rowid IS message.id.
CREATE VIRTUAL TABLE IF NOT EXISTS search_full_text_message USING fts5(
  subject, body,
  content='',
  tokenize='unicode61'
);

-- rowid IS attachment_file.rowid.
CREATE VIRTUAL TABLE IF NOT EXISTS search_full_text_attachment USING fts5(
  filename, extracted_text,
  content='',
  tokenize='unicode61'
);

-- Lookups: the fast path for a name, a subject or a filename, where the promise is
-- containment anywhere in the field rather than whole-word matching. FTS5's trigram
-- tokenizer exists precisely to make `LIKE '%x%'` an index lookup instead of a scan, so
-- a query can match part of a subject or filename.
--
-- Stored rather than contentless, because LIKE has to see the value to confirm a trigram
-- candidate.
--
-- Text is written lowercased, so matching needs no case folding at query time. SQLite's own
-- lower() folds ASCII only.
CREATE VIRTUAL TABLE IF NOT EXISTS search_lookup_message USING fts5(
  subject, sender, tokenize='trigram'
);

CREATE VIRTUAL TABLE IF NOT EXISTS search_lookup_attachment USING fts5(
  filename, tokenize='trigram'
);

-- Whether a mailbox has finished its first synchronisation. Without this, a restart in the
-- middle of a backfill would make the next pass look like a first one -- and the pass after
-- that would notify for the whole backfill at once.
CREATE TABLE IF NOT EXISTS mailbox_first_sync_done (
  mailbox     TEXT PRIMARY KEY,
  finished_at TEXT NOT NULL
);

-- Which messages have already been handed to the dispatcher. A restart mid-pass then
-- neither repeats a notification nor drops one: the row is written in the same transaction
-- as the message it refers to.
CREATE TABLE IF NOT EXISTS dispatched_message (
  message_id    INTEGER PRIMARY KEY,
  dispatched_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS search_semantic_index (
  id                     INTEGER PRIMARY KEY,
  document_kind          TEXT    NOT NULL,
  message_id             INTEGER,
  attachment_file_rowid  INTEGER,
  position_in_document   INTEGER NOT NULL,
  -- Kept, because a semantic hit's excerpt *is* its passage: no second lookup, and the
  -- excerpt bound follows from the passage bound.
  passage_text           TEXT    NOT NULL,
  passage_vector         BLOB    NOT NULL,
  CHECK ((message_id IS NULL) <> (attachment_file_rowid IS NULL))
);

-- NULL never equals NULL in a UNIQUE constraint, so a plain UNIQUE over these columns would
-- never fire: every row has a NULL in one of the two identity columns, and SQLite would treat
-- each as distinct. Folding the NULLs to -1 makes the constraint mean what it says.
CREATE UNIQUE INDEX IF NOT EXISTS search_semantic_index_identity ON search_semantic_index (
  document_kind, coalesce(message_id, -1), coalesce(attachment_file_rowid, -1),
  position_in_document
);

CREATE INDEX IF NOT EXISTS search_semantic_index_message
  ON search_semantic_index (message_id);
CREATE INDEX IF NOT EXISTS search_semantic_index_attachment
  ON search_semantic_index (attachment_file_rowid);

-- Stems that occur too frequently in the local index to distinguish documents.
CREATE TABLE IF NOT EXISTS search_excluded_word (
  word_stem      TEXT    PRIMARY KEY,
  document_count INTEGER NOT NULL
);

-- What produced each index. Compared at startup against what the running code would produce;
-- a mismatch rebuilds. Vectors from two models compare arithmetically but mean nothing
-- together, so this is the guard against a silent wrong answer.
CREATE TABLE IF NOT EXISTS search_index_identity (
  index_name  TEXT PRIMARY KEY,
  produced_by TEXT NOT NULL,
  built_time  TEXT NOT NULL
);

-- Two flags rather than one: the full-text index builds in seconds and the semantic index in
-- minutes, so an interrupted build must resume per index, not per store.
CREATE TABLE IF NOT EXISTS search_indexing_progress (
  document_kind          TEXT    NOT NULL,
  message_id             INTEGER,
  attachment_file_rowid  INTEGER,
  full_text_indexed      INTEGER NOT NULL DEFAULT 0,
  semantic_indexed       INTEGER NOT NULL DEFAULT 0,
  CHECK ((message_id IS NULL) <> (attachment_file_rowid IS NULL))
);

-- Same NULL problem as above. Without this, one document got two progress rows -- one saying
-- its words were indexed, another saying its meaning was -- and neither pass ever saw the
-- other's mark.
CREATE UNIQUE INDEX IF NOT EXISTS search_indexing_progress_identity ON search_indexing_progress (
  document_kind, coalesce(message_id, -1), coalesce(attachment_file_rowid, -1)
);
"""


def _register_unicode_lower(connection: sqlite3.Connection) -> None:
    """Provide Unicode case folding for lookups outside the ASCII range.

    Registered as `lower` rather than under a new name so the SQL reads as SQL, and so nobody
    writing a query later has to remember which spelling is the safe one.
    """
    connection.create_function("lower", 1, lambda text: text.lower() if text else text,
                               deterministic=True)


class MessageStore:
    """Everything the service persists, in one SQLite file in the working directory."""

    def __init__(self, database_path: Path | None = None):
        self.database_path = Path(DATABASE_FILENAME) if database_path is None else database_path
        self.connection = sqlite3.connect(self.database_path)
        #: (passage count, rows) — see `semantic_vectors`.
        self._semantic_cache: tuple | None = None
        # Not a tuning choice: without it a reader is refused outright — "database is
        # locked" — while a large write is in progress, so every agent request during a
        # collection cycle would fail. It is what allows collecting and serving in one
        # process (research D5).
        # Wait for a lock rather than failing on it. Without this, two connections opening
        # one *fresh* database at the same moment race on the WAL switch below — which
        # needs an exclusive lock briefly — and one of them raises "database is locked".
        # On a first run that is the collector thread, and the service then serves an empty
        # store while looking healthy.
        self.connection.execute(f"PRAGMA busy_timeout={LOCK_WAIT_MS}")
        self._enable_write_ahead_log()
        self._rename_thread_to_conversation()
        self._require_current_schema()
        self._add_missing_columns()
        self.connection.executescript(SCHEMA)
        self.connection.commit()

    def _enable_write_ahead_log(self) -> None:
        """Put the database in WAL mode, waiting out another connection doing the same.

        The mode is a property of the file, so this only has to succeed once. But switching
        it needs an exclusive lock that SQLite refuses immediately rather than waiting for —
        `busy_timeout` does not cover it — and two connections opening one *fresh* database
        at the same moment do collide. On a first run that is the collector and the server
        starting together, and the loser used to die with "database is locked" while the
        service went on serving an empty store.
        """
        deadline = time.monotonic() + LOCK_WAIT_MS / 1000
        while True:
            if self.connection.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal":
                return
            try:
                self.connection.execute("PRAGMA journal_mode=WAL")
                return
            except sqlite3.OperationalError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.02)

    def _require_current_schema(self) -> None:
        """Refuse a database from before messages were parsed, with a usable instruction.

        `CREATE TABLE IF NOT EXISTS` leaves an older table alone, so without this check the
        first insert would fail somewhere deep with "no such column" (research D7).
        """
        attachment_columns = {
            row[1]
            for row in self.connection.execute("PRAGMA table_info(attachment_file)").fetchall()
        }
        if attachment_columns and not MARKDOWN_STATE_COLUMNS <= attachment_columns:
            raise StaleDatabaseError(
                f"{self.database_path} predates attachment conversion and cannot be migrated. "
                f"Delete it and the attachment store, then collect again:\n"
                f"    rm -rf {self.database_path} {self.database_path.parent / ATTACHMENTS_DIRNAME}"
            )

        columns = {
            row[1] for row in self.connection.execute("PRAGMA table_info(message)").fetchall()
        }
        if columns and not PARSED_COLUMNS <= columns:
            raise StaleDatabaseError(
                f"{self.database_path} predates parsed messages and cannot be migrated. "
                f"Delete it and the attachment store, then collect again:\n"
                f"    rm -rf {self.database_path} {self.database_path.parent / ATTACHMENTS_DIRNAME}"
            )

        # Every write to Exchange acts on the item id, and a row without one could not be
        # flagged or answered. There is deliberately no migration: the mail is all still on
        # the server, and collecting it again is simpler than code carrying an older schema
        # forward (research D4, plan phase 6).
        if columns and "item_id" not in columns:
            raise StaleDatabaseError(
                f"{self.database_path} predates item ids and cannot be migrated. "
                f"Delete it and the attachment store, then collect again:\n"
                f"    rm -rf {self.database_path} {self.database_path.parent / ATTACHMENTS_DIRNAME}"
            )

    def _message_columns(self) -> set[str]:
        return {
            row[1] for row in self.connection.execute("PRAGMA table_info(message)").fetchall()
        }

    def _migrate(self, already_done, statements: tuple[str, ...]) -> None:
        """Apply a schema change that two connections may attempt at the same moment.

        The collector and the server open the store together at startup, so checking and then
        acting is a race: both see the work as pending, one wins, and the loser fails on a
        column that is no longer there. That is not hypothetical — it stopped the collector
        dead for four days while the server went on serving what it had.

        So the loser is allowed to lose: if the goal turns out to be reached, the failure was
        somebody else finishing first.
        """
        if already_done():
            return
        try:
            for statement in statements:
                self.connection.execute(statement)
            self.connection.commit()
        except sqlite3.OperationalError:
            self.connection.rollback()
            if not already_done():
                raise

    def _rename_thread_to_conversation(self) -> None:
        """`thread_id` became `conversation_id`, in the database as well as in the code.

        Renamed in place rather than by rebuilding: the column holds what it always held, and
        re-reading a fortnight of a corporate mailbox to change a name would be a poor trade.
        The old index goes with it — `message_conversation` is recreated by the schema below.
        """
        if "thread_id" not in self._message_columns():
            return
        self._migrate(
            lambda: "conversation_id" in self._message_columns(),
            (
                "DROP INDEX IF EXISTS message_thread",
                "ALTER TABLE message RENAME COLUMN thread_id TO conversation_id",
            ),
        )

    def _add_missing_columns(self) -> None:
        """Add columns that a database from an earlier version simply lacks.

        Different in kind from `_require_current_schema`, which refuses a database whose
        *contents* are missing — those rows cannot be repaired without collecting again.
        A column that arrives with an honest default can be added in place, and re-reading
        a corporate mailbox from scratch to gain one label would be a poor trade.
        """
        if not self._message_columns():
            return
        self._migrate(
            lambda: "content" in self._message_columns(),
            ("ALTER TABLE message ADD COLUMN content TEXT NOT NULL DEFAULT ''",),
        )
        # 'unknown' is the truth for rows written before this column: the raw message is not
        # kept, so what they were cannot be recovered without collecting them again.
        self._migrate(
            lambda: "item_kind" in self._message_columns(),
            ("ALTER TABLE message ADD COLUMN item_kind TEXT NOT NULL DEFAULT 'unknown'",),
        )
        # Empty is the truth for rows written before this: an invitation already answered is
        # gone from the mailbox, so there is nowhere to read it from a second time. New mail
        # carries it, and what is shown simply omits a line it does not have.
        self._migrate(
            lambda: "calendar_part" in self._message_columns(),
            ("ALTER TABLE message ADD COLUMN calendar_part TEXT NOT NULL DEFAULT ''",),
        )
        # Two columns that held what is now derived from the part above. They were added and
        # taken away the same day and were empty throughout, so there is nothing to migrate
        # across -- only the dead columns to remove.
        for gone in ("meeting_start", "meeting_end"):
            self._migrate(
                lambda column=gone: column not in self._message_columns(),
                (f"ALTER TABLE message DROP COLUMN {gone}",),
            )

    @property
    def attachments_root(self) -> Path:
        """Where attachments live: beside the database, because they are one store.

        The database allocates attachment paths, so the two must be created and deleted
        together. Deriving one from the other makes that impossible to get wrong.
        """
        return self.database_path.parent / ATTACHMENTS_DIRNAME

    def __enter__(self) -> "MessageStore":
        return self

    def __exit__(self, *_exception) -> None:
        self.close()

    def close(self) -> None:
        self.connection.commit()
        self.connection.close()

    def commit(self) -> None:
        """Make the messages written so far durable, before the cookie that covers them."""
        self.connection.commit()

    def add_message(
        self,
        mailbox_address: str,
        item_id: str,
        dedupe_key: str,
        folder_name: str,
        received_time: datetime,
        conversation_id: str,
        sender_address: str,
        sender_name: str,
        recipients: str,
        cc: str,
        subject: str,
        body_text: str,
        body_html: str,
        content: str = "",
        item_kind: str = "unknown",
        calendar_part: str = "",
    ) -> int | None:
        """Store one parsed message, or do nothing if this mailbox already has it.

        Returns the new row id, or None when the message was already held. Attachments are
        linked against that id, so a caller with None knows to link nothing. A replay after
        a crash lands here and writes nothing, which is the normal path rather than an
        error path.
        """
        cursor = self.connection.execute(
            "INSERT INTO message"
            " (mailbox, item_id, dedupe_key, folder_name, received_time, collected_time,"
            "  conversation_id, sender_address, sender_name, recipients, cc, subject,"
            "  body_text, body_html, content, item_kind, calendar_part)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
            " ON CONFLICT (mailbox, dedupe_key) DO NOTHING",
            (
                mailbox_address,
                item_id,
                dedupe_key,
                folder_name,
                as_utc_text(received_time),
                as_utc_text(datetime.now(timezone.utc)),
                conversation_id,
                sender_address,
                sender_name,
                recipients,
                cc,
                subject,
                body_text,
                body_html,
                content,
                item_kind,
                calendar_part,
            ),
        )
        return cursor.lastrowid if cursor.rowcount > 0 else None

    def find_attachment(self, content_hash: str) -> str | None:
        """The path this content already occupies, or None if it is new to the store."""
        row = self.connection.execute(
            "SELECT relative_path FROM attachment_file WHERE content_hash = ?", (content_hash,)
        ).fetchone()
        return row[0] if row else None

    def claim_attachment_path(
        self,
        content_hash: str,
        relative_path: str,
        byte_size: int,
        content_type: str,
        markdown_state: str = "",
        from_archive: str = "",
    ) -> bool:
        """Try to take this path for this content. False means the path is already someone else's.

        The UNIQUE on relative_path is what makes counter allocation atomic: the caller
        walks the numbers and the database decides which one is free (research D4).
        """
        try:
            self.connection.execute(
                "INSERT INTO attachment_file"
                " (content_hash, relative_path, byte_size, content_type, first_seen_time,"
                "  markdown_state, from_archive)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    content_hash,
                    relative_path,
                    byte_size,
                    content_type,
                    as_utc_text(datetime.now(timezone.utc)),
                    markdown_state,
                    from_archive,
                ),
            )
        except sqlite3.IntegrityError:
            return False
        return True

    def markdown_state_unset(self, content_hash: str) -> bool:
        """Whether this content has never been considered for conversion.

        An empty state is the record of "not yet decided", so this is what makes the
        decision happen exactly once: content already in the store keeps whatever was
        decided the first time, and a file first seen from an untrusted sender stays
        untrusted forever (FR-005, FR-011a).
        """
        row = self.connection.execute(
            "SELECT markdown_state FROM attachment_file WHERE content_hash = ?", (content_hash,)
        ).fetchone()
        return row is not None and row[0] == ""

    def set_markdown(
        self, content_hash: str, markdown: str, markdown_path: str, markdown_state: str
    ) -> None:
        """Record what conversion produced, or why it produced nothing."""
        self.connection.execute(
            "UPDATE attachment_file"
            " SET markdown = ?, markdown_path = ?, markdown_state = ?"
            " WHERE content_hash = ?",
            (markdown, markdown_path, markdown_state, content_hash),
        )

    def link_attachment(
        self, message_id: int, content_hash: str, filename: str, is_inline: bool
    ) -> None:
        """Record that this message carried this content, under the name it used."""
        self.connection.execute(
            "INSERT INTO message_attachment (message_id, content_hash, filename, is_inline)"
            " VALUES (?, ?, ?, ?)"
            " ON CONFLICT (message_id, content_hash) DO NOTHING",
            (message_id, content_hash, filename, int(is_inline)),
        )

    # --- Reading, for the MCP server. Nothing below writes ---------------------------

    @contextlib.contextmanager
    def reading(self):
        """A short-lived read-only connection, for one query from any thread.

        Three reasons it is per-call rather than the store's own connection:

        SQLite forbids using a connection from a thread other than the one that made it,
        and tool handlers run on worker threads. Sharing one connection would serialize
        every agent behind every other, where WAL lets readers run at once (FR-023). And
        `mode=ro` makes "the server never writes" a property of the database rather than a
        convention — an attempted write raises instead of succeeding (FR-020).

        Measured at 0.098 ms to open against 0.006 ms to reuse: too small to trade any of
        that for.
        """
        connection = sqlite3.connect(
            f"file:{self.database_path}?mode=ro", uri=True, check_same_thread=False
        )
        connection.execute(f"PRAGMA busy_timeout={LOCK_WAIT_MS}")
        connection.row_factory = sqlite3.Row
        _register_unicode_lower(connection)
        try:
            yield connection
        finally:
            connection.close()

    @contextlib.contextmanager
    def writing(self):
        """A short-lived writable connection, for one transaction from any thread.

        The pair to `reading()`, and per-call for the same reason: SQLite forbids using a
        connection across threads, and a reply can be claimed from the bot's thread or from
        an MCP worker. `reading()` stays read-only — this is the only way a caller outside
        collection writes, and it exists so that "the MCP server never writes mail" remains
        true while a claim, which is not mail, can still be recorded.
        """
        connection = sqlite3.connect(self.database_path, check_same_thread=False)
        connection.execute(f"PRAGMA busy_timeout={LOCK_WAIT_MS}")
        connection.row_factory = sqlite3.Row
        try:
            yield connection
        finally:
            connection.close()

    def claim_reply(
        self,
        interface: str,
        message_id: int,
        recipients: list[str],
        request_key: str | None,
        limit_per_day: int,
        now: datetime,
    ) -> int:
        """Take one of the day's sends, or raise `ReplyNotClaimed` saying why not.

        The count and the insert are one `BEGIN IMMEDIATE` transaction, which is what makes
        the cap hold when two interfaces ask at once: the second waits for the write lock and
        then counts a table that already holds the first (research D3).

        Counted are `pending`, `sent` and `unknown` — everything that may have reached
        Exchange. `failed` is not counted, because Exchange said it did not send. A `pending`
        row left by a process that died keeps counting forever, which is the safe direction.

        The row is written *before* the send. A reply that is never claimed is never sent.
        """
        claimed_at = as_utc_text(now)
        since = as_utc_text(now - timedelta(hours=24))
        with self.writing() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                used = connection.execute(
                    "SELECT COUNT(*) FROM message_replies"
                    " WHERE claimed_at > ? AND outcome IN ('pending', 'sent', 'unknown')",
                    (since,),
                ).fetchone()[0]
                if used >= limit_per_day:
                    raise ReplyNotClaimed(
                        f"Daily limit of {limit_per_day} replies reached"
                    )
                cursor = connection.execute(
                    "INSERT INTO message_replies"
                    " (claimed_at, interface, message_id, recipients, outcome, request_key)"
                    " VALUES (?, ?, ?, ?, 'pending', ?)",
                    (claimed_at, interface, message_id,
                     json.dumps(recipients, ensure_ascii=False), request_key),
                )
            except sqlite3.IntegrityError:
                # The unique request key: this exact Telegram update was already acted on.
                connection.rollback()
                raise ReplyNotClaimed("This reply has already been sent") from None
            except Exception:
                connection.rollback()
                raise
            connection.commit()
            return cursor.lastrowid

    def settle_reply(self, claim_id: int, outcome: str) -> None:
        """Record what became of a claimed send: `sent`, `failed` or `unknown`."""
        with self.writing() as connection:
            connection.execute(
                "UPDATE message_replies SET outcome = ? WHERE id = ?", (outcome, claim_id)
            )
            connection.commit()

    def list_message_summaries(
        self,
        after_message_id: int | None,
        received_after: str | None,
        received_before: str | None,
        limit: int,
    ) -> tuple[list[sqlite3.Row], bool]:
        """Messages after a given id, in the order this service recorded them.

        Paging is by `id`, never by time. Ids are unique, whole and strictly increasing, so
        `id > cursor` is a total order: no ties to break, no page boundary to special-case,
        and a caller resumes with one integer. Received times cannot do that. They have
        second resolution, and a message recovered from an older folder is recorded after
        messages that arrived later than it — a caller paging by time would step over it
        and never come back to it (FR-002a).

        This holds because a message becomes visible only when its own transaction commits,
        and there is a single writer committing one message at a time. Ids therefore appear
        in ascending order and the cursor can never skip a gap that fills in later.

        The time bounds stay as filters — where to start reading, or a period to confine the
        answer to — with `received_after` exclusive and `received_before` inclusive
        (FR-002, FR-003).

        One row is fetched beyond the limit to answer "is there more" without counting the
        whole range — the count would cost a second pass over the index for a single bit.
        """
        conditions = []
        parameters: list[object] = []
        if after_message_id is not None:
            conditions.append("id > ?")
            parameters.append(after_message_id)
        if received_after is not None:
            conditions.append("received_time > ?")
            parameters.append(received_after)
        if received_before is not None:
            conditions.append("received_time <= ?")
            parameters.append(received_before)
        where = f"WHERE {' AND '.join(conditions)}" if conditions else ""

        with self.reading() as connection:
            rows = connection.execute(
                f"SELECT id, mailbox, folder_name, received_time, conversation_id, sender_address,"
                f" sender_name, recipients, cc, subject, item_kind,"
                f" CASE WHEN item_kind LIKE 'meeting%' THEN calendar_part ELSE '' END"
                f"   AS calendar_part,"
                f" length(CAST(content AS BLOB)) AS content_bytes,"  # bytes, not characters
                f" (SELECT count(*) FROM message_attachment WHERE message_id = message.id)"
                f"   AS attachment_count"
                f" FROM message {where} ORDER BY id LIMIT ?",
                (*parameters, limit + 1),
            ).fetchall()
        return list(rows[:limit]), len(rows) > limit

    def collection_summary(self, one_hour_ago: str, one_day_ago: str) -> list[sqlite3.Row]:
        """Per mailbox: how much is held, when the newest arrived, and how much lately.

        One query for all of it, grouped by mailbox, because "is it still collecting?" is
        asked per mailbox — a service where one of three mailboxes stopped looks entirely
        healthy in a total.

        The two boundaries are passed in rather than taken from the clock here, so what the
        answer means does not depend on when this module happens to read the time.
        """
        with self.reading() as connection:
            return list(
                connection.execute(
                    "SELECT mailbox, count(*) AS total, max(received_time) AS newest,"
                    " sum(received_time > ?) AS last_hour,"
                    " sum(received_time > ?) AS last_day"
                    " FROM message GROUP BY mailbox ORDER BY mailbox",
                    (one_hour_ago, one_day_ago),
                ).fetchall()
            )

    def newest_messages(self, before: tuple[str, int] | None, limit: int) -> list[sqlite3.Row]:
        """A page of messages going backwards in time from `before`, newest first.

        Paged by a cursor rather than by an offset: this list grows at the end a reader is
        reading from, so an offset would push every row down whenever mail arrived and repeat
        one. A cursor names a place and cannot drift.

        A backfill can add older mail after newer messages. Match the sort order
        exactly, using the ID to break ties in the arrival timestamp.
        """
        with self.reading() as connection:
            return list(
                connection.execute(
                    "SELECT id, mailbox, received_time, conversation_id, sender_address,"
                    " sender_name, recipients, cc, subject, item_kind,"
                    " CASE WHEN item_kind LIKE 'meeting%' THEN calendar_part ELSE '' END"
                    "   AS calendar_part,"
                    " (SELECT count(*) FROM message_attachment WHERE message_id = message.id)"
                    "   AS attachment_count,"
                    " (SELECT count(*) FROM message_attachment"
                    "    WHERE message_id = message.id AND is_inline = 0)"
                    "   AS kept_file_count"
                    " FROM message"
                    " WHERE (?1 IS NULL OR (received_time, id) < (?1, ?2))"
                    " ORDER BY received_time DESC, id DESC LIMIT ?3",
                    (before[0] if before else None, before[1] if before else 0, limit),
                ).fetchall()
            )

    def recent_messages(self, received_after: str, limit: int) -> list[sqlite3.Row]:
        """The newest messages since a moment, newest first.

        Newest first, where `list_message_summaries` is oldest first, because these are two
        different questions. An agent walking the whole store wants a stable total order it
        can resume; a person asking "what came in today" wants the most recent thing at the
        top and rarely reaches the end.
        """
        with self.reading() as connection:
            return list(
                connection.execute(
                    "SELECT id, mailbox, received_time, conversation_id, sender_address,"
                    " sender_name, recipients, cc, subject, item_kind,"
                    " CASE WHEN item_kind LIKE 'meeting%' THEN calendar_part ELSE '' END"
                    "   AS calendar_part,"
                    " (SELECT count(*) FROM message_attachment WHERE message_id = message.id)"
                    "   AS attachment_count,"
                    # Do not count inline signature images as downloadable files.
                    " (SELECT count(*) FROM message_attachment"
                    "    WHERE message_id = message.id AND is_inline = 0)"
                    "   AS kept_file_count"
                    " FROM message WHERE received_time > ?"
                    " ORDER BY received_time DESC, id DESC LIMIT ?",
                    (received_after, limit),
                ).fetchall()
            )

    def messages_not_yet_dispatched(self, mailbox_address: str) -> list[int]:
        """This mailbox's messages that have not been through the dispatcher, oldest first.

        Oldest first so that a burst arrives in the order it was written, which is the order
        a conversation makes sense in.
        """
        with self.reading() as connection:
            return [
                row["id"]
                for row in connection.execute(
                    "SELECT m.id FROM message m"
                    " LEFT JOIN dispatched_message d ON d.message_id = m.id"
                    " WHERE m.mailbox = ? AND d.message_id IS NULL"
                    " ORDER BY m.id",
                    (mailbox_address,),
                ).fetchall()
            ]

    def first_sync_done(self, mailbox_address: str) -> bool:
        """Whether this mailbox has finished fetching what already existed.

        Read rather than inferred from the sync cookie: a cookie appears after the first
        folder, and a backfill of several folders would then look finished while most of it
        was still arriving (FR-078).
        """
        with self.reading() as connection:
            return (
                connection.execute(
                    "SELECT 1 FROM mailbox_first_sync_done WHERE mailbox = ?",
                    (mailbox_address,),
                ).fetchone()
                is not None
            )

    def mark_first_sync_done(self, mailbox_address: str) -> None:
        """Record that everything collected from here on is news rather than backfill."""
        self.connection.execute(
            "INSERT OR IGNORE INTO mailbox_first_sync_done (mailbox, finished_at)"
            " VALUES (?, ?)",
            (mailbox_address, as_utc_text(datetime.now(timezone.utc))),
        )

    def mark_dispatched(self, message_id: int) -> None:
        """Record that this message has been through the dispatcher.

        Written in the transaction that the message itself is committed in, so a crash
        between the two is impossible: either both are durable or neither is.
        """
        self.connection.execute(
            "INSERT OR IGNORE INTO dispatched_message (message_id, dispatched_at)"
            " VALUES (?, ?)",
            (message_id, as_utc_text(datetime.now(timezone.utc))),
        )

    def already_dispatched(self, message_id: int) -> bool:
        with self.reading() as connection:
            return (
                connection.execute(
                    "SELECT 1 FROM dispatched_message WHERE message_id = ?", (message_id,)
                ).fetchone()
                is not None
            )

    def sender_answered_by(self, message_id: int) -> str:
        """Who sent the message this one came after in its conversation, or an empty string.

        The handle a rule needs to say "somebody answered me". A conversation is threaded by
        `References`/`In-Reply-To` rather than by subject, so this is the real reply chain and
        not a guess from matching words — and `(conversation_id, received_time)` is indexed,
        so it costs one lookup.

        The message immediately before this one rather than the exact message replied to.
        Exchange does not keep `In-Reply-To` here, and in a conversation that runs in a line
        the two are the same thing. Where a conversation forks — two people answering the
        same message — the one before by arrival need not be the one answered, which is the
        known limit of this field (FR-069a).
        """
        with self.reading() as connection:
            row = connection.execute(
                "SELECT conversation_id, received_time FROM message WHERE id = ?", (message_id,)
            ).fetchone()
            if row is None:
                return ""
            before = connection.execute(
                "SELECT sender_address FROM message"
                " WHERE conversation_id = ? AND (received_time, id) < (?, ?)"
                " ORDER BY received_time DESC, id DESC LIMIT 1",
                (row["conversation_id"], row["received_time"], message_id),
            ).fetchone()
        return (before["sender_address"] or "") if before else ""

    def recipient_addresses(self, message_id: int) -> list[str]:
        """Everyone this message was addressed to, direct and copied together.

        One list rather than two, because a rule saying "only to me" means either kind: a
        message that names the owner alone in `To` but twenty others in `Cc` is not a
        message to the owner alone.
        """
        with self.reading() as connection:
            row = connection.execute(
                "SELECT recipients, cc FROM message WHERE id = ?", (message_id,)
            ).fetchone()
        if row is None:
            return []
        return [
            entry.get("address", "")
            for stored in (row["recipients"], row["cc"])
            for entry in json.loads(stored or "[]")
            if entry.get("address")
        ]

    def attachment_filenames(self, message_id: int) -> list[str]:
        """The names of files this message carried and the service kept.

        Inline images are left out: they are the decorative parts of the body, and a rule
        asking whether a message has attachments means documents, not a signature logo.
        """
        with self.reading() as connection:
            return [
                row["filename"]
                for row in connection.execute(
                    "SELECT filename FROM message_attachment"
                    " WHERE message_id = ? AND is_inline = 0 ORDER BY filename",
                    (message_id,),
                ).fetchall()
            ]

    def get_message(self, message_id: int) -> sqlite3.Row | None:
        """One message as it is served. Deliberately without `body_html` and `body_text`:
        those are the source `content` was derived from and nothing above this reads them."""
        with self.reading() as connection:
            return connection.execute(
                # item_id comes with it: a flag and a reply both act on the stored message
                # through it, and both start from this row (research D4).
                "SELECT id, mailbox, item_id, conversation_id, received_time, sender_address,"
                " sender_name, subject, content, item_kind, calendar_part, recipients, cc,"
                " length(CAST(content AS BLOB)) AS content_bytes"
                " FROM message WHERE id = ?",
                (message_id,),
            ).fetchone()

    def conversation_neighbours(self, message_id: int) -> tuple[list[int], list[int]]:
        """The messages before and after this one in its conversation.

        Answered by the `message_conversation` index rather than a stored position: measured at
        0.006 ms, where a stored position would have to be renumbered whenever a message lands
        mid-thread, which every backfill does (research D6).

        Ordered by arrival then identifier, so the same message always reports the same
        neighbours (FR-023).
        """
        with self.reading() as connection:
            here = connection.execute(
                "SELECT mailbox, conversation_id FROM message WHERE id = ?", (message_id,)
            ).fetchone()
            if here is None:
                return [], []
            rows = connection.execute(
                "SELECT id FROM message WHERE mailbox = ? AND conversation_id = ?"
                " ORDER BY received_time, id",
                (here["mailbox"], here["conversation_id"]),
            ).fetchall()

        identifiers = [row["id"] for row in rows]
        position = identifiers.index(message_id)
        return identifiers[:position], identifiers[position + 1 :]

    def get_message_attachments(self, message_id: int) -> list[sqlite3.Row]:
        """This message's attachments, by name. Two files may share one name, so the
        identifier breaks the tie and the order is the same on every call."""
        with self.reading() as connection:
            return list(
                connection.execute(
                "SELECT af.rowid AS attachment_id, ma.filename, af.content_type,"
                " af.byte_size, length(CAST(af.markdown AS BLOB)) AS markdown_bytes,"
                    " af.markdown_state,"
                " ma.is_inline, af.from_archive, af.relative_path"
                    " FROM message_attachment ma"
                    " JOIN attachment_file af ON af.content_hash = ma.content_hash"
                    " WHERE ma.message_id = ? ORDER BY ma.filename, attachment_id",
                    (message_id,),
                )
            )

    def get_attachment(self, attachment_id: int) -> sqlite3.Row | None:
        with self.reading() as connection:
            return connection.execute(
                "SELECT rowid AS attachment_id, relative_path, content_type, byte_size,"
                " markdown, markdown_state FROM attachment_file WHERE rowid = ?",
                (attachment_id,),
            ).fetchone()

    # --- Search -----------------------------------------------------------------------
    #
    # The store runs the queries and holds the rows. What counts as a match, and what is
    # worth indexing, is decided in search_mail.py (Constitution XIII).

    def excluded_words(self) -> set[str]:
        """The stems left out of the full-text index.

        Read through `reading()` rather than the writer connection: this is called both while
        building the index and while serving a search, and a search runs on a worker thread
        that may not touch the collector's connection.
        """
        with self.reading() as connection:
            return {row[0] for row in connection.execute("SELECT word_stem FROM search_excluded_word")}

    def store_excluded_words(self, word_counts: dict[str, int]) -> None:
        """Replace the excluded-word list wholesale.

        Wholesale because the list is derived from the whole corpus: adding to it piecemeal
        would leave stems excluded under a share that no longer holds.
        """
        with self.connection:
            self.connection.execute("DELETE FROM search_excluded_word")
            self.connection.executemany(
                "INSERT INTO search_excluded_word (word_stem, document_count) VALUES (?, ?)",
                sorted(word_counts.items()),
            )

    def index_identity(self, index_name: str) -> str | None:
        """What produced the current contents of this index, or None if it was never built."""
        row = self.connection.execute(
            "SELECT produced_by FROM search_index_identity WHERE index_name = ?", (index_name,)
        ).fetchone()
        return row[0] if row else None

    def set_index_identity(self, index_name: str, produced_by: str) -> None:
        built_time = as_utc_text(datetime.now(timezone.utc))
        with self.connection:
            self.connection.execute(
                "INSERT INTO search_index_identity (index_name, produced_by, built_time)"
                " VALUES (?, ?, ?)"
                " ON CONFLICT (index_name) DO UPDATE SET produced_by = ?, built_time = ?",
                (index_name, produced_by, built_time, produced_by, built_time),
            )

    def messages_needing_full_text(self) -> list[tuple[int, str, str]]:
        """Every message not yet in the full-text index, as (id, subject, content).

        Driven by search_indexing_progress rather than by comparing counts, which is what
        makes an interrupted build resume rather than restart (FR-021).
        """
        return self.connection.execute(
            "SELECT m.id, m.subject, m.content FROM message m"
            " LEFT JOIN search_indexing_progress p"
            "   ON p.document_kind = 'message' AND p.message_id = m.id"
            " WHERE coalesce(p.full_text_indexed, 0) = 0"
            " ORDER BY m.id"
        ).fetchall()

    def index_message_full_text(self, message_id: int, subject_stems: str, body_stems: str) -> None:
        """Put one message into the full-text index, and record that it is there.

        Both arguments are already stemmed and already stripped of excluded words: this
        method stores what it is given and decides nothing.
        """
        with self.connection:
            if self._is_indexed("message", message_id):
                # A contentless FTS5 table cannot overwrite a rowid: the old terms have to be
                # withdrawn explicitly, and doing that needs the values they were written with.
                self.connection.execute(
                    "INSERT INTO search_full_text_message"
                    " (search_full_text_message, rowid, subject, body) VALUES ('delete', ?, ?, ?)",
                    (message_id, subject_stems, body_stems),
                )
            self.connection.execute(
                "INSERT INTO search_full_text_message (rowid, subject, body) VALUES (?, ?, ?)",
                (message_id, subject_stems, body_stems),
            )
            self.connection.execute(
                "INSERT INTO search_indexing_progress (document_kind, message_id, full_text_indexed)"
                " VALUES ('message', ?, 1)"
                " ON CONFLICT (document_kind, coalesce(message_id, -1),"
                "               coalesce(attachment_file_rowid, -1))"
                " DO UPDATE SET full_text_indexed = 1",
                (message_id,),
            )

    def _is_indexed(self, document_kind: str, document_id: int) -> bool:
        column = "message_id" if document_kind == "message" else "attachment_file_rowid"
        row = self.connection.execute(
            f"SELECT full_text_indexed FROM search_indexing_progress"
            f" WHERE document_kind = ? AND {column} = ?",
            (document_kind, document_id),
        ).fetchone()
        return bool(row and row[0])

    def search_messages_full_text(self, match_expression: str, limit: int) -> list[tuple[int, float]]:
        """Message ids and their relevance, best first.

        `match_expression` is FTS5 syntax over stems, built by search_mail. bm25() returns
        smaller (more negative) for a better match, so ordering ascending puts the best first.
        """
        with self.reading() as connection:
            return connection.execute(
                "SELECT rowid, bm25(search_full_text_message) AS relevance"
                " FROM search_full_text_message WHERE search_full_text_message MATCH ?"
                " ORDER BY relevance LIMIT ?",
                (match_expression, limit),
            ).fetchall()

    def count_messages_full_text(self, match_expression: str) -> int:
        """How many messages match in total, which is not how many were returned (FR-054)."""
        with self.reading() as connection:
            return connection.execute(
                "SELECT count(*) FROM search_full_text_message"
                " WHERE search_full_text_message MATCH ?",
                (match_expression,),
            ).fetchone()[0]

    def message_summaries_by_id(self, message_ids: list[int]) -> dict[int, sqlite3.Row]:
        """The listing row for each of these messages, keyed by id.

        Search decides the order; this only fetches. Returned as a mapping rather than a list
        because the caller already holds the ranking and must not have it silently reordered
        by whatever order SQLite returns rows in.
        """
        if not message_ids:
            return {}
        placeholders = ",".join("?" * len(message_ids))
        with self.reading() as connection:
            # The same column list `list_message_summaries` builds, so one row shape reaches
            # `_summary_of` from both paths and a search result cannot drift from a listing
            # entry (FR-046).
            rows = connection.execute(
                f"SELECT id, mailbox, folder_name, received_time, conversation_id, sender_address,"
                f" sender_name, recipients, cc, subject, item_kind,"
                f" CASE WHEN item_kind LIKE 'meeting%' THEN calendar_part ELSE '' END"
                f"   AS calendar_part,"
                f" length(CAST(content AS BLOB)) AS content_bytes,"
                f" (SELECT count(*) FROM message_attachment WHERE message_id = message.id)"
                f"   AS attachment_count,"
                f" (SELECT count(*) FROM message_attachment"
                f"    WHERE message_id = message.id AND is_inline = 0)"
                f"   AS kept_file_count"
                f" FROM message WHERE id IN ({placeholders})",
                message_ids,
            ).fetchall()
        return {row["id"]: row for row in rows}

    # --- Lookups: containment on one field, no ranking, no model ------------------------

    def index_message_lookup(self, message_id: int, subject: str, sender: str) -> None:
        """Put one message into the lookup index, lowercased."""
        with self.connection:
            # FTS5 has no UPSERT; delete-then-insert is how a row is replaced.
            self.connection.execute("DELETE FROM search_lookup_message WHERE rowid = ?", (message_id,))
            self.connection.execute(
                "INSERT INTO search_lookup_message (rowid, subject, sender) VALUES (?, ?, ?)",
                (message_id, subject.lower(), sender.lower()),
            )

    def index_attachment_lookup(self, attachment_rowid: int, filename: str) -> None:
        with self.connection:
            self.connection.execute(
                "DELETE FROM search_lookup_attachment WHERE rowid = ?", (attachment_rowid,)
            )
            self.connection.execute(
                "INSERT INTO search_lookup_attachment (rowid, filename) VALUES (?, ?)",
                (attachment_rowid, filename.lower()),
            )

    def sender_of(self, message_id: int) -> str:
        """A message's sender as one string, for the lookup index to match against."""
        with self.reading() as connection:
            row = connection.execute(
                "SELECT sender_name || ' ' || sender_address AS sender FROM message WHERE id = ?",
                (message_id,),
            ).fetchone()
        return row["sender"] if row else ""

    def lookup_messages_by_sender(self, words: list[str], limit: int) -> list[int]:
        """Messages whose sender name or address contains every one of these words.

        Sender words may appear in any order. Matched
        against the sender field only — a surname that is also an ordinary word must not drag
        in every message containing it (FR-035).
        """
        if not words:
            return []
        clauses = " AND ".join("sender LIKE ?" for _ in words)
        parameters = [f"%{word.lower()}%" for word in words]
        with self.reading() as connection:
            return [
                row[0]
                for row in connection.execute(
                    f"SELECT l.rowid FROM search_lookup_message l"
                    f" JOIN message m ON m.id = l.rowid"
                    f" WHERE {clauses} ORDER BY m.received_time DESC LIMIT ?",
                    (*parameters, limit),
                )
            ]

    def lookup_messages_by_subject(self, text: str, limit: int) -> list[int]:
        """Messages whose subject contains this text anywhere.

        Substring matching also finds parts of words and file extensions.
        """
        with self.reading() as connection:
            return [
                row[0]
                for row in connection.execute(
                    "SELECT l.rowid FROM search_lookup_message l"
                    " JOIN message m ON m.id = l.rowid"
                    " WHERE l.subject LIKE ? ORDER BY m.received_time DESC LIMIT ?",
                    (f"%{text.lower()}%", limit),
                )
            ]

    def lookup_attachments_by_filename(self, text: str, limit: int) -> list[int]:
        """Files whose name contains this text, one row per file however many carried it."""
        with self.reading() as connection:
            return [
                row[0]
                for row in connection.execute(
                    "SELECT rowid FROM search_lookup_attachment WHERE filename LIKE ? LIMIT ?",
                    (f"%{text.lower()}%", limit),
                )
            ]

    def count_messages_by_sender(self, words: list[str]) -> int:
        if not words:
            return 0
        clauses = " AND ".join("sender LIKE ?" for _ in words)
        parameters = [f"%{word.lower()}%" for word in words]
        with self.reading() as connection:
            return connection.execute(
                f"SELECT count(*) FROM search_lookup_message WHERE {clauses}", parameters
            ).fetchone()[0]

    def count_messages_by_subject(self, text: str) -> int:
        with self.reading() as connection:
            return connection.execute(
                "SELECT count(*) FROM search_lookup_message WHERE subject LIKE ?",
                (f"%{text.lower()}%",),
            ).fetchone()[0]

    def count_attachments_by_filename(self, text: str) -> int:
        with self.reading() as connection:
            return connection.execute(
                "SELECT count(*) FROM search_lookup_attachment WHERE filename LIKE ?",
                (f"%{text.lower()}%",),
            ).fetchone()[0]

    def message_ids_in_period(self, received_after: str, received_before: str) -> list[int]:
        """Messages that arrived in a period. `received_after` is exclusive, as in the listing."""
        clauses, parameters = [], []
        if received_after:
            clauses.append("received_time > ?")
            parameters.append(received_after)
        if received_before:
            clauses.append("received_time <= ?")
            parameters.append(received_before)
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        with self.reading() as connection:
            return [row[0] for row in connection.execute(f"SELECT id FROM message{where}", parameters)]

    # --- The attachment side of the full-text index --------------------------------------

    def attachments_needing_full_text(self) -> list[tuple[int, str, str, str]]:
        """Files not yet indexed, as (rowid, filename, markdown, markdown_state).

        The filename comes from `message_attachment`, where it is per-message: the same bytes
        can arrive under different names. The first is taken, which is the name the file is
        stored under.
        """
        with self.reading() as connection:
            return connection.execute(
                "SELECT af.rowid, coalesce(("
                "   SELECT ma.filename FROM message_attachment ma"
                "   WHERE ma.content_hash = af.content_hash LIMIT 1), ''),"
                " af.markdown, af.markdown_state"
                " FROM attachment_file af"
                " LEFT JOIN search_indexing_progress p"
                "   ON p.document_kind = 'attachment' AND p.attachment_file_rowid = af.rowid"
                " WHERE coalesce(p.full_text_indexed, 0) = 0"
                " ORDER BY af.rowid"
            ).fetchall()

    def index_attachment_full_text(
        self, attachment_rowid: int, filename_stems: str, text_stems: str
    ) -> None:
        """Put one file into the full-text index. Both arguments are already prepared."""
        with self.connection:
            if self._is_indexed("attachment", attachment_rowid):
                self.connection.execute(
                    "INSERT INTO search_full_text_attachment"
                    " (search_full_text_attachment, rowid, filename, extracted_text)"
                    " VALUES ('delete', ?, ?, ?)",
                    (attachment_rowid, filename_stems, text_stems),
                )
            self.connection.execute(
                "INSERT INTO search_full_text_attachment (rowid, filename, extracted_text)"
                " VALUES (?, ?, ?)",
                (attachment_rowid, filename_stems, text_stems),
            )
            self.connection.execute(
                "INSERT INTO search_indexing_progress"
                " (document_kind, attachment_file_rowid, full_text_indexed)"
                " VALUES ('attachment', ?, 1)"
                " ON CONFLICT (document_kind, coalesce(message_id, -1),"
                "               coalesce(attachment_file_rowid, -1))"
                " DO UPDATE SET full_text_indexed = 1",
                (attachment_rowid,),
            )

    def search_attachments_full_text(
        self, match_expression: str, limit: int
    ) -> list[tuple[int, float]]:
        """File rowids and their relevance, best first."""
        with self.reading() as connection:
            return connection.execute(
                "SELECT rowid, bm25(search_full_text_attachment) AS relevance"
                " FROM search_full_text_attachment"
                " WHERE search_full_text_attachment MATCH ?"
                " ORDER BY relevance LIMIT ?",
                (match_expression, limit),
            ).fetchall()

    def count_attachments_full_text(self, match_expression: str) -> int:
        with self.reading() as connection:
            return connection.execute(
                "SELECT count(*) FROM search_full_text_attachment"
                " WHERE search_full_text_attachment MATCH ?",
                (match_expression,),
            ).fetchone()[0]

    def attachment_markdown(self, attachment_rowid: int) -> str:
        """A file's extracted text, for drawing an excerpt from."""
        with self.reading() as connection:
            row = connection.execute(
                "SELECT markdown FROM attachment_file WHERE rowid = ?", (attachment_rowid,)
            ).fetchone()
        return row["markdown"] if row else ""

    def count_messages_matching(self, match_expression: str) -> int:
        """How many messages match, counting body and attachment hits as one set.

        A message can match in its own text and in a file it carries; a file can be carried by
        many messages. Adding two counts would double some and miss the overlap, so the union
        is taken in SQL and counted once (FR-054).
        """
        with self.reading() as connection:
            return connection.execute(
                "SELECT count(*) FROM ("
                "  SELECT rowid AS message_id FROM search_full_text_message"
                "   WHERE search_full_text_message MATCH ?"
                "  UNION"
                "  SELECT ma.message_id FROM search_full_text_attachment fa"
                "   JOIN attachment_file af ON af.rowid = fa.rowid"
                "   JOIN message_attachment ma ON ma.content_hash = af.content_hash"
                "   WHERE search_full_text_attachment MATCH ?"
                ")",
                (match_expression, match_expression),
            ).fetchone()[0]

    def messages_carrying(self, attachment_rowids: list[int]) -> dict[int, list[int]]:
        """Which messages carried each of these files, oldest first.

        One file belongs to many messages — 31 for one file here — which is why an attachment
        hit resolves to a set of messages rather than to one (FR-048).
        """
        if not attachment_rowids:
            return {}
        placeholders = ",".join("?" * len(attachment_rowids))
        carriers: dict[int, list[int]] = {}
        with self.reading() as connection:
            for attachment_rowid, message_id in connection.execute(
                f"SELECT af.rowid, ma.message_id FROM attachment_file af"
                f" JOIN message_attachment ma ON ma.content_hash = af.content_hash"
                f" JOIN message m ON m.id = ma.message_id"
                f" WHERE af.rowid IN ({placeholders})"
                f" ORDER BY m.received_time",
                attachment_rowids,
            ):
                carriers.setdefault(attachment_rowid, []).append(message_id)
        return carriers

    def attachment_details(self, attachment_rowids: list[int]) -> dict[int, sqlite3.Row]:
        """What an attachment result carries, keyed by rowid."""
        if not attachment_rowids:
            return {}
        placeholders = ",".join("?" * len(attachment_rowids))
        with self.reading() as connection:
            rows = connection.execute(
                f"SELECT af.rowid AS attachment_rowid, af.content_hash, af.byte_size,"
                f" af.content_type, af.markdown_state, af.from_archive,"
                f" length(CAST(af.markdown AS BLOB)) AS markdown_bytes,"
                f" coalesce(("
                f"   SELECT ma.filename FROM message_attachment ma"
                f"   WHERE ma.content_hash = af.content_hash LIMIT 1), '') AS filename,"
                f" coalesce(("
                f"   SELECT ma.is_inline FROM message_attachment ma"
                f"   WHERE ma.content_hash = af.content_hash LIMIT 1), 0) AS is_inline"
                f" FROM attachment_file af WHERE af.rowid IN ({placeholders})",
                attachment_rowids,
            ).fetchall()
        return {row["attachment_rowid"]: row for row in rows}

    def attachment_rowids_for_messages(self, message_ids: list[int]) -> dict[int, list[int]]:
        """Which files each message carries — the reverse of `messages_carrying`."""
        if not message_ids:
            return {}
        placeholders = ",".join("?" * len(message_ids))
        carried: dict[int, list[int]] = {}
        with self.reading() as connection:
            for message_id, attachment_rowid in connection.execute(
                f"SELECT ma.message_id, af.rowid FROM message_attachment ma"
                f" JOIN attachment_file af ON af.content_hash = ma.content_hash"
                f" WHERE ma.message_id IN ({placeholders})",
                message_ids,
            ):
                carried.setdefault(message_id, []).append(attachment_rowid)
        return carried

    # --- The semantic index ----------------------------------------------------------

    def index_semantic(self, document_kind, document_id, passages, vectors) -> None:
        """Replace this document's passages with these. Replace, so re-indexing cannot
        duplicate and an interrupted build can simply run again (FR-021)."""
        column = "message_id" if document_kind == "message" else "attachment_file_rowid"
        with self.connection:
            self.connection.execute(
                f"DELETE FROM search_semantic_index"
                f" WHERE document_kind = ? AND {column} = ?",
                (document_kind, document_id),
            )
            self.connection.executemany(
                f"INSERT INTO search_semantic_index"
                f" (document_kind, {column}, position_in_document, passage_text, passage_vector)"
                f" VALUES (?, ?, ?, ?, ?)",
                [
                    (document_kind, document_id, position, passage, vector.tobytes())
                    for position, (passage, vector) in enumerate(zip(passages, vectors))
                ],
            )
            self._semantic_cache = None
            self.connection.execute(
                f"INSERT INTO search_indexing_progress"
                f" (document_kind, {column}, semantic_indexed) VALUES (?, ?, 1)"
                f" ON CONFLICT (document_kind, coalesce(message_id, -1),"
                f"               coalesce(attachment_file_rowid, -1))"
                f" DO UPDATE SET semantic_indexed = 1",
                (document_kind, document_id),
            )

    def documents_needing_semantic(self) -> list[tuple[str, int]]:
        """Everything not yet embedded, as (kind, id)."""
        with self.reading() as connection:
            messages = connection.execute(
                "SELECT 'message', m.id FROM message m"
                " LEFT JOIN search_indexing_progress p"
                "   ON p.document_kind = 'message' AND p.message_id = m.id"
                " WHERE coalesce(p.semantic_indexed, 0) = 0 ORDER BY m.id"
            ).fetchall()
            attachments = connection.execute(
                "SELECT 'attachment', af.rowid FROM attachment_file af"
                " LEFT JOIN search_indexing_progress p"
                "   ON p.document_kind = 'attachment' AND p.attachment_file_rowid = af.rowid"
                " WHERE coalesce(p.semantic_indexed, 0) = 0 ORDER BY af.rowid"
            ).fetchall()
        return [(row[0], row[1]) for row in messages + attachments]

    def semantic_vectors(self):
        """Every passage's vector and what it belongs to, as one block.

        Cache vectors between searches for exact scoring with a matrix product.
        The collector only appends passages, so a change in count invalidates the cache.
        """
        passage_count = self.semantic_passage_count()
        if self._semantic_cache is not None and self._semantic_cache[0] == passage_count:
            return self._semantic_cache[1]
        rows = self._read_semantic_vectors()
        self._semantic_cache = (passage_count, rows)
        return rows

    def _read_semantic_vectors(self):
        with self.reading() as connection:
            return connection.execute(
                "SELECT id, document_kind, message_id, attachment_file_rowid,"
                " position_in_document, passage_text, passage_vector"
                " FROM search_semantic_index ORDER BY id"
            ).fetchall()

    def all_message_ids(self) -> list[int]:
        """Every message id, for narrowings to whittle down before a scan."""
        with self.reading() as connection:
            return [row[0] for row in connection.execute("SELECT id FROM message")]

    def attachments_carried_by(self, message_ids: list[int]) -> set[int]:
        """Which files these messages carry, as a set of attachment rowids."""
        if not message_ids:
            return set()
        placeholders = ",".join("?" * len(message_ids))
        with self.reading() as connection:
            return {
                row[0]
                for row in connection.execute(
                    f"SELECT DISTINCT af.rowid FROM attachment_file af"
                    f" JOIN message_attachment ma ON ma.content_hash = af.content_hash"
                    f" WHERE ma.message_id IN ({placeholders})",
                    message_ids,
                )
            }

    def semantic_passage_count(self) -> int:
        with self.reading() as connection:
            return connection.execute("SELECT count(*) FROM search_semantic_index").fetchone()[0]

    def clear_full_text_index(self) -> None:
        """Drop every indexed term and every mark saying a document's words were indexed."""
        with self.connection:
            # A contentless FTS5 table refuses DELETE: it holds no values to match rows by.
            # 'delete-all' is the command it offers instead.
            for table in ("search_full_text_message", "search_full_text_attachment"):
                self.connection.execute(f"INSERT INTO {table}({table}) VALUES ('delete-all')")
            # The lookup tables store their text, so they delete normally.
            for table in ("search_lookup_message", "search_lookup_attachment"):
                self.connection.execute(f"DELETE FROM {table}")
            self.connection.execute("DELETE FROM search_excluded_word")
            self.connection.execute("UPDATE search_indexing_progress SET full_text_indexed = 0")
            self.connection.execute(
                "DELETE FROM search_index_identity WHERE index_name = 'full_text'"
            )

    def clear_semantic_index(self) -> None:
        """Drop every vector, and every mark saying a document was embedded."""
        self._semantic_cache = None
        with self.connection:
            self.connection.execute("DELETE FROM search_semantic_index")
            self.connection.execute("UPDATE search_indexing_progress SET semantic_indexed = 0")
            self.connection.execute(
                "DELETE FROM search_index_identity WHERE index_name = 'semantic'"
            )

    def attachment_download_secret(self) -> str:
        """The secret that must appear in an attachment URL, generated once.

        Kept beside the database it protects rather than in the configuration, so there is
        nothing for an operator to choose, copy or accidentally commit (research D4).
        """
        secret_path = self.database_path.parent / SECRET_FILENAME
        if secret_path.exists():
            return secret_path.read_text().strip()

        secret = secrets.token_urlsafe(SECRET_BYTES)
        secret_path.write_text(secret)
        secret_path.chmod(0o600)
        return secret

    def rollback(self) -> None:
        """Discard uncommitted work — used when an attachment cannot be written."""
        self.connection.rollback()

    def known_keys(self, mailbox_address: str, dedupe_keys: list[str]) -> set[str]:
        """Which of these this mailbox already holds.

        Asked before any message body is fetched, so that mail already collected costs
        nothing on the wire (FR-015, SC-002).
        """
        known = set()
        for batch_start in range(0, len(dedupe_keys), KEY_LOOKUP_BATCH):
            batch = dedupe_keys[batch_start : batch_start + KEY_LOOKUP_BATCH]
            placeholders = ",".join("?" * len(batch))
            rows = self.connection.execute(
                f"SELECT dedupe_key FROM message WHERE mailbox = ? AND dedupe_key IN ({placeholders})",
                (mailbox_address, *batch),
            )
            known.update(row[0] for row in rows)
        return known

    def has_sync_state(self, mailbox_address: str) -> bool:
        """Whether this mailbox has ever been synced, in any folder.

        False means the next cycle is the backfill one, which is worth a log line because
        it can run far longer than the poll interval.
        """
        row = self.connection.execute(
            "SELECT 1 FROM sync_state WHERE mailbox = ? LIMIT 1", (mailbox_address,)
        ).fetchone()
        return row is not None

    def get_sync_cookie(self, mailbox_address: str, folder_id: str) -> str | None:
        """The folder's sync state, or None if it has never been synced.

        None is what makes a folder's first cycle apply the backfill window; once a cookie
        exists, the configured depth is never consulted for that folder again (FR-012).
        """
        row = self.connection.execute(
            "SELECT sync_cookie FROM sync_state WHERE mailbox = ? AND folder_id = ?",
            (mailbox_address, folder_id),
        ).fetchone()
        return row[0] if row else None

    def set_sync_cookie(self, mailbox_address: str, folder_id: str, sync_cookie: str) -> None:
        """Record how far this folder is synced. Call only after its messages are committed."""
        self.connection.execute(
            "INSERT INTO sync_state (mailbox, folder_id, sync_cookie, updated_time)"
            " VALUES (?, ?, ?, ?)"
            " ON CONFLICT (mailbox, folder_id) DO UPDATE SET"
            " sync_cookie = excluded.sync_cookie, updated_time = excluded.updated_time",
            (mailbox_address, folder_id, sync_cookie, as_utc_text(datetime.now(timezone.utc))),
        )
        self.connection.commit()

    def clear_sync_cookie(self, mailbox_address: str, folder_id: str) -> None:
        """Forget a cookie the server rejected, so the folder syncs afresh next time."""
        self.connection.execute(
            "DELETE FROM sync_state WHERE mailbox = ? AND folder_id = ?",
            (mailbox_address, folder_id),
        )
        self.connection.commit()


def as_utc_text(moment: datetime) -> str:
    """A moment as this store writes and compares times: ISO 8601, always in UTC.

    Public because anyone building a bound for `received_after` or `received_before` has to
    produce exactly this. SQLite compares the column as text, so an equivalent moment written
    with a different offset compares wrongly rather than loosely: `2026-10-24T22:43+00:00` is
    an hour and a quarter *after* `2026-10-24T23:59+03:00`, and sorts before it. One function
    is the only way the two sides of a comparison can be relied on to agree.
    """
    return moment.astimezone(timezone.utc).isoformat()
