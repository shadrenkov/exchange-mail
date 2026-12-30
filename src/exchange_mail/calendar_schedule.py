"""THE SCENARIO: what a day is, what counts as the same meeting, and what gets hashed.

Exchange decides what is in the calendar. This module decides nothing about calendars and
everything about presentation: where a day begins in the configured zone, which copy of a
meeting held in two mailboxes survives, and which fields a day's hash covers.

`ews` fetches and knows nothing of days or duplicates. Nothing here computes recurrence,
expands a series or applies an exception — that is the whole reason the range query is asked
in the first place (Constitution XIII, FR-001).
"""

import dataclasses
import hashlib
import json
import logging
import threading
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from . import config, ews, invitation_text, meeting_links, message_filters

log = logging.getLogger("exchange_mail")

#: The longest range one request may cover. A month answers the questions an agent actually
#: asks — today, this week, the rest of the month — while bounding one Exchange query and
#: one answer. A longer range is refused rather than shortened: a shortened date range
#: answers a different question from the one asked (research D7).
MAX_RANGE_DAYS = 31

#: The days kept ready to be read without waiting for Exchange: today and tomorrow. Those
#: are the two a reader asks for — what is on now, and what the evening's question is about
#: — and one range query covers both, so the second costs nothing beyond the first. A day
#: further out is still answered, at the full price of a range query.
DAYS_KEPT_WARM = 2


#: What the server answers for a meeting the owner called themselves. It never says
#: `Accept` for one: an organiser does not invite themselves.
ORGANIZER_RESPONSE = "Organizer"

#: Tentative and unanswered invitations do not count as confirmed.
ACCEPTED_RESPONSES = frozenset({ORGANIZER_RESPONSE, "Accept"})

#: The «Show As» that means the owner put a meeting in their calendar without giving the
#: time to it: a placeholder, a reminder, somebody else's deadline. One value and not a set,
#: because the other five all do take the time — `Busy` and `Tentative` obviously, and
#: `OOF`, `WorkingElsewhere` and `NoData` are statements about the owner's day rather than
#: an invitation to ignore it.
FREE_TIME_STATUS = "Free"


class CalendarUnreachable(RuntimeError):
    """No configured mailbox could answer for an event. The message says what each said."""


class RangeTooLong(ValueError):
    """The requested range exceeds MAX_RANGE_DAYS. The message names the limit."""


@dataclasses.dataclass(frozen=True)
class ScheduleEvent:
    """One occurrence as Exchange reports it, and what can be read off it without asking again.

    It was compact by design — no body, no attachments — and it still carries no attachments
    and no HTML. `description` is the one thing that grew: the organiser's own words, plain
    and capped, because a reader drawing a meeting for a person needs what the meeting is
    about and a second request per meeting is the thing being avoided.
    """

    event_id: str
    start: datetime
    end: datetime
    is_all_day: bool
    subject: str
    organizer_name: str
    organizer_address: str
    mailbox: str
    #: The UID every occurrence of one series shares, or "" for a meeting that happens
    #: once. Not part of `identity`: two mailboxes' copies of one meeting share it, and so
    #: do the fifty occurrences that are genuinely different meetings.
    series_id: str = ""
    #: Whether the owner said they would be at this meeting — see `ACCEPTED_RESPONSES`.
    is_accepted: bool = False
    #: Whether the owner called this meeting themselves.
    is_organizer: bool = False
    #: Whether the meeting is marked «Show As: Free» — in the owner's calendar, but not
    #: taking the time. A reader showing what the owner is committed to can set these
    #: aside; whether it does is its own decision.
    is_free: bool = False
    #: Everyone on the invitation as (name, address), the required before the optional. The
    #: owner and the organiser are in it like anybody else: leaving them out needs the
    #: configuration, so it is done where there is one — see `mcp_server`.
    attendees: tuple[tuple[str, str], ...] = ()
    #: The invitation text with conferencing instructions removed.
    description: str = ""
    #: Whether the organiser called this meeting off. It is still in the day: a cancelled
    #: meeting stays in the calendar until its owner removes it, and a day reports what the
    #: calendar holds. Who may show one is decided by whoever is being answered — see
    #: `mcp_server`, where the menu bar's day leaves them out and `get_schedule` does not.
    is_cancelled: bool = False
    #: Where to join this meeting online, or "" — see `meeting_links`. Worked out here and
    #: kept, so that the invitation's text can be dropped: a day holds what it is asked for
    #: and no bodies, which is the one promise this shape makes.
    join_url: str = ""

    @property
    def identity(self) -> tuple:
        """What makes this the same meeting as a copy of it in another mailbox.

        Not the identifier, which differs between copies by definition. The organiser is in
        the key so that two genuinely different meetings sharing a time and a title are not
        merged into one (FR-037b, research D6).
        """
        return (self.start, self.end, self.is_all_day, self.subject, self.organizer_address)


