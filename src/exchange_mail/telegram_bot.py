"""What the owner sees, and what is worth telling them.

One bot serves each configured Telegram action.

How any of it reaches Telegram is in `telegram_api`: splitting, escaping, polling, refusing
strangers, holding a rate. Nothing about that appears here, and nothing about mail appears
there.
"""

import json
import logging
import queue
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone

from . import (
    calendar_schedule,
    flag_mail,
    reply_mail,
    parse_mail,
    query_period,
    search_mail,
    store,
    strip_message_quotation,
)
from .telegram_api import (
    CALLBACK_DATA_LIMIT,
    PhotoAlbum,
    RICH_CHARACTER_LIMIT,
    DOCUMENT_BYTE_LIMIT,
    buttons_html,
    RateLimit,
    TelegramClient,
    escape_html,
    markdown_to_telegram_html,
    shorten,
)

log = logging.getLogger("exchange_mail")

# --- What the owner can ask for -------------------------------------------------------------

#: The menu under the input field. Two rows of two, which is what a thumb reaches.
MENU_KEYBOARD = {
    "keyboard": [
        [{"text": "🔍 Search"}, {"text": "📅 Schedule"}],
        [{"text": "📬 Mail"}, {"text": "⚙️ Status"}],
    ],
    "resize_keyboard": True,
    "is_persistent": True,
}

#: The menu is a reply keyboard, so tapping an entry sends its text. Each maps to the command
#: it stands for, so a tap and the typed command reach one place rather than two.
MENU_COMMANDS = {
    "🔍": "search",
    "📅": "schedule",
    "📬": "mail",
    "⚙️": "status",
}

#: What Telegram offers when the owner types "/". Everything reachable by tapping is here
#: too, so neither way of working reaches less than the other (FR-030).
COMMAND_LIST = [
    {"command": "help", "description": "Show available commands"},
    {"command": "search", "description": "Search mail"},
    {"command": "mail", "description": "Browse mail, newest first"},
    {"command": "schedule", "description": "View schedule"},
    {"command": "status", "description": "Check service status"},
    {"command": "pause", "description": "Pause notifications"},
    {"command": "resume", "description": "Resume notifications"},
]

#: Telegram allows 64 bytes on a button, so what one carries has to be short. Everything
#: here is enough to rebuild the answer from nothing, which is why no page, result set or
#: query is held in memory and why a button still works after a restart.
OPEN_MESSAGE = "o"
MAIL_PAGE = "m"
SCHEDULE_DAY = "d"
SEARCH_PAGE = "s"
OPEN_EVENT = "e"
GO_BACK = "b"
IMPORTANT_MEETINGS = "im"
AS_MARKDOWN = "md"
FLAG_MESSAGE = "fl"

#: Put where the sender's name goes, on a message the owner sent rather than received. The
#: store holds both sides of a conversation between the owner's own mailboxes, and a listing
#: of them otherwise reads as though everything arrived.
OUTGOING_MARK = "↗️"
#: The same place, on a message that arrived.
INCOMING_MARK = "👤"

#: Reserve room for inline buttons in the message size limit.
ROOM_FOR_BUTTONS = 600
#: How many invited people an opened meeting names before it starts counting instead.
ATTENDEES_SHOWN = 12

#: A meeting notice, shown as what happened rather than as prose to be read for it.
#: `item_kind` has already classified this on collection (FR-033).
MEETING_FORMS = {
    "meeting_request": "📅 <b>New meeting</b>",
    "meeting_cancellation": "❌ <b>Meeting canceled</b>",
    "meeting_reply": "↩️ <b>Meeting response</b>",
}

SCHEDULE_PROMPT = "📅 <b>Schedule</b> — Choose a day"

#: What an unreachable server looks like in the text exchangelib produces. Matched by
#: string, not by class: what arrives is `ErrorTimeoutExpired: Reraised from
#: ConnectTimeout(HTTPSConnectionPool(...))` — an EWS error wrapping a requests error
#: wrapping a urllib3 one, and not one of them is a Python `TimeoutError`.
SERVER_UNREACHABLE = re.compile(r"timed out|timeout|connection (aborted|refused|reset)",
                                re.IGNORECASE)

SEARCH_PROMPT = """🔍 <b>Search</b>

Enter keywords and optionally a date range.
<code>invoices last week</code>
<code>contracts in August</code>
<code>updates over the last three days</code>"""

HELP_TEXT = """<b>Exchange Mail</b>

🔍 /search invoices last week
Search messages and indexed attachments. Plain text works too.

📬 /mail
Browse recent messages, newest first.

📅 /schedule tomorrow
Choose a day or type a date such as <code>12 September</code>.

⚙️ /status
Check collection activity and mailbox health.

Use /pause and /resume to control notifications."""


@dataclass
class Page:
    """One answer, described rather than sent.

    A `page_` method builds one of these and returns it; `_send` puts it on the screen. The
    split is what makes a handler readable — it says what the reader gets, in one expression,
    with no interleaved sending — and what makes it testable without a Telegram at all.

    Most answers use `text` and at most two of the rest. The fields that look exotic are the
    ways this bot genuinely answers and could not be reduced to a message: a notice over the
    chat for a tap, and a reaction on the reader's own message for a reply.
    """

    #: The message itself, as rich HTML. Empty means there is nothing to send.
    #:
    #: A callable rather than a string is an answer that is slow to work out — anything
    #: that reaches Exchange. `_send` calls it only once the `thinking` draft is on the
    #: screen, which is the whole point of `thinking`: a string is built while the Page is
    #: being constructed, so by the time the draft appeared the waiting would be over and
    #: the reader would have watched nothing happen for as long as it took.
    text: str | Callable[[], str] = ""
    #: Buttons written into the text, following what they act on.
    buttons: list | None = None
    #: A keyboard attached beneath the message — the way back, the day picker.
    attached: list | None = None
    #: Pictures travelling inside the message, each where the sender put it.
    photos: list | None = None
    #: `(filename, whole text)` for an answer too long to be a message.
    long_form: tuple | None = None
    #: What to say while the answer is being worked out. Turns the send into a draft.
    thinking: str = ""
    #: Shown over the chat instead of in it — a tap's outcome. `""` is a valid notice.
    notice: str | None = None
    #: How to show that notice. Supplied by the dispatcher that has the tap in hand.
    notice_shown: Callable[[str], None] = lambda text: None
    #: An emoji put on the reader's own message.
    reaction: str = ""
    #: The message this one answers, for a reaction or a reply.
    reply_to: int | None = None

    def written(self) -> str:
        """The text, worked out.

        The one place a slow `text` is called, so that everything before this line — the
        draft that says what is being waited for — is already on the screen when the waiting
        starts.
        """
        return self.text() if callable(self.text) else self.text