@dataclasses.dataclass(frozen=True)
class DaySchedule:
    """One calendar day as last read from Exchange."""

    date: date
    events: tuple[ScheduleEvent, ...]
    schedule_hash: str
    #: When the range query that produced this day was sent, in UTC. The moment it was
    #: sent and not the moment it came back: a query takes up to fifteen seconds, and a
    #: meeting made while it was in flight may or may not be in the answer. Taking the
    #: earlier of the two cannot claim a freshness the day does not have.
    #:
    #: This is the floor of what `ScheduleReader.synced_at` reports, not the whole of it:
    #: a day stays correct for as long as the calendar is confirmed unchanged.
    fetched_at: datetime


def day_bounds(day: date, calendar_zone: ZoneInfo) -> tuple[datetime, datetime]:
    """Midnight to midnight in the configured zone (FR-004, FR-005).

    Built from local midnight rather than by adding 24 hours, so a day on which the clocks
    change is still that whole day and no more.
    """
    start = datetime.combine(day, time.min, tzinfo=calendar_zone)
    end = datetime.combine(day + timedelta(days=1), time.min, tzinfo=calendar_zone)
    return start, end


def days_in(from_date: date, to_date: date) -> list[date]:
    """Every day in the inclusive range, or RangeTooLong if there are too many."""
    if to_date < from_date:
        return []
    span = (to_date - from_date).days + 1
    if span > MAX_RANGE_DAYS:
        raise RangeTooLong(
            f"a schedule request covers at most {MAX_RANGE_DAYS} days; {span} were asked for"
        )
    return [from_date + timedelta(days=offset) for offset in range(span)]


def as_schedule_event(event: ews.CalendarEventSummary, mailbox: str) -> ScheduleEvent:
    """One event from the protocol boundary, as the agent will see it.

    This is where the invitation's HTML ends. Two things are read out of it here — where to
    join, and what the organiser wrote — and the markup, the appended block of SIP addresses
    and conference numbers, and anything past the cap go no further. So a day costs what a
    day is worth however long the invitations behind it were, and nothing downstream has to
    parse HTML or decide what part of an invitation is machinery.
    """
    return ScheduleEvent(
        event_id=event.event_id,
        start=event.start,
        end=event.end,
        is_all_day=event.is_all_day,
        subject=event.subject,
        organizer_name=event.organizer_name,
        organizer_address=event.organizer_address,
        mailbox=mailbox,
        series_id=event.series_id,
        attendees=event.attendees,
        description=invitation_text.description_of(event.invitation_text),
        is_accepted=event.own_response in ACCEPTED_RESPONSES,
        is_organizer=event.own_response == ORGANIZER_RESPONSE,
        is_free=event.free_busy_status == FREE_TIME_STATUS,
        is_cancelled=event.is_cancelled,
        join_url=meeting_links.join_url(event.location, event.invitation_text),
    )


def called_by_someone_important(event: ScheduleEvent, important_organizers) -> bool:
    """Whether this meeting was called by one of the people worth being told about.

    Use the same substring matching as the sender filters on incoming mail.
    """
    return message_filters.occurs_in(event.organizer_name, important_organizers)


def deduplicate(events: list[ScheduleEvent], mailbox_order: list[str]) -> list[ScheduleEvent]:
    """One meeting held in several mailboxes appears once (FR-037b).

    The surviving copy comes from the mailbox listed earliest in the configuration. The
    choice must be fixed rather than arbitrary: were it arbitrary, the surviving identifier
    could differ between fetches and move the day's hash while the schedule stood still,
    which is exactly the re-reading the hash exists to prevent (FR-037c).

    Two fields do not come from the surviving copy alone. All the configured mailboxes are
    one person's, so accepting a meeting in any of them is that person saying they will be
    there, and calling it from any of them is that person having called it — while the copy
    that survives is chosen by the configuration, not by where they answered or wrote from.
    So `is_accepted` and `is_organizer` are carried over from whichever copy has them, and
    everything else stays as the surviving mailbox recorded it.
    """
    rank = {mailbox: position for position, mailbox in enumerate(mailbox_order)}
    accepted = {event.identity for event in events if event.is_accepted}
    organized = {event.identity for event in events if event.is_organizer}
    best: dict[tuple, ScheduleEvent] = {}
    for event in events:
        held = best.get(event.identity)
        if held is None or rank.get(event.mailbox, len(rank)) < rank.get(held.mailbox, len(rank)):
            best[event.identity] = event
    return [
        dataclasses.replace(
            event,
            is_accepted=event.is_accepted or event.identity in accepted,
            is_organizer=event.is_organizer or event.identity in organized,
        )
        for event in best.values()
    ]


def in_order(events: list[ScheduleEvent]) -> tuple[ScheduleEvent, ...]:
    """A stable order: by start, then by identifier to break a tie."""
    return tuple(sorted(events, key=lambda event: (event.start, event.event_id)))