class TelegramBot:
    """One bot: answers the owner, and delivers what the rules select.

    Holds no mail of its own and writes nothing. Its store handle is its own, because SQLite
    forbids sharing a connection across threads.
    """

    #: Why notifications are stopped. Two kinds, because resuming clears either and what the
    #: owner reads should say which happened (FR-098).
    PAUSED_BY_HAND = "by_hand"
    PAUSED_BY_RATE = "by_rate"

    def __init__(
        self,
        action,
        settings,
        message_store,
        mailbox_states=None,
        schedule_reader=None,
        client=None,
        mailbox_accounts=None,
    ):
        self.action = action
        self.settings = settings
        self.store = message_store
        #: The thread running `run`, kept so a new configuration can wait for it to end.
        self.thread = None
        # The collector's view of each mailbox, so `/status` can say which one is failing.
        # Read, never written: this thread only reports what the collector decided.
        self.mailbox_states = mailbox_states or {}
        # The same reader the MCP server and the collector share, so a day already read for
        # an agent is not read again for the phone.
        self.schedule_reader = schedule_reader
        #: The accounts every write to a mailbox goes through. Shared with the MCP server and
        #: built in `__main__`; None in tests that never write.
        self.mailbox_accounts = mailbox_accounts
        self.telegram = client or TelegramClient(
            action.token, allowed_accounts=action.allowed_accounts, name=action.name
        )
        # The dispatcher hands a notification over and returns. Whether Telegram is
        # reachable is this thread's problem, which is what keeps a failing action from
        # costing collection (FR-109).
        self.outgoing: queue.Queue = queue.Queue()
        #: Sentences about the service itself, queued by the collector on its own thread and
        #: sent on this one. A queue of their own rather than a second kind of thing on
        #: `outgoing`: they are delivered under different rules, and one queue holding two
        #: kinds would have to ask which it was holding on every item.
        self.about_the_service: queue.Queue = queue.Queue()
        self.paused: str | None = None
        self.rate = RateLimit(action.rate_per_minute)
        #: Who notifications go to. The first allowed account: a notification is for the
        #: owner, where an allow-list with two entries is two people who may *ask*.
        self.notify_account = action.allowed_accounts[0] if action.allowed_accounts else None

    def run(self, stop_requested) -> None:
        """Answer until asked to stop, delivering notifications between polls."""
        self.telegram.poll(
            stop_requested,
            on_text=self.asked,
            on_button=self.tapped,
            commands=COMMAND_LIST,
            between_polls=self.deliver_pending,
        )

    # --- Answering ---------------------------------------------------------------------

    def asked(self, chat_id: int, text: str, message_id: int | None = None,
              replied_to: list[str] | None = None) -> None:
        """Route one typed line to the thing it asks for.

        Menu taps arrive as ordinary text — that is what a reply keyboard sends — so an
        entry and its command reach the same code rather than through two paths.

        A Telegram reply to one of this bot's own cards is a different thing entirely: it is
        an answer to that mail. What decides is the buttons on the message replied to, never
        who wrote it — so a reply to the owner's own message, or to the help screen, is still
        a search (research D7).

        Anything that is not a command is taken as a search. The owner should not have to
        remember a keyword to put in front of what they are looking for (FR-025), and there
        is nothing else plain text could sensibly mean.
        """
        if replied_to:
            self._send(chat_id, self.page_reply(chat_id, text, message_id, replied_to))
            return

        command, _, argument = text.partition(" ")
        command = command.lstrip("/").lower() if text.startswith("/") else ""
        argument = argument.strip()

        if command:
            self._send(chat_id, self._answer_to_command(command, argument))
            return
        # The menu is a reply keyboard, so its entries arrive as ordinary text. Each is the
        # command it stands for, routed through the same table rather than a second time.
        for prefix, named in MENU_COMMANDS.items():
            if text.startswith(prefix):
                self._send(chat_id, self._answer_to_command(named, ""))
                return
        self._send(chat_id, self.page_search(text, 0))

    def _answer_to_command(self, command: str, argument: str) -> "Page":
        """One command, answered. The table is the routing: every entry is a `page_` method.

        An unknown command is a typo or a half-remembered name, and the answer to both is what
        the bot can actually do — never a bare error (FR-031).
        """
        answering = {
            "start": lambda: Page(text=HELP_TEXT, attached=MENU_KEYBOARD),
            "help": lambda: Page(text=HELP_TEXT, attached=MENU_KEYBOARD),
            "status": lambda: self.page_status(),
            "mail": lambda: self.page_mail(),
            "schedule": lambda: self.page_schedule(argument),
            # `/search` with nothing after it: say what to type rather than search for nothing.
            "search": lambda: self.page_search(argument, 0) if argument else Page(text=SEARCH_PROMPT),
            "pause": lambda: self.page_pause(),
            "resume": lambda: self.page_resume(),
        }.get(command)
        if answering is None:
            return Page(text=f"<p>Unknown command /{escape_html(command)}.</p>" + HELP_TEXT,
                        attached=MENU_KEYBOARD)
        return answering()

    def tapped(self, chat_id: int, data: str, answer=None) -> None:
        """A tapped button. Every one carries enough to rebuild its answer from nothing.

        `answer` stops Telegram's spinner, and every kind but one calls it immediately: the
        reader is about to get a message, and the spinner has nothing to say. Flagging calls
        it last, with the outcome, because the tap is a write to Exchange and whether it
        worked is the only thing the reader wants to know (research D9).
        """
        answer = answer or (lambda text=None: None)
        kind, _, argument = data.partition(":")

        if kind == FLAG_MESSAGE and argument.isdigit():
            self._send(chat_id, self.page_flag_message(int(argument), answer))
            return
        answer()

        if kind == GO_BACK:
            # Whatever listing the reader came from, shown again where they left it.
            self.tapped(chat_id, argument)
            return
        if kind == OPEN_MESSAGE:
            message_id, _, back_to = argument.partition("|")
            if message_id.isdigit():
                self.open_message(chat_id, int(message_id), back_to)
            return
        if kind == AS_MARKDOWN and argument.isdigit():
            self.download_markdown(chat_id, int(argument))
            return
        if kind == IMPORTANT_MEETINGS:
            # Here rather than in the table below, because this is the one answer that is
            # not a `Page`: it writes itself into a draft a day at a time and needs the chat
            # to write to. In the table it was called with no arguments at all, which is a
            # TypeError the poll loop swallows — the tap did nothing, said nothing, and left
            # nothing on the screen.
            self.page_important_meetings(chat_id)
            return

        offset, _, query = argument.partition(":")
        day, _, position = argument.partition(":")
        self._send(chat_id, {
            MAIL_PAGE: lambda: self.page_mail(argument),
            SEARCH_PAGE: lambda: self.page_search(query, int(offset or 0)),
            SCHEDULE_DAY: lambda: self.page_schedule(argument),
            OPEN_EVENT: lambda: self.page_event(day, int(position or 0)),
        }.get(kind, lambda: None)())

    def page_reply(self, chat_id: int, text: str, message_id: int | None,
                   replied_to: list[str]) -> "Page":
        """A Telegram reply to a card, sent on as a reply-all to the mail that card is about.

        The outcome is a reaction on the owner's own message, so the chat is not filled with
        confirmations of things that simply worked; words follow only when something did not
        (research D8).
        """
        answered = next(
            (data.partition(":")[2] for data in replied_to if data.startswith(f"{AS_MARKDOWN}:")),
            "",
        )

        if not answered.isdigit():
            # Buttons, but none naming a mail: a listing, the schedule. The owner replied to
            # something this bot cannot turn into one message to answer.
            return Page(reaction="👎", reply_to=message_id, text=escape_html(
                "Open the original message and reply to its card."))
        if not self.settings.reply_from_telegram:
            return Page(reaction="👎", reply_to=message_id,
                        text=escape_html("Replies from Telegram are disabled."))
        if not text:
            return Page(reaction="👎", reply_to=message_id,
                        text=escape_html("Replies must contain text."))

        result = reply_mail.reply_all(
            self.store, self.mailbox_accounts, self.settings, int(answered), text,
            "telegram", f"telegram:{self.action.name}:{chat_id}:{message_id}",
        )
        if result.status == "sent":
            return Page(reaction="👍", reply_to=message_id)
        if result.status == "unknown":
            return Page(reaction="🤔", reply_to=message_id, text=escape_html(result.reason))
        return Page(reaction="👎", reply_to=message_id, text=escape_html(result.reason))

    def _react(self, chat_id: int, message_id: int | None, emoji: str) -> None:
        if message_id is None:
            return
        try:
            self.telegram.react(chat_id, message_id, emoji)
        except Exception as error:  # noqa: BLE001 — a missing reaction is not a failed reply
            log.warning("telegram %s: reaction not set — %s", self.action.name, error)

    def page_flag_message(self, message_id: int, answer) -> "Page":
        """Flag one message on Exchange and say, over the chat, what happened.

        A notice rather than a message: the answer belongs to the tap, and a chat that gains
        a line every time the owner flags something is a chat nobody can read afterwards.
        """
        result = flag_mail.flag_messages(
            self.store, self.mailbox_accounts, [message_id], True
        )[0]
        said = {
            "ok": "🚩 Message flagged",
            "not_found": "Message moved or deleted from the mailbox",
        }.get(result.status, f"Action failed: {result.detail}")
        return Page(notice=said, notice_shown=answer)

    def _send(self, chat_id: int, page: "Page | None") -> None:
        """Put one answer on the screen. The only place a `page_` method's result is sent.

        Everything the four ways of answering had in common lives here, so a handler decides
        *what* the answer is and never *how* it arrives:

        - `thinking` writes the answer as a draft, so a slow one — anything reaching Exchange
          — is watched arriving instead of waited for in silence. The draft goes up first and
          the answer is worked out after it, which is what makes the two happen in that order.
        - `notice` is shown over the chat rather than in it, which is what a tap's outcome is.
        - `reaction` marks the reader's own message; words follow only if there are any.
        """
        if page is None:
            return
        if page.reaction:
            self._react(chat_id, page.reply_to, page.reaction)
        if page.notice is not None:
            page.notice_shown(page.notice)
            return
        # An empty string, and not merely anything falsy: a `text` that is callable is
        # something to work out rather than nothing to send, and every callable is truthy.
        if page.text == "":
            return
        if page.thinking:
            drafting = self.telegram.drafting(chat_id)
            drafting.show(_thinking(page.thinking))
            drafting.finish(page.written(), attached=page.attached)
            return
        self.say(chat_id, page.written(), page.buttons, page.long_form, page.attached,
                 photos=page.photos, reply_to=page.reply_to)

    def say(self, chat_id: int, text: str, buttons=None, long_form=None, attached=None,
            photos=None, reply_to=None) -> None:
        """One answer, however many messages it takes."""
        self.telegram.say(chat_id, text, buttons, long_form, attached, photos=photos,
                          reply_to=reply_to)

    # --- Mail --------------------------------------------------------------------------

    def page_mail(self, cursor: str = "") -> "Page":
        """One page of mail, newest first, going back as far as anyone cares to scroll.

        Use a cursor so new arrivals cannot move the next page.
        """
        size = self.settings.telegram_page_size
        before, already_shown = _cursor_of(cursor)
        # One beyond the page, to know whether there is another without counting anything.
        rows = self.store.newest_messages(before, size + 1)
        return Page(text=self._listing(
            "", rows[:size], _next_cursor(rows, size, already_shown),
            nothing_found="No messages.", numbered_from=already_shown,
            back_to=f"{MAIL_PAGE}:{cursor}" if cursor else MAIL_PAGE,
        ))

    def page_search(self, query: str, offset: int) -> "Page":
        """One page of search results, over the period the query named if it named one.

        The answer always says what was searched for and over what, because a period read
        wrongly changes the result silently and nothing else would make it visible (FR-018).
        """
        query = (query or "").strip()
        if not query:
            return Page(text=SEARCH_PROMPT)

        today = datetime.now(self.settings.calendar_zone).date()
        words, start, end = query_period.extract(query, today)
        if not words:
            # The query was nothing but a period. That is a listing, not a search, and the
            # mail path already does it properly.
            return Page(
                text=f"<p>🔍 Add a keyword to the date range {escape_html(query)}.</p>")

        after, before = self._period_bounds(start, end)
        answer = search_mail.search_messages(
            self.store, words, self.settings.telegram_max_results,
            received_after=after, received_before=before, settings=self.settings,
        )
        rows = self._rows_for(answer["results"])
        kinds = answer["match_kind"]
        # A conversation is one result. Saying how many of its messages matched is what keeps
        # that from looking like results going missing.
        in_thread = answer.get("conversation_matches", {})

        title = f"🔍 <b>{escape_html(words)}</b>"
        if start:
            title += f"<br>📅 {_period_shown(start, end)}"
        related_only = rows and all(kinds.get(row["id"]) == "meaning" for row in rows)
        if related_only:
            # Distinguish related passages from literal search results.
            title += "<br><i>No exact matches. Related messages appear below.</i>"

        size = self.settings.telegram_page_size
        offset = max(0, min(offset, max(0, (len(rows) - 1) // size * size)))
        page = rows[offset : offset + size]
        found = str(len(rows))
        heading = ""
        if offset == 0:
            heading = f"<p>{title} · {found} found</p>" if not related_only \
                else f"<p>{title}</p>"
        more = offset + size < len(rows)
        return Page(text=self._listing(
            heading, page,
            f"{SEARCH_PAGE}:{offset + size}:{words[:40]}" if more else "",
            next_label=f"Showing {offset + len(page)} of {found}",
            match_kind=kinds, in_thread=in_thread, numbered_from=offset,
            back_to=f"{SEARCH_PAGE}:{offset}:{words[:20]}",
            nothing_found=(
                "No matches.<br><br>"
                "Try a single keyword "
                "or remove the date filter."
                + ("<br>Only the dates shown above were searched." if start else "")
            ),
        ))

    def _listing(self, heading, page, next_data, nothing_found="Nothing to show.",
                 match_kind=None, in_thread=None, numbered_from=0, next_label="",
                 back_to="") -> str:
        """A whole listing as **one message**, each entry followed by its own button.

        This is what inline buttons buy. A button attached to a message can only sit under
        all of it, so a page of ten had to be ten messages for the button to stay beside the
        result it opens; written into the text, it follows its entry and the page is one
        message again. The reader gets a list they can scan rather than a stack of cards.
        """
        if not page:
            return f"{heading}<p>{nothing_found}</p>" if heading else f"<p>{nothing_found}</p>"

        parts = [heading] if heading else []
        for number, row in enumerate(page, numbered_from + 1):
            parts.append(self._result_line(number, row, match_kind, in_thread))
            parts.append(buttons_html([[
                {"text": "✉️ Open", "callback_data": _open_from(row["id"], back_to)},
                {"text": "🚩", "callback_data": f"{FLAG_MESSAGE}:{row['id']}"},
            ]]))
        if next_data:
            parts.append(f"<p>{next_label}</p>" if next_label else "<hr>")
            parts.append(buttons_html([[{"text": "Next ›", "callback_data": next_data,
                                         "style": "success"}]]))
        return "".join(parts)

    @staticmethod
    def _direction_mark(row) -> str:
        """Which way this message went, from the mailbox that holds it.

        Check the address because folder names are localized.
        """
        sender = (row["sender_address"] or "").strip().lower()
        mailbox = (row["mailbox"] or "").strip().lower()
        return OUTGOING_MARK if sender and sender == mailbox else INCOMING_MARK

    def _result_line(self, number: int, row, match_kind, in_thread=None) -> str:
        """One result as a reader scans it: who, when, what, and whether it carried files."""
        sender = escape_html(row["sender_name"] or row["sender_address"] or "unknown sender")
        subject = escape_html(row["subject"] or "no subject")
        # Only count files available for download.
        clip = f" 📎{row['kept_file_count']}" if row["kept_file_count"] else ""
        # `≈` marks a result nothing in the text actually matched. Without it a guess and a
        # hit look identical, and the reader cannot tell which they are looking at.
        close = "≈ " if match_kind and match_kind.get(row["id"]) == "meaning" else ""
        matched = (in_thread or {}).get(row["id"], 1)
        thread = f" · +{matched - 1} in thread" if matched > 1 else ""
        # The subject in `<code>` here as well as on the card: Telegram copies a code span
        # when it is tapped, and a subject is most often wanted somewhere else — a ticket, a
        # reply, a search in another system. It also tells the two lines apart at a glance.
        outgoing = f"{OUTGOING_MARK} " if self._direction_mark(row) == OUTGOING_MARK else ""
        # An invitation's own date, under its subject. The subject of a meeting says what it
        # is about and never when it is, and "when" is the whole question a reader has about
        # one — asking for it meant opening the message (FR-041b). The same line the card
        # shows, so the two cannot drift apart.
        scheduled = self._meeting_when(row) if MEETING_FORMS.get(row["item_kind"] or "") else ""
        when = f"<br>🗓 {scheduled}" if scheduled else ""
        return (f"<p>{number}. {close}{outgoing}<b>{sender}</b> ·"
                f" {self._local_time(row['received_time'])}"
                f"{thread}<br><code>{subject}</code>{clip}{when}</p>")

    def page_message(self, message_id: int, back_to: str = "") -> "Page":
        """One message as a card.

        Its attachments are not part of this: they are files, several messages of their own,
        and they follow the card rather than being it. The dispatcher sends them after the
        page, which is the one thing here `Page` deliberately does not describe.
        """
        row = self.store.get_message(message_id)
        if row is None:
            return Page(text="Message no longer available.")
        # The pictures the body refers to travel inside the message, each where the sender
        # put it. Only inline images can: an attached file is a file, and `download_attachments`
        # offers those under their own names.
        album = self._inline_photos(message_id)
        return Page(
            text=self.render_message(message_id, album),
            # The message's own buttons are written into it, where they follow its text the
            # way a listing's follow each entry. Only the way back is attached: it belongs to
            # where the reader came from rather than to the message, and it is the one that
            # must survive whatever the message does.
            buttons=self._message_buttons(message_id),
            attached=_back_button(back_to),
            photos=album.photos,
        )

    def open_message(self, chat_id: int, message_id: int, back_to: str = "") -> None:
        """The card, then its attachments as the files they are.

        What the sender wrote, not the thread beneath it. Most replies quote everything said
        before, so the quotation is usually the bulk of what arrived and almost never what
        the reader came for — `📖 Expand` is there for when it is.
        """
        self._send(chat_id, self.page_message(message_id, back_to))
        if self.store.get_message(message_id) is not None:
            self.download_attachments(chat_id, message_id)

    def download_markdown(self, chat_id: int, message_id: int) -> None:
        """The whole message as a file: quotation, tables, everything the card shortened.

        `download_` rather than `page_`, and the difference is real: a page is composed and
        sent as a message, a download is handed to Telegram's upload. Nothing about it fits
        `Page`, which is why it takes the chat itself.
        """
        row = self.store.get_message(message_id)
        if row is None:
            self._send(chat_id, Page(text="Message not found."))
            return
        self.telegram.offer_text_as_file(
            chat_id, _message_filename(row), row["content"] or "",
            caption=row["subject"] or "message",
        )

    def render_message(self, message_id: int, photos=None) -> str | None:
        """One message as a card: what it is about, who sent it, and what they wrote.

        The subject is a heading, the sender the line under it, and the facts a reader checks
        rather than reads — who else it went to, when it arrived, what it carried — sit in a
        quotation block below them.

        The quoted conversation goes into a `<details>` block, not a highlighted one: the
        point of it is to be **out of the way**, and a quotation block draws the eye to what
        the reader least wants to look at.
        """
        row = self.store.get_message(message_id)
        if row is None:
            return None

        parts = [f"<h1>{escape_html(row['subject'] or 'no subject')}</h1>",
                 f"<p>{self._direction_mark(row)} <i>"
                 f"{escape_html(_short_name(row['sender_name']) or row['sender_address'])}"
                 f"</i></p>"]

        aside = []
        meeting = MEETING_FORMS.get(row["item_kind"] or "")
        if meeting:
            # What happened, and *when the meeting is* — the fact the reader wants and the
            # one the subject line rarely carries (FR-041b). Marked, so the meeting's own
            # date is never mistaken for the time the mail arrived, which sits beside it in
            # the plain numeric form for exactly that reason.
            aside.append(meeting)
            scheduled = self._meeting_when(row)
            if scheduled:
                aside.append(f"🗓 {scheduled}")
            repeats = _how_often_it_repeats(row)
            if repeats:
                aside.append(f"🔁 {repeats}")
        addressed = _addressed_to(row, self.settings.bulk_recipient_threshold)
        if addressed:
            aside.append(addressed)
        aside.append(f"🕐 {self._local_time(row['received_time'])}" if meeting
                     else f"🕐 {self._written_time(row['received_time'])}")
        kept = [a for a in self.store.get_message_attachments(message_id) if not a["is_inline"]]
        if kept:
            aside.append(f"📎 {len(kept)} {_files_word(len(kept))}")
        parts.append("<blockquote><p>" + "<br>".join(aside) + "</p></blockquote>")

        head = "".join(part for part in parts if part)
        # Room left for the buttons written in after this, which are part of the same message
        # and count against the same limit.
        budget = RICH_CHARACTER_LIMIT - len(head) - ROOM_FOR_BUTTONS
        return head + _with_the_quotation_put_away(row["content"] or "", budget, photos)

    def _message_buttons(self, message_id: int) -> list:
        """A step each way along the conversation, the whole message as a file, and the way
        back to wherever this was opened from.

        Reading a reply raises the same two questions every time — what was said before, and
        what was said after — and without these the answer is to go back to the listing and
        find it by eye (FR-041a).

        `📥 Markdown` is offered on **every** message, not only on one too long to show. It
        costs a button and it is the whole message as text: quotable, searchable, and the
        answer to anything the card had to shorten.
        """
        earlier, later = self.store.conversation_neighbours(message_id)
        step = []
        if earlier:
            step.append({"text": "← Previous",
                         "callback_data": f"{OPEN_MESSAGE}:{earlier[-1]}"})
        if later:
            step.append({"text": "Next →",
                         "callback_data": f"{OPEN_MESSAGE}:{later[0]}"})
        step.append({"text": "📥 Markdown", "callback_data": f"{AS_MARKDOWN}:{message_id}"})
        # Flag only, never unflag: a button written into a rich message cannot be swapped
        # for its opposite without sending the whole message again, and the listing it also
        # sits in cannot be rebuilt from a tap. Unflagging stays in Outlook and the agent
        # (research D9).
        step.append({"text": "🚩", "callback_data": f"{FLAG_MESSAGE}:{message_id}"})
        return [step]

    def _inline_photos(self, message_id: int) -> PhotoAlbum:
        """An album that can fetch any inline picture this message stored, by its path.

        Keyed by the path written into the markdown, which is the same relative path the
        store keeps — that is what makes the reference in the text and the file on disk the
        same picture. Files are read only for images actually referred to.
        """
        root = self.store.attachments_root
        inline = {
            attachment["relative_path"]
            for attachment in self.store.get_message_attachments(message_id)
            if attachment["is_inline"] and _is_a_picture(attachment)
        }

        def load(path: str) -> bytes | None:
            if path not in inline:
                return None
            try:
                return (root / path).read_bytes()
            except OSError:
                # The row says it is there and the disk disagrees. The message is still worth
                # sending without the picture, so this is a missing illustration, not an error.
                return None

        return PhotoAlbum(load)

    def download_attachments(self, chat_id: int, message_id: int) -> None:
        """Each kept file under its own name — and the images together, as one collage.

        A `download_`, not a `page_`: these are files handed to Telegram's upload, several
        messages of their own, and they follow a card rather than being one.

        Images sent one per message is a scroll of half-screens where a collage is a glance.
        Everything else keeps its own name and goes as a document, because that is what it
        is: a contract is not a picture of a contract.

        Inline images are skipped throughout: they are the decorative parts of the message
        body, which collection already decided not to keep as documents.
        """
        root = self.store.attachments_root
        kept = [a for a in self.store.get_message_attachments(message_id) if not a["is_inline"]]
        pictures = [a for a in kept if _is_a_picture(a) and (root / a["relative_path"]).exists()
                    and a["byte_size"] <= DOCUMENT_BYTE_LIMIT]
        if len(pictures) > 1:
            self._download_collage(chat_id, [root / a["relative_path"] for a in pictures])
            kept = [a for a in kept if a not in pictures]

        for attachment in kept:
            named = escape_html(attachment["filename"])
            if attachment["byte_size"] > DOCUMENT_BYTE_LIMIT:
                self.say(chat_id, f"📎 {named} — {attachment['byte_size'] / 1048576:.0f} MB, "
                                  f"above the Telegram upload limit (50 MB).")
            elif not (root / attachment["relative_path"]).exists():
                self.say(chat_id, f"📎 {named} — file missing on disk.")
            elif not self.telegram.offer_file(
                chat_id, root / attachment["relative_path"], attachment["filename"]
            ):
                self.say(chat_id, f"📎 {named} — upload failed.")

    # --- The calendar ------------------------------------------------------------------

    def _download_collage(self, chat_id: int, paths: list) -> None:
        """Several images as one block. Telegram takes ten at a time."""
        for batch in (paths[index:index + 10] for index in range(0, len(paths), 10)):
            try:
                self.telegram.send_photo_group(
                    chat_id, [(path.name, path.read_bytes()) for path in batch]
                )
            except Exception as error:  # noqa: BLE001 — the files still exist; say so and go on
                log.warning("telegram %s: collage not sent — %s", self.action.name, error)
                for path in batch:
                    self.telegram.offer_file(chat_id, path, path.name)

    def _day_buttons(self, around: date) -> list:
        """A fortnight of working days, and a step either side of the one being looked at.

        Two rows of five: this week and next, Monday to Friday. Weekends are left out because
        nothing is in them — a calendar is a working week, and ten buttons that all lead
        somewhere beat fourteen where four lead nowhere.

        Today is blue, so the grid says where you are without anyone reading the dates. An
        attached keyboard takes three of the seven colours — `primary`, `success`, `danger`,
        measured against the live API — and refuses the rest outright, taking the message with
        them; `telegram_api` drops a colour it cannot carry rather than letting that happen.
        There is no "Today" button: the grid holds today already, and a button for it would
        be the same day twice.
        """
        monday = around - timedelta(days=around.weekday())
        today = self._today()
        rows = []
        for week in (0, 1):
            row = []
            for weekday in range(5):
                day = monday + timedelta(weeks=week, days=weekday)
                button = {"text": _WEEKDAY_NAMES[weekday],
                          "callback_data": f"{SCHEDULE_DAY}:{day.isoformat()}"}
                if day == today:
                    button["style"] = "primary"
                row.append(button)
            rows.append(row)
        rows.append([
            {"text": f"‹ {_meeting_date(around - timedelta(days=1))}",
             "callback_data": f"{SCHEDULE_DAY}:{(around - timedelta(days=1)).isoformat()}"},
            {"text": f"{_meeting_date(around + timedelta(days=1))} ›",
             "callback_data": f"{SCHEDULE_DAY}:{(around + timedelta(days=1)).isoformat()}"},
        ])
        if self.settings.important_organizers:
            rows.append([{"text": "❗ Important meetings",
                          "callback_data": IMPORTANT_MEETINGS}])
        return rows

    def page_schedule(self, when: str = "") -> "Page":
        """A day's meetings, with the picker under them so the next day is one tap away.

        With no day named, the picker alone: asking which day is the answer to `/schedule`.

        The picker is attached beneath rather than written into the listing: it belongs to
        the calendar rather than to this particular day, and a keyboard under the message is
        where a reader looks for controls.

        The calendar is the one thing here that reaches Exchange, and an uncached day takes
        the better part of a second — or, with the server unreachable, the better part of
        two minutes. So this answer is drafted, and its text is handed over as something to
        call rather than as something already worked out: `_send` puts the draft up first
        and reads the calendar after.
        """
        today = self._today()
        if not when:
            return Page(text=SCHEDULE_PROMPT, attached=self._day_buttons(today))

        # Parsed once, here, and the answer follows from it. It used to be parsed twice —
        # once for the picker and once for the listing — and the two disagreed about a date
        # neither understood: the picker went to today and the text said it had not understood.
        day = query_period.parse_day(when, today)
        if day is None:
            return Page(
                text=f"<p>📅 Unrecognized date “{escape_html(when)}”.</p>"
                     f"<p>Try <code>today</code>, <code>tomorrow</code>, "
                     f"<code>day after tomorrow</code>, <code>12.09</code>, "
                     f"<code>12 September</code>.</p>",
                attached=self._day_buttons(today),
            )
        return Page(
            text=lambda: self._day_listing(day),
            attached=self._day_buttons(day),
            thinking=f"Loading schedule for {_day_title(day, today)}…",
        )

    def _today(self) -> date:
        return datetime.now(self.settings.calendar_zone).date()

    def _day_listing(self, day: date) -> str:
        """One day's meetings: a heading, then a message per meeting with a button to open it."""
        today = self._today()
        if self.schedule_reader is None:
            return "<p>📅 Calendar unavailable.</p>"
        answered, trouble = self._read_day(day)
        if trouble:
            return f"<h2>{_day_title(day, today)}</h2><p>⚠️ {trouble}</p>"

        events = answered.events if answered else ()
        heading = f"<h2>{_day_title(day, today)}</h2>"
        if not events:
            # Worth saying out loud: an empty answer is indistinguishable from a calendar
            # that could not be read, and the two call for opposite reactions.
            return f"{heading}<p>No meetings scheduled.</p>"

        parts = [heading]
        # Where the day has got to, on a day the reader is living through. A rule before the
        # meeting that is running or is next divides what is done from what is coming, which
        # is the only question anyone has about today's list.
        now_at = _where_the_day_has_got_to(events) if day == today else None
        for position, event in enumerate(events):
            if position == now_at:
                parts.append("<hr>")
            parts.append(self._meeting_row(day, position, event))
        return "".join(parts)

    def _meeting_row(self, day, position: int, event) -> str:
        """One meeting as it appears in any listing, with the button that opens it.

        The same shape wherever a meeting is listed, so a day and a fortnight of important
        meetings cannot drift into looking like two different things.
        """
        lines = [f"🕐 {self._event_time(event)}",
                 _subject_of(event.subject, matters=self._matters(event))]
        if event.organizer_name:
            lines.append(f"👤 {escape_html(_short_name(event.organizer_name))}")
        return "<p>" + "<br>".join(lines) + "</p>" + buttons_html([[{
            "text": "🔍",
            "callback_data": f"{OPEN_EVENT}:{day.isoformat()}:{position}",
        }]])

    def _read_day(self, day):
        """One day from the calendar, and why it could not be read where it could not.

        Returns the day and an empty string, or None and the reason in words the reader can
        act on. The reason rather than a bare failure, because "the server is not answering"
        and "the server would not give me this day" call for different things from them.

        Read once. Retrying a timeout here can double the wait for a calendar day.
        """
        try:
            return self.schedule_reader.read(day, day).get(day), ""
        except Exception as error:  # noqa: BLE001 — the caller decides what a gap means
            log.warning("telegram %s: %s unreadable — %s", self.action.name, day, error)
            return None, _why_unreadable(error)

    def _matters(self, event) -> bool:
        """Whether this meeting was called by one of the people worth being told about.

        The rule itself lives in `calendar_schedule`, because the menu bar asks the same
        question of the same events and must get the same answer.
        """
        return calendar_schedule.called_by_someone_important(
            event, self.settings.important_organizers
        )

    def page_important_meetings(self, chat_id: int) -> None:
        """What the people who matter have called, written out as it is worked out.

        Takes the chat and returns nothing, unlike every other `page_` method, for a reason
        the `Page` shape deliberately does not cover: this answer appears a day at a time
        rather than all at once, so the draft is written to as the days come back. The reader
        watches fourteen days being looked through instead of watching nothing. Each day with
        something in it appears as it is found, under a note saying where the search has got
        to.
        """
        today = self._today()
        drafting = self.telegram.drafting(chat_id)
        drafting.show(_thinking("Loading calendar…"))

        window = self.settings.important_meetings_days
        heading = f"<h2>Important meetings</h2><p>Next {window} {_days_counted(window)}</p>"
        if not self.settings.important_organizers:
            drafting.finish("<h2>Important meetings</h2>"
                            "<p>No important organizers configured.</p>")
            return
        if self.schedule_reader is None:
            drafting.finish("<p>📅 Calendar unavailable.</p>")
            return
        parts, found = [heading], 0
        for offset in range(self.settings.important_meetings_days):
            day = today + timedelta(days=offset)
            drafting.show(_thinking(f"Checking {_meeting_date(day)}…") + "".join(parts))
            answered, trouble = self._read_day(day)
            if trouble:
                # Said rather than skipped. A day silently missing from a list of important
                # meetings reads as "nothing that day", which is the one wrong answer this
                # list can give.
                if found:
                    parts.append("<hr>")
                parts.append(f"<h2>{_day_title(day, today)}</h2><p>⚠️ {trouble}</p>")
                found += 1
                continue
            # Enumerated over the whole day, because the position is how the button finds the
            # meeting again — counting only the important ones would open the wrong one.
            theirs = [(position, event) for position, event in enumerate(answered.events)
                      if self._matters(event)] if answered else []
            if not theirs:
                # A day nobody called anything on is not an empty day worth showing; it is a
                # day with no answer in it.
                continue
            if found:
                parts.append("<hr>")
            parts.append(f"<h2>{_day_title(day, today)}</h2>")
            for position, event in theirs:
                parts.append(self._meeting_row(day, position, event))
                found += 1

        if not found:
            drafting.finish(heading + "<p>No meetings scheduled by these organizers.</p>",
                            attached=self._day_buttons(today))
            return
        drafting.finish("".join(parts), attached=self._day_buttons(today))

    def page_event(self, on_day: str, position: int) -> "Page":
        """One meeting in full: when, who called it, who is invited, and what it says.

        Who has accepted is half of what anyone wants to know before a meeting, and a
        schedule cannot carry it — a listing is compact by design. This reads from Exchange
        rather than from the store, because the calendar is never stored.

        Named by the day and the place in it rather than by the meeting's identifier, which
        is 200 bytes where a button holds 64. Re-reading the day is what the listing did a
        moment ago, so it is cached and costs nothing; and if the day has changed underneath,
        what comes back names itself, so a mismatch is visible rather than silent.

        What is cheap is decided here and what reaches Exchange is handed over to be called
        later, so "Loading meeting…" is on the screen while it is being read rather than after.
        The reading is not always cheap: the day may have fallen out of the cache, and
        opening the meeting asks each mailbox in turn until one of them owns it.
        """
        if self.schedule_reader is None:
            return Page(text="📅 Calendar unavailable.")
        day = query_period.parse_day(on_day, datetime.now(self.settings.calendar_zone).date())
        if day is None:
            return Page(text="📅 Unrecognized date.")
        return Page(text=lambda: self._event_card(day, position), thinking="Loading meeting…")

    def _event_card(self, day: date, position: int) -> str:
        """One meeting written out, or why it cannot be — everything that reaches Exchange."""
        try:
            events = self.schedule_reader.read(day, day).get(day)
            events = events.events if events else ()
            if position >= len(events):
                return "📅 Schedule changed. Meeting no longer available."
            detail = self.schedule_reader.event(events[position].event_id)
        except Exception as error:  # noqa: BLE001 — one unreachable mailbox is not a crash
            log.warning("telegram %s: event unreadable — %s", self.action.name, error)
            return f"📅 Could not open the meeting. {_why_unreadable(error)}"
        if detail is None:
            return "📅 Meeting no longer available."

        zone = self.settings.calendar_zone
        started = _clock(detail.start, zone)
        when = _day_title(detail.start.astimezone(zone).date(), datetime.now(zone).date()) + (
            " · all day" if detail.is_all_day
            else f" · {started}–{_clock(detail.end, zone)}"
                 + self._on_the_readers_clock(detail.start, started)
        )
        parts = [f"<h1>{escape_html(detail.subject or 'no subject')}</h1>"]
        if detail.organizer_name:
            parts.append(f"<p>👤 <i>{escape_html(_short_name(detail.organizer_name))}</i></p>")
        aside = [f"🗓 {when}"]
        aside.extend(_attendee_lines(detail.attendees))
        if detail.attachment_names:
            aside.append("📎 " + ", ".join(escape_html(name)
                                          for name, _type in detail.attachment_names))
        parts.append("<blockquote><p>" + "<br>".join(aside) + "</p></blockquote>")
        parts.append(markdown_to_telegram_html(detail.content or ""))
        return "".join(part for part in parts if part)

    def _event_time(self, event) -> str:
        """When a meeting runs, on the calendar's clock — and when it starts, on the reader's."""
        if event.is_all_day:
            return "<b>all day</b>"
        zone = self.settings.calendar_zone
        started = _clock(event.start, zone)
        runs = f"{started}–{_clock(event.end, zone)}"
        return f"<b>{runs}</b>" + self._on_the_readers_clock(event.start, started)

    def _on_the_readers_clock(self, moment, fallback: str) -> str:
        """When it starts where the reader is, for Telegram to render on their own clock.

        Nothing here works out that zone and nothing needs to: `tg-time` carries the moment
        and Telegram puts it where they are.

        In brackets, and not bold. A separator only says *another thing follows*; brackets say
        what kind of thing — an aside, subordinate to the time beside it. And the start alone,
        because a second range would read as two meetings.
        """
        if not self.settings.show_local_time:
            return ""
        return (f" [<tg-time unix=\"{int(moment.timestamp())}\" format=\"t\">"
                f"{fallback}</tg-time>]")

    # --- Notifications -----------------------------------------------------------------

    def notify(self, selection) -> None:
        """The action, as the dispatcher calls it. Hands over and returns at once.

        This runs on the collector's thread, so it must not wait on a network: a Telegram
        timeout here would hold up collecting mail, which is the thing that matters (FR-109).
        """
        self.outgoing.put(selection)

    def tell_the_owner(self, sentence: str) -> None:
        """Queue one sentence about the service itself. Hands over and returns at once.

        Called from the collector's thread, so — like `notify` — it must not wait on a
        network: a Telegram timeout here would hold up collecting mail (FR-109).
        """
        self.about_the_service.put(sentence)

    def deliver_pending(self) -> None:
        """Send whatever is queued: what the rules selected, and what the service has to say.

        A notification that cannot be sent is dropped rather than retried: it is worth having
        now or not at all, and a queue of stale ones is worse than a gap.
        """
        self._deliver_what_the_service_has_to_say()
        while True:
            try:
                selection = self.outgoing.get_nowait()
            except queue.Empty:
                return
            if self.paused:
                # Dropped, not held. The pause message says so, which is what makes this the
                # owner's decision to miss things rather than a silent loss (FR-095).
                continue
            if not self.rate.take():
                self.pause(self.PAUSED_BY_RATE)
                continue
            self._deliver(selection)

    def _deliver_what_the_service_has_to_say(self) -> None:
        """Send the collector's sentences about the service, past the pause and the rate.

        Past both deliberately. A pause is the owner deciding not to be shown *mail*, and its
        own message says what it costs — mail arriving during one is dropped. This is the
        opposite case: mail is not arriving at all, which is the one thing a paused reader
        still needs to hear, and it is at most one sentence per outage, so it cannot be the
        flood a rate limit exists to stop.
        """
        while True:
            try:
                sentence = self.about_the_service.get_nowait()
            except queue.Empty:
                return
            if self.notify_account is None:
                continue
            self.say(self.notify_account, sentence)

    def _deliver(self, selection) -> None:
        """One notification: the message as it would be opened, plus the rule that caused it."""
        if self.notify_account is None:
            return
        album = self._inline_photos(selection.message_id)
        text = self.render_message(selection.message_id, album)
        if text is None:
            return
        row = self.store.get_message(selection.message_id)
        self.say(
            self.notify_account,
            f"🔔 <b>{escape_html(', '.join(selection.rule_names))}</b>\n{text}",
            self._message_buttons(selection.message_id),
            long_form=(_message_filename(row), row["content"] or ""),
            photos=album.photos,
        )
        self.download_attachments(self.notify_account, selection.message_id)

    def pause(self, reason: str) -> None:
        """Stop notifying, and say so once.

        Once, not per suppressed message: the point of a rate limit is to stop a flood, and
        announcing each thing it stopped would be the flood.
        """
        if self.paused or self.notify_account is None:
            self.paused = self.paused or reason
            return
        self.paused = reason
        said = (
            f"⏸ Notifications paused after exceeding "
            f"{self.action.rate_per_minute} per minute."
            if reason == self.PAUSED_BY_RATE
            else "⏸ Notifications paused."
        )
        # Saying what a pause costs is required: notifications arriving during one are
        # dropped, not held, so a pause is a decision to miss things rather than defer them
        # (FR-096).
        self.say(self.notify_account,
                 f"{said}\nNotifications during the pause will be skipped."
                 f"\n/resume — resume notifications")

    def page_resume(self) -> "Page":
        """Clear a pause however it was set (FR-094)."""
        was, self.paused = self.paused, None
        self.rate.forget()
        if was == self.PAUSED_BY_RATE:
            return Page(text="▶️ Notifications resumed after automatic pause.")
        if was:
            return Page(text="▶️ Notifications resumed.")
        return Page(text="▶️ Notifications are already on.")

    def page_pause(self) -> "Page":
        """Stop notifying until told otherwise. `pause` says so itself, so nothing is added."""
        self.pause(self.PAUSED_BY_HAND)
        return Page()

    # --- Is it working? ----------------------------------------------------------------

    @staticmethod
    def _mailbox_condition(state) -> tuple[str, str]:
        """One mailbox's condition: the mark, and what it says.

        Three states and not two. A mailbox in a passing outage used to read "✅ healthy"
        while the collector was failing against it every minute — which is exactly what the
        hour-long outage message tells the owner to come and look at, so the two would have
        contradicted each other on the one screen meant to settle it.
        """
        if state is None or (not state.permanently_failed and state.last_error is None):
            return "✅", "healthy"
        if state.permanently_failed:
            return "❌", "unavailable"
        out_of_contact = _age((time.monotonic() - state.failing_since) / 3600)
        return "⚠️", f"disconnected for {out_of_contact.removesuffix(' ago')}"

    def page_status(self) -> "Page":
        """When mail last arrived, how much lately, and whether every mailbox is reachable.

        The same facts `make status` prints, on the phone — which is where anyone would
        actually look. This service once stopped collecting for four days without anyone
        noticing, and that is what this command exists for.
        """
        now = datetime.now(timezone.utc)
        summaries = self.store.collection_summary(
            (now - timedelta(hours=1)).isoformat(), (now - timedelta(days=1)).isoformat()
        )
        if not summaries:
            return Page(text="⚙️ <b>Status</b>\n\nNo mail collected yet.")

        newest = max(row["newest"] for row in summaries if row["newest"])
        age_hours = (now - datetime.fromisoformat(newest)).total_seconds() / 3600
        lines = [
            "⚙️ <b>Status</b>",
            "",
            f"🕐 Latest message: {self._local_time(newest)} ({_age(age_hours)})",
            f"📬 Last 24 h: {sum(row['last_day'] or 0 for row in summaries)}"
            f" · last hour: {sum(row['last_hour'] or 0 for row in summaries)}",
            f"🗄 Total: {sum(row['total'] for row in summaries)}",
            "",
        ]
        for row in summaries:
            mark, says = self._mailbox_condition(self.mailbox_states.get(row["mailbox"]))
            lines.append(f"{mark} {escape_html(row['mailbox'])} — {says}")
        if self.paused:
            # Being told is the point: a paused bot and a quiet mailbox look identical from
            # the outside, and only one of them is something the owner did (FR-098).
            how = "rate limit" if self.paused == self.PAUSED_BY_RATE else "manual"
            lines += ["", f"⏸ Notifications paused ({how}). /resume — resume notifications."]
        if age_hours > 24:
            lines += ["", "⚠️ No new mail for over a day. Check sync.log."]
        return Page(text="\n".join(lines))

    # --- Times, on the owner's clock ----------------------------------------------------

    def _local_time(self, stored: str) -> str:
        """A stored UTC time on the owner's clock, in figures: `11.09 14:44`.

        Kept plain for listings and for a meeting card, where the date written out belongs to
        the meeting itself and a second written date beside it would be two things competing
        to be read as the important one.
        """
        return (datetime.fromisoformat(stored)
                .astimezone(self.settings.calendar_zone)
                .strftime("%d.%m %H:%M"))

    def _written_time(self, stored: str) -> str:
        """The same moment spelled out: `Fri 11 Sep, 14:44`."""
        moment = datetime.fromisoformat(stored).astimezone(self.settings.calendar_zone)
        return f"{_meeting_date(moment.date())}, {moment:%H:%M}"

    def _meeting_when(self, row) -> str:
        """When the meeting a message is about is scheduled, on the owner's clock.

        Read from the calendar part at display time rather than from a column filled on the
        way in. The part is the source and holds more than a date — a recurrence rule, a
        location, the meeting's own identifier — so keeping it whole leaves room for showing
        any of that later without collecting the mail again.

        An all-day event is written as a bare date and has no time to show. A meeting written
        without a zone is kept as the sender wrote it and shown as written — moving it by a
        guessed offset would be worse than showing the sender's own hour.
        """
        part = row["calendar_part"] if "calendar_part" in row.keys() else ""
        if not part:
            return ""
        written, finished = parse_mail.meeting_times_in(part)
        start = _moment(written)
        if start is None:
            return ""
        zone = self.settings.calendar_zone
        if len(written) == 10:  # a date alone: an all-day meeting
            return f"{_meeting_date(start.date())}, all day"
        known_zone = start.tzinfo is not None
        if known_zone:
            start = start.astimezone(zone)
        running = f"{start:%H:%M}"

        end = _moment(finished) if len(finished) > 10 else None
        if end is not None:
            running += f"–{end.astimezone(zone) if end.tzinfo else end:%H:%M}"

        # The same shape the calendar uses for the same fact: the hours in bold, and the
        # reader's own clock in brackets beside them. A meeting read off a message and the
        # same meeting read off the calendar should not look like two different things.
        #
        # The bracket needs a real moment to hand Telegram, so it is offered only for a
        # meeting whose zone the sender wrote. One written without a zone is shown as the
        # sender wrote it, and there is nothing to convert.
        shown = f"{_meeting_date(start.date())}, <b>{running}</b>"
        if known_zone:
            shown += self._on_the_readers_clock(start, f"{start:%H:%M}")
        return shown

    def _period_bounds(self, start, end) -> tuple[str, str]:
        """A pair of dates as the store compares received times: UTC, `after` exclusive.

        A second is taken off the start because `received_after` is exclusive, and a message
        that arrived at exactly midnight belongs to the day it names.

        The days are local and the bounds are not: `day_bounds` answers in the calendar's own
        zone, and the store compares text. Written out with a `+03:00` on it, a bound names
        the right moment and compares as the wrong one — so `store.as_utc_text` converts, and
        the period a reader is shown is the period that is searched.
        """
        if start is None:
            return "", ""
        zone = self.settings.calendar_zone
        day_start = calendar_schedule.day_bounds(start, zone)[0] - timedelta(seconds=1)
        day_end = calendar_schedule.day_bounds(end, zone)[1]
        return store.as_utc_text(day_start), store.as_utc_text(day_end)

    def _rows_for(self, results) -> list:
        """Search results as the rows a listing is built from, in the order search ranked them."""
        by_id = self.store.message_summaries_by_id([message_id for message_id, _ in results])
        return [by_id[message_id] for message_id, _ in results if message_id in by_id]


def _with_the_quotation_put_away(content: str, budget: int, photos=None) -> str:
    """The message body, with the conversation quoted beneath it tucked into `<details>`.

    Keep the latest reply visible. Cut the quoted text first if space runs out.

    Two cases have nothing to put away. A forward with nothing added has no words of its own,
    and a reply written *between* the quoted lines cannot be separated from them at all.
    """
    own, kind = strip_message_quotation.strip_quotation(content)
    if not own.strip() or kind == strip_message_quotation.CONTENT_SEE_FULL:
        return _cut_to_fit(markdown_to_telegram_html(content, photos), budget)

    quoted = content[len(own):].strip()
    written = _cut_to_fit(markdown_to_telegram_html(own, photos), budget)
    left = budget - len(written) - len(_WAS_CUT) - 40
    if not quoted or left < 200:
        return written
    folded = _cut_to_fit(markdown_to_telegram_html(quoted, photos), left)
    return f"{written}<details><summary>Quoted conversation</summary>{folded}</details>"


#: Said wherever something was left out, so a message that stops early never looks like a
#: message that ended.
_WAS_CUT = ("<hr><p><i>Message truncated. "
            "Use 📥 Markdown for the full text.</i></p>")


def _cut_to_fit(html: str, budget: int) -> str:
    """As much of this as fits, cut at a line boundary, with a rule and a word where it stops."""
    if len(html) <= max(budget, 0):
        return html
    room = max(budget - len(_WAS_CUT), 0)
    kept = html[:room]
    boundary = kept.rfind("<br>")
    if boundary > room // 2:
        kept = kept[:boundary]
    return kept + _WAS_CUT


#: Names on a card before it starts counting instead. Five covers the median of two and the
#: ninetieth percentile of fourteen without the header outgrowing the message under it.
RECIPIENTS_SHOWN = 5


def _addressed_to(row, bulk_threshold: int) -> str:
    """Who the message was addressed to, direct and copied together.

    Prefer display names and summarize bulk recipients with a count.
    """
    people = [_short_name(name) for name in
              _display_names(row, "recipients") + _display_names(row, "cc")]
    if not people:
        return ""
    if len(people) > bulk_threshold:
        return f"👥 Bulk mail, {len(people)} recipients"
    shown = ", ".join(escape_html(name) for name in people[:RECIPIENTS_SHOWN])
    rest = len(people) - RECIPIENTS_SHOWN
    return f"👥 {shown}" + (f" and {rest} more" if rest > 0 else "")


def _display_names(row, column: str) -> list[str]:
    """The stored address list as names a person would recognise."""
    if column not in row.keys():
        return []
    try:
        entries = json.loads(row[column] or "[]")
    except (TypeError, ValueError):
        return []
    return [entry.get("name") or entry.get("address", "") for entry in entries
            if entry.get("name") or entry.get("address")]


_MONTH_NAMES = query_period.MONTH_NAMES
_WEEKDAY_NAMES = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
_MONTH_SHORT = tuple(name[:3] for name in _MONTH_NAMES)
_REPEAT_WORDS = {"DAILY": "daily", "WEEKLY": "weekly", "MONTHLY": "monthly", "YEARLY": "yearly"}
_WEEKDAY_FROM_ICALENDAR = dict(zip(("MO", "TU", "WE", "TH", "FR", "SA", "SU"), _WEEKDAY_NAMES))
_RECURRENCE_RULE = re.compile(r"^RRULE:(.*)$", re.MULTILINE)


def _how_often_it_repeats(row) -> str:
    """How often this meeting recurs, or nothing when it happens once.

    Read from the calendar part at display time, which is the whole reason that part is kept
    rather than reduced to two timestamps: a recurrence is the second thing anyone wants to
    know about a meeting and it exists nowhere else once the invitation has been answered.
    """
    part = row["calendar_part"] if "calendar_part" in row.keys() else ""
    found = _RECURRENCE_RULE.search(part or "")
    if not found:
        return ""
    rule = dict(
        piece.split("=", 1) for piece in found.group(1).strip().split(";") if "=" in piece
    )
    said = _REPEAT_WORDS.get(rule.get("FREQ", "").upper(), "")
    if not said:
        return ""
    every = rule.get("INTERVAL", "1")
    if every != "1":
        said = f"every {every} " + {"DAILY": "days", "WEEKLY": "weeks",
                                     "MONTHLY": "months", "YEARLY": "years"}[rule["FREQ"].upper()]
    days = [_WEEKDAY_FROM_ICALENDAR.get(day.strip()[-2:], "")
            for day in rule.get("BYDAY", "").split(",") if day.strip()]
    if days and all(days):
        said += ", " + " ".join(days)
    return said


#: Which attachments are worth showing rather than handing over. A contract is not a picture
#: of a contract, so only actual pictures go into a collage.
PICTURE_TYPES = ("image/jpeg", "image/png", "image/gif", "image/webp", "image/heic")


def _is_a_picture(attachment) -> bool:
    return (attachment["content_type"] or "").lower().split(";")[0] in PICTURE_TYPES


def _where_the_day_has_got_to(events) -> int | None:
    """Which meeting is running or comes next, by position — or None if the day is over.

    "Running" wins over "next": a meeting you are in the middle of is where the day is, and
    the rule belongs above it rather than above the one after.
    """
    now = datetime.now(timezone.utc)
    for position, event in enumerate(events):
        if event.is_all_day:
            continue
        if event.start <= now <= event.end or event.start > now:
            return position
    return None


def _short_name(full: str) -> str:
    """Preserve all parts of the display name."""
    return full or ""


def _meeting_date(day: date) -> str:
    """A meeting's date as `Mon 24 Oct`."""
    return f"{_WEEKDAY_NAMES[day.weekday()]} {day.day} {_MONTH_SHORT[day.month - 1]}"


def _days_counted(count: int) -> str:
    return "day" if count == 1 else "days"


def _files_word(count: int) -> str:
    return "file" if count == 1 else "files"


def _day_title(day: date, today: date) -> str:
    named = {0: "today", 1: "tomorrow", 2: "day after tomorrow", -1: "yesterday"}.get(
        (day - today).days
    )
    written = _meeting_date(day)
    return f"{written}, {named}" if named else written


def _period_shown(start: date, end: date) -> str:
    """A period as a person would say it, so a misread one is obvious rather than silent."""
    if start == end:
        return f"{start.day} {_MONTH_NAMES[start.month - 1]}"
    if (start.month, start.year) == (end.month, end.year):
        return f"{start.day}–{end.day} {_MONTH_NAMES[start.month - 1]}"
    return (f"{start.day} {_MONTH_NAMES[start.month - 1]}"
            f" — {end.day} {_MONTH_NAMES[end.month - 1]}")


def _age(hours: float) -> str:
    """How long ago, in the unit a person would use for that distance."""
    if hours < 1:
        return f"{int(hours * 60)} min ago"
    if hours < 24:
        return f"{hours:.1f} h ago"
    return f"{hours / 24:.1f} d ago"


def _clock(moment: datetime, calendar_zone) -> str:
    return moment.astimezone(calendar_zone).strftime("%H:%M")


def _moment(written: str):
    """One stored time, or None where there is none to read."""
    try:
        return datetime.fromisoformat(written) if written else None
    except ValueError:
        return None


def _attendee_lines(attendees) -> list[str]:
    """Who was invited and what they answered, required before optional.

    Bounded: past a dozen names the list is longer than the meeting description and tells a
    reader less than a count does. A large meeting is an announcement, and the useful fact
    about it is how many are coming.
    """
    if not attendees:
        return []
    lines = []
    for label, wanted in (("Required", True), ("Optional", False)):
        people = [(name, answer) for name, required, answer in attendees if required is wanted]
        if not people:
            continue
        shown = ", ".join(
            f"{escape_html(_short_name(name))} ({escape_html(answer)})" if answer
            else escape_html(_short_name(name))
            for name, answer in people[:ATTENDEES_SHOWN]
        )
        rest = len(people) - ATTENDEES_SHOWN
        lines.append(f"👥 {label}: {shown}" + (f" and {rest} more" if rest > 0 else ""))
    return lines


# --- Reading a command's argument ------------------------------------------------------------


def _open_from(message_id: int, back_to: str) -> str:
    """What an entry's button carries: the message, and where the reader was when they tapped.

    Include the back button cursor only if the complete payload fits in 64 bytes.
    """
    carried = f"{OPEN_MESSAGE}:{message_id}|{back_to}"
    if back_to and len(carried.encode("utf-8")) <= CALLBACK_DATA_LIMIT:
        return carried
    return f"{OPEN_MESSAGE}:{message_id}"


def _back_button(back_to: str) -> list:
    """The way back to the listing, as a button attached under the message."""
    if not back_to:
        return []
    return [[{"text": "‹ Back to list", "callback_data": f"{GO_BACK}:{back_to}"}]]


def _cursor_of(carried: str) -> tuple[tuple[str, int] | None, int]:
    """Where a page button points, and how many entries came before it.

    `2026-09-11T12:24:33+00:00:1096:10` — the arrival time, the id, and the running count.
    The count rides along because the numbering has to continue across pages and there is
    nothing else to derive it from: this listing is paged by a cursor, and a cursor says
    where you are but not how far you have come.

    Split from the right twice, because the arrival time holds colons of its own.
    """
    if not carried:
        return None, 0
    rest, _, shown = carried.rpartition(":")
    moment, _, identifier = rest.rpartition(":")
    if not (identifier.isdigit() and shown.isdigit()):
        return None, 0
    return (moment, int(identifier)), int(shown)


def _next_cursor(rows: list, size: int, already_shown: int) -> str:
    """What the button after this page carries, or nothing when the page is the last."""
    if len(rows) <= size:
        return ""
    last = rows[size - 1]
    return f"{MAIL_PAGE}:{last['received_time']}:{last['id']}:{already_shown + size}"


#: What a filename may not carry. Everything else survives, including Unicode letters.
_UNSAFE_IN_FILENAME = re.compile(r"[^\w \-.,()№]+", re.UNICODE)


def _message_filename(row) -> str:
    """A subject that a file system and a reader both accept."""
    safe = _UNSAFE_IN_FILENAME.sub("_", row["subject"] or "message")
    return f"{shorten(safe, 60).rstrip('…') or 'message'}.md"


def _subject_of(subject: str, matters: bool) -> str:
    """A meeting's subject as a listing shows it, highlighted when it is one that matters.

    `<code>` on every subject, whether it matters or not: Telegram copies a code span when it
    is tapped, and a meeting's subject is most often wanted somewhere else.

    A meeting called by someone on the important list gets `❗` and `<mark>` as well — the
    glyph so a day already on the screen needs no second look, the highlight so it is found
    while scrolling rather than read for. Both, because the glyph alone is easy to miss in a
    column of them and a highlight alone says "notable" without saying why.
    """
    written = f"<code>{escape_html(subject or 'no subject')}</code>"
    return f"❗ <mark>{written}</mark>" if matters else written

def _thinking(said: str) -> str:
    """A note about what is happening, shown only while it is still happening.

    Telegram draws it apart from the answer and drops it when the draft settles, so it can
    say what a finished message has no business saying.
    """
    return f"<tg-thinking>{escape_html(said)}</tg-thinking>"


def _why_unreadable(error: Exception) -> str:
    """Why the calendar could not be read, in words worth putting in front of a reader.

    Two answers and no more, because the reader has one decision to make and these are the
    two halves of it: the server is not there, so wait; or the server is there and would not
    answer for this, so asking again will not help either. exchangelib's own text says
    neither — it is English, three exceptions deep, and names the HTTPS connection object it
    happened to be holding. It goes to the log, where the operator can read it.
    """
    if SERVER_UNREACHABLE.search(str(error)):
        return "Exchange is unreachable. Try again later."
    return "Exchange refused the request. Check sync.log."