def schedule_hash(events: tuple[ScheduleEvent, ...]) -> str:
    """A day's hash, over every field of every event in it.

    Every field, so a meeting whose time or subject changed is noticed although its
    identifier did not (FR-011) — `series_id` and `join_url` included, although
    `get_schedule` does not render those. "Every field" is a rule that can be kept; "the
    fields one caller happens to render" is one that goes wrong the first time a caller
    renders one more, and goes wrong silently, as a day that never reports a change.

    Nothing volatile is included: no change key, no fetch time, and not the order Exchange
    happened to return, which `in_order` has already settled (FR-012).
    """
    rendering = [
        {
            "event_id": event.event_id,
            "start": event.start.isoformat(),
            "end": event.end.isoformat(),
            "is_all_day": event.is_all_day,
            "subject": event.subject,
            "organizer_name": event.organizer_name,
            "organizer_address": event.organizer_address,
            "mailbox": event.mailbox,
            "series_id": event.series_id,
            "attendees": [list(person) for person in event.attendees],
            "description": event.description,
            "is_accepted": event.is_accepted,
            "is_organizer": event.is_organizer,
            "is_free": event.is_free,
            "is_cancelled": event.is_cancelled,
            "join_url": event.join_url,
        }
        for event in events
    ]
    canonical = json.dumps(rendering, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


def split_by_day(
    events: list[ScheduleEvent],
    days: list[date],
    calendar_zone: ZoneInfo,
    fetched_at: datetime,
) -> dict[date, DaySchedule]:
    """Lay a range's events out by day, an event overlapping a day appearing in that day.

    So a meeting starting before midnight and ending after it appears in both, with its true
    start and end rather than a piece of itself (FR-006).
    """
    schedules = {}
    for day in days:
        start, end = day_bounds(day, calendar_zone)
        on_this_day = in_order(
            [event for event in events if event.start < end and event.end > start]
        )
        schedules[day] = DaySchedule(
            date=day, events=on_this_day, schedule_hash=schedule_hash(on_this_day),
            fetched_at=fetched_at,
        )
    return schedules


def read_schedule(
    from_date: date,
    to_date: date,
    settings: config.Settings,
    accounts: dict[str, object],
) -> dict[date, DaySchedule]:
    """The range, read from Exchange and laid out by day.

    One query per mailbox covers the whole range rather than one per day (FR-018): a week
    asked for is a week fetched, however many days of it the agent still needs.
    """
    days = days_in(from_date, to_date)
    if not days:
        return {}

    # Before the first query, not after the last: see `DaySchedule.fetched_at`. Whole
    # seconds, like every other moment this service hands over — a reader parsing strict
    # ISO 8601 need not accept a fraction, and dropping one rounds towards the past.
    fetched_at = datetime.now(timezone.utc).replace(microsecond=0)
    calendar_zone = settings.calendar_zone
    range_start, _ = day_bounds(days[0], calendar_zone)
    _, range_end = day_bounds(days[-1], calendar_zone)

    collected = []
    for mailbox in settings.mailboxes:
        account = accounts[mailbox.address]
        for event in ews.calendar_events(account, range_start, range_end, calendar_zone):
            collected.append(as_schedule_event(event, mailbox.address))

    mailbox_order = [mailbox.address for mailbox in settings.mailboxes]
    return split_by_day(deduplicate(collected, mailbox_order), days, calendar_zone, fetched_at)


class ScheduleReader:
    """The serving side's way to Exchange.

    Open one account per mailbox on demand. The collector uses separate accounts.
    """

    def __init__(self, settings: config.Settings):
        self.settings = settings
        self._accounts: dict[str, object] = {}
        self._cached: dict[date, DaySchedule] = {}
        #: Per mailbox, when the collector last managed to ask Exchange whether its
        #: calendar had changed. Written by the collector's thread, read by whoever is
        #: answering a request, and deliberately outside `_lock`: writing one key and
        #: reading another are each atomic, and a reader that catches a half-updated
        #: picture gets the older moment, which understates freshness rather than
        #: overstating it. Taking the lock would make rendering a timestamp wait out a
        #: fifteen-second range query.
        self._checked: dict[str, datetime] = {}
        self._lock = threading.Lock()

    def read(self, from_date: date, to_date: date) -> dict[date, DaySchedule]:
        """The range, from the cache where it can be and from Exchange where it cannot.

        The lock covers the whole read, which is what makes two requests for one uncached
        day cost one query rather than two: the second waits and finds the cache already
        filled (FR-025, research D3).

        The range is checked here, at the way in, rather than only deep inside the read
        where a caller could reach past it (FR-020).
        """
        days = days_in(from_date, to_date)
        if not days:
            return {}

        with self._lock:
            missing = [day for day in days if day not in self._cached]
            if missing:
                # One query covers the gap from the earliest missing day to the latest,
                # rather than one per day (FR-018). Days already cached inside that span
                # are refreshed too, which costs nothing extra and cannot be stale.
                fetched = read_schedule(
                    missing[0], missing[-1], self.settings, self._connected()
                )
                self._cached.update(fetched)
            return {day: self._cached[day] for day in days}

    def event(self, event_id: str):
        """One event, read from Exchange. None if no mailbox could produce it.

        Every mailbox is tried, because a schedule merges them and the identifier does not
        say which one it came from once the agent has it back.

        A mailbox that refuses is not a failure — it is an answer of "not mine". Asking one
        account for another's item returns "Access is denied", which is what happens on
        every request whenever more than one mailbox is configured, so treating the first
        refusal as fatal made events from every mailbox but the first unopenable. Only when
        no mailbox produces it is the last refusal worth raising.
        """
        asked, refusals = 0, []
        with self._lock:
            for address, account in self._connected().items():
                asked += 1
                try:
                    detail = ews.fetch_calendar_event(account, event_id)
                except Exception as refusal:  # noqa: BLE001 — the next mailbox may hold it
                    refusals.append(f"{address}: {refusal}")
                    continue
                if detail is not None:
                    return detail
        # Counted against what was actually asked, not against what is connected: those
        # differ, and the difference is exactly where a wrong answer would hide.
        if asked and len(refusals) == asked:
            raise CalendarUnreachable("; ".join(refusals))
        return None

    def calendar_checked(self, mailbox_address: str) -> None:
        """Exchange answered, just now, whether this mailbox's calendar had changed.

        Called by the collector for every successful check — not only for a quiet one.
        A check that reported a change discards the cache, so any day still cached was
        read after it, and `synced_at` takes the later of the two moments anyway.

        What this records is the thing a cached day cannot know by itself: that somebody
        asked, and that the answer arrived. A check that fails records nothing, which is
        the whole point — it is how a reader sees that Exchange has gone quiet.
        """
        self._checked[mailbox_address] = datetime.now(timezone.utc).replace(microsecond=0)

    def synced_at(self, day: DaySchedule) -> datetime:
        """The last moment this day is known to have matched Exchange.

        Either the day was read then, or every mailbox was asked then and none of them had
        changed. A day read an hour ago and confirmed unchanged a minute ago is a minute
        old; a day read a minute ago is a minute old even if nothing has confirmed it since.

        With several mailboxes it is the one that was asked longest ago that counts: a day
        is built from all of them, so it is only as current as the most stale. A mailbox
        that has never answered at all leaves the day on its own reading — the moment it
        was read is a fact about every mailbox, since reading asks all of them.
        """
        confirmed = self._confirmed_everywhere()
        return day.fetched_at if confirmed is None else max(day.fetched_at, confirmed)

    def _confirmed_everywhere(self) -> datetime | None:
        """When the laggiest mailbox was last asked, or None if one has never answered."""
        checks = [self._checked.get(mailbox.address) for mailbox in self.settings.mailboxes]
        return min(checks) if checks and all(checks) else None

    def warm_up(self) -> None:
        """Read today and tomorrow now, so that whoever asks next does not wait 15 seconds.

        Called once per collection pass, from the collector's thread. It keeps no schedule
        of its own and no flag: a cached day costs nothing to ask for, so this reaches
        Exchange exactly when the cache does not hold those two days — after a change
        discarded them, after a restart, and after midnight, when today is a day nobody has
        asked for yet. One rule covers all three, and none of them is a special case.

        Deliberately not called from `forget_everything`: discarding is what noticing a
        change does, and it must stay as cheap and as certain as it is now (FR-028). This
        is a second thing that happens afterwards, in a thread that is allowed to wait.
        """
        today = datetime.now(self.settings.calendar_zone).date()
        wanted = days_in(today, today + timedelta(days=DAYS_KEPT_WARM - 1))
        missing = [day for day in wanted if day not in self._cached]
        if not missing:
            return
        log.info("warming the schedule: %s", ", ".join(day.isoformat() for day in missing))
        self.read(wanted[0], wanted[-1])

    def forget_everything(self) -> None:
        """Discard every cached day, because the calendar reported a change.

        Which days it touched is not worked out; that is DR-003. Nothing is fetched here —
        Exchange is asked only when an agent next asks for a day (FR-028, FR-029).
        """
        with self._lock:
            if self._cached:
                log.info("calendar changed: discarding %d cached day(s)", len(self._cached))
            self._cached.clear()

    @property
    def cached_days(self) -> int:
        """How many days are held. For the log and for tests, not for the agent."""
        return len(self._cached)

    def _connected(self) -> dict[str, object]:
        for mailbox in self.settings.mailboxes:
            if mailbox.address not in self._accounts:
                log.info("opening a calendar session for %s", mailbox.address)
                self._accounts[mailbox.address] = ews.connect(mailbox)
        return self._accounts
