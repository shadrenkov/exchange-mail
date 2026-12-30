"""THE SCENARIO: the same mailbox over plain HTTP, for readers that are not agents.

Every capability the MCP tools offer, as ordinary URLs on the same port and behind the same
secret. The readers are programs on this machine that have no MCP client and no need of one:
the menu bar that reminds the owner of meetings, a script, something somebody writes in an
afternoon.

THIS FILE DECIDES THE SHAPE OF THE API AND NOTHING ELSE. Every answer is produced by the MCP
tool of the same capability, called through the SDK's own `call_tool` — so there is one
implementation of "what a message is", one set of limits, and no second description of any
mail shape to keep in step. What is decided here is the URL, which HTTP status an outcome
deserves, and that one identifier answers with one object instead of a list of one.

Two conventions, deliberately:

  MAIL AND SEARCH answer with exactly what the MCP tool returns, field for field. An empty
  string and a zero mean what they mean there. Describing those shapes a second way, in
  nicer JSON, would mean maintaining the difference forever.

  THE CALENDAR answers with its own richer shape — `is_important`, `join_url`, who else is
  coming — because the thing that reads it needs that and an agent does not. Absent values
  are `null` there. It also leaves out meetings the organiser called off, which
  `get_schedule` keeps: a reader that reminds somebody of commitments must not be told
  about meetings that are not happening.

Failure is reported by the status code, not by a field a caller has to remember to read:
a thing that does not exist is `404`, a request that could not be understood is `400`, a
mailbox that could not be reached is `503`. The body of every refusal is `{"error": ...}`.
"""

import functools
import json
import logging
from datetime import date, datetime

from mcp.server.mcpserver.exceptions import ToolError
from starlette.concurrency import run_in_threadpool
from starlette.responses import FileResponse, JSONResponse, Response

from . import calendar_schedule, config, store

log = logging.getLogger("exchange_mail")

#: What a write's own account of itself means in HTTP. The outcome object is returned
#: whatever the code, because it says more than a code can: which rule refused a reply, or
#: what Exchange answered. `unknown` is the one that matters — the reply may have been sent,
#: so it is reported as a failure of this service and never as something to try again.
OUTCOME_CODES = {
    "ok": 200,
    "sent": 200,
    "not_found": 404,
    "refused": 403,
    "failed": 502,
    "unknown": 502,
}

#: How a tool wraps an answer that is not a single object of its own. The SDK puts a plain
#: `list[...]` return under this key; a dataclass return keeps its own fields. No result
#: class in `mcp_server` has a lone field of this name, so the two are never confused.
WRAPPED_IN = "result"


class CannotBeUnderstood(Exception):
    """The request cannot be read. Its message is written for whoever sent it."""


class CalendarOutOfReach(Exception):
    """No mailbox could answer for the calendar. What the server said is on `__cause__`."""


def register(server, message_store: store.MessageStore, settings: config.Settings,
             schedule_reader: calendar_schedule.ScheduleReader, secret: str) -> None:
    """Put every route on the server. Called once, where the MCP server is built.

    The routes close over the same store, settings and calendar reader the tools do, so
    nothing here opens anything of its own.
    """
    route = _routing(server, secret)

    # --- Mail -----------------------------------------------------------------------

    @route("messages")
    async def messages(request) -> Response:
        """What arrived, oldest first. `after_message_id` is how a caller pages."""
        return JSONResponse(await _tool(server, "list_messages", _asked_for(
            request, "after_message_id", "received_after", "received_before", "limit")))

    @route("messages/search")
    async def search_messages(request) -> Response:
        """Messages by words or by meaning, one result per conversation."""
        return JSONResponse(await _tool(server, "search_messages", _asked_for(
            request, "query", "sender", "subject", "received_after", "received_before",
            "limit")))

    @route("messages/{message_id:int}")
    async def message(request) -> Response:
        """One message as its sender wrote it, without the thread quoted below it."""
        return _one_entry(await _tool(server, "get_messages", {
            "message_ids": [request.path_params["message_id"]]}))

    @route("messages/{message_id:int}/full")
    async def message_in_full(request) -> Response:
        """The whole message, quotations included."""
        return _one_entry(await _tool(server, "get_messages_full", {
            "message_ids": [request.path_params["message_id"]]}))

    @route("messages/{message_id:int}/flag", methods=["POST"])
    async def flag(request) -> Response:
        """Raise or clear Outlook's follow-up flag on the message, on Exchange."""
        flagged = await _body_value(request, "flagged", bool)
        outcome = _the_one(await _tool(server, "set_message_flags", {
            "message_ids": [request.path_params["message_id"]], "flagged": flagged}))
        return JSONResponse(outcome, status_code=OUTCOME_CODES[outcome["status"]])

    # --- Attachments ----------------------------------------------------------------

    @route("attachments/search")
    async def search_attachments(request) -> Response:
        """Files by their text or their names, one entry per file however many carried it."""
        return JSONResponse(await _tool(
            server, "search_attachments", _asked_for(request, "query", "filename", "limit")))

    @route("attachments/{attachment_id:int}")
    async def download_attachment(request) -> Response:
        """Hand over the file itself.

        Every refusal here is a bare 404 — an unknown identifier and a file missing from
        disk answer alike, as they did before this route had company. A distinct answer
        would confirm that the path exists, which is the one thing the secret is for.

        This is also the whole of what `get_attachment_links` is for over MCP: a tool
        cannot carry bytes, so it hands out this URL. A caller holding the URL needs no
        tool to tell it the URL.
        """
        row = message_store.get_attachment(request.path_params["attachment_id"])
        if row is None:
            return Response(status_code=404)

        path = message_store.attachments_root / row["relative_path"]
        if not path.is_file():
            # The database and the attachment store have disagreed. Not the caller's
            # problem, but very much the operator's.
            log.error("attachment %s missing from disk: %s", row["attachment_id"], path)
            return Response(status_code=404)

        return FileResponse(path, media_type=row["content_type"], filename=path.name)

    @route("attachments/{attachment_id:int}/markdown")
    async def attachment_markdown(request) -> Response:
        """An attached document as text. `markdown_state` says why there is none."""
        return _one_entry(await _tool(server, "get_attachments_markdown", {
            "attachment_ids": [request.path_params["attachment_id"]]}))

    # --- The calendar ---------------------------------------------------------------

    @route("schedule")
    async def day(request) -> Response:
        """One day. Without `date`, today where the calendar is kept."""
        asked = request.query_params.get("date", "")
        try:
            when = date.fromisoformat(asked) if asked else _today_in(settings)
        except ValueError:
            raise CannotBeUnderstood(f"date is written YYYY-MM-DD; got {asked!r}") from None
        return JSONResponse(await _one_day(schedule_reader, settings, when))

    @route("schedule/days")
    async def days(request) -> Response:
        """A stretch of days, at most `MAX_RANGE_DAYS` of them, each shaped as one day is."""
        from_date = _asked_date(request, "from_date", required=True)
        to_date = _asked_date(request, "to_date") or from_date
        if to_date < from_date:
            raise CannotBeUnderstood(f"to_date {to_date} is before from_date {from_date}")

        # Refused rather than shortened, and refused here rather than deep inside the read:
        # a shortened range answers a different question from the one that was asked.
        wanted = calendar_schedule.days_in(from_date, to_date)
        schedules = await _read_calendar(schedule_reader.read, from_date, to_date)
        return JSONResponse({"days": [
            _day_document(schedule_reader, schedules[when], settings) for when in wanted
        ]})

    @route("schedule/events/{event_id:path}")
    async def event(request) -> Response:
        """One meeting in full: what it says, and every file on it by name.

        Read from Exchange, never from the store — the calendar is not collected. An
        occurrence of a repeating meeting can only be opened this way.

        The identifier takes the rest of the path, because an Exchange handle is base64 and
        contains slashes. A percent-encoded `%2F` is decoded before anything is routed, so
        an ordinary segment would simply not match and the caller would be told the route
        does not exist — which was measured, against a real handle, before this said
        `:path`.
        """
        event_id = request.path_params["event_id"]
        detail = await _read_calendar(schedule_reader.event, event_id)
        if detail is None:
            return JSONResponse({"error": "no such event"}, status_code=404)
        return JSONResponse(_meeting(detail, settings))

    # --- Sending, only when sending is switched on ----------------------------------

    if settings.reply_from_mcp:
        @route("messages/{message_id:int}/reply", methods=["POST"])
        async def reply(request) -> Response:
            """Send a reply-all to the message, from the mailbox it arrived in.

            THIS SENDS REAL MAIL THAT CANNOT BE RECALLED. The route exists only while
            `reply_from_mcp` is true — the same switch that lets an agent send — and is
            absent, as a 404, otherwise.

            A `status` of `unknown` means the reply may have been sent. It is answered 502
            and must never be retried; look in Sent Items.
            """
            text = await _body_value(request, "text", str)
            outcome = await _tool(server, "reply_all", {
                "message_id": request.path_params["message_id"], "text": text})
            return JSONResponse(outcome, status_code=OUTCOME_CODES[outcome["status"]])


# --- Answering ----------------------------------------------------------------------


def _routing(server, secret: str):
    """Check the shared secret before reading any data and return refusals as JSON."""
    def decorate(path: str, methods=("GET",)):
        def register_one(handler):
            @server.custom_route("/{secret_from_url}/" + path, methods=list(methods))
            @functools.wraps(handler)
            async def answering(request) -> Response:
                if request.path_params["secret_from_url"] != secret:
                    return Response(status_code=404)
                return await _refusals_as_json(handler, request)
            return answering
        return register_one
    return decorate


async def _refusals_as_json(handler, request) -> Response:
    """Whatever the route raises, as the answer its caller gets.

    `ToolError` is how the SDK reports an argument a tool would not accept — a query
    string that is not a number, a missing value — so it is the caller's mistake and
    carries the detail with it. `RangeTooLong` is the calendar refusing a span. Both are
    400: the request was understood well enough to be judged, and judged wrong.
    """
    try:
        return await handler(request)
    except (CannotBeUnderstood, ToolError, calendar_schedule.RangeTooLong) as refusal:
        return JSONResponse({"error": str(refusal)}, status_code=400)
    except CalendarOutOfReach as failure:
        # Refused rather than answered empty. An empty day is an answer: it says the
        # calendar is clear, and something that reminds the owner of meetings would
        # faithfully report a free afternoon that is not free.
        log.warning("could not read the calendar for the API: %s", failure.__cause__)
        return JSONResponse({"error": f"could not read the calendar: {failure.__cause__}"},
                            status_code=503)


async def _read_calendar(reader, *asked):
    """Ask Exchange, off the event loop, and name a failure for what it is.

    In a worker thread because a range query waits on Exchange for as long as fifteen
    seconds, and waiting that long on the event loop would stop every other request on
    this port — the MCP protocol's included.
    """
    try:
        return await run_in_threadpool(reader, *asked)
    except calendar_schedule.RangeTooLong:
        raise
    except Exception as failure:  # noqa: BLE001 — anything the server or the network does
        raise CalendarOutOfReach from failure


async def _tool(server, name: str, arguments: dict) -> dict:
    """The answer of the MCP tool of that name, as JSON.

    The one place the two surfaces meet. `call_tool` validates the arguments against the
    tool's own schema — which is why a query string may be handed over as the string it
    arrived as — runs the tool off the event loop, and gives back the same JSON an agent
    would have received. The wrapper the SDK puts around a bare list is taken off here, so
    a route reads as one answer rather than as a protocol detail.
    """
    answered = await server.call_tool(name, arguments)
    payload = answered.structured_content
    if isinstance(payload, dict) and list(payload) == [WRAPPED_IN]:
        return payload[WRAPPED_IN]
    return payload


def _the_one(answered):
    """The single entry a batch tool returns for a question about one identifier."""
    return answered[0]


def _one_entry(answered) -> Response:
    """One identifier's entry, or a 404 saying what the tool said about it.

    A batch tool reports a thing it does not have as an `error` on that entry, because an
    agent asking for twenty messages must still get the other nineteen. A caller asking
    for one thing by its URL is asking a different question, and the answer to it is a
    status code.
    """
    entry = _the_one(answered)
    if entry.get("error"):
        return JSONResponse({"error": entry["error"]}, status_code=404)
    return JSONResponse(entry)


def _asked_for(request, *names: str) -> dict:
    """The query parameters that were actually given, under the tool's own names.

    A parameter nobody passed is left out rather than passed as empty, so the tool's own
    default applies — which is where every default in this API comes from.

    The values go over as the strings they arrived as. The tool's schema says what each one
    is, and the SDK reads `"50"` as a number and `"2026-10-01T09:00:00+03:00"` as a moment,
    refusing what it cannot read. Converting them here would be a second opinion about
    types the tools already hold.
    """
    return {name: request.query_params[name] for name in names if name in request.query_params}


def _asked_date(request, name: str, required: bool = False) -> date | None:
    """One date from the query string, as a date."""
    asked = request.query_params.get(name, "")
    if not asked:
        if required:
            raise CannotBeUnderstood(f"{name} is required, written YYYY-MM-DD")
        return None
    try:
        return date.fromisoformat(asked)
    except ValueError:
        raise CannotBeUnderstood(f"{name} is written YYYY-MM-DD; got {asked!r}") from None


async def _body_value(request, name: str, kind):
    """One value from a JSON body, or a refusal naming what was expected.

    Checked here rather than left to the tool because a body is not a query string: the
    types are already native, so a `"yes"` where a `true` belongs is a mistake this layer
    can name precisely.
    """
    try:
        body = await request.json()
    except (json.JSONDecodeError, UnicodeDecodeError, ValueError):
        raise CannotBeUnderstood("the body must be a JSON object") from None
    if not isinstance(body, dict) or name not in body:
        raise CannotBeUnderstood(f"the body must be a JSON object with {name!r} in it")
    value = body[name]
    if not isinstance(value, kind) or isinstance(value, bool) is not (kind is bool):
        raise CannotBeUnderstood(f"{name} must be {kind.__name__}, not {type(value).__name__}")
    return value


# --- The calendar's own shape -------------------------------------------------------


async def _one_day(schedule_reader, settings: config.Settings, when: date) -> dict:
    """One day, as every calendar answer here renders a day."""
    schedules = await _read_calendar(schedule_reader.read, when, when)
    return _day_document(schedule_reader, schedules[when], settings)


def _day_document(schedule_reader, schedule, settings: config.Settings) -> dict:
    """One day as both calendar routes answer with it, identical by construction.

    `synced_at` is the day's own answer to "how do I know this is still true": the last
    moment it is known to have matched Exchange — see `ScheduleReader.synced_at`. It is
    here rather than beside the events because it is a fact about the whole day, and it is
    on every day of a range because the days of a range are not all equally fresh.

    A reader that shows a day to somebody needs it. A day comes from a cache that is
    discarded when the calendar changes — and a calendar that cannot be reached cannot
    report a change, so an unreachable Exchange looks exactly like a quiet one. This field
    is the difference: it stops moving.
    """
    # Whole seconds, in the zone the calendar is kept in — the shape `start` and `end`
    # already have. The promise is made here, where the document is written, rather than
    # trusted to every moment that might end up in it: a reader is entitled to a strict
    # ISO 8601 parser, and a fraction of a second would fail the whole day for nothing.
    return {
        "date": schedule.date.isoformat(),
        "synced_at": schedule_reader.synced_at(schedule)
        .astimezone(settings.calendar_zone)
        .replace(microsecond=0)
        .isoformat(),
        "events": _day_events(schedule, settings),
    }


def _day_events(schedule, settings: config.Settings) -> list:
    """A day's meetings, without the ones that are not happening."""
    return [
        _day_event(event, settings)
        for event in schedule.events
        # A meeting the organiser called off is not a commitment, and this day is read by
        # things that show commitments. It stays in `get_schedule`, where a day is what the
        # calendar holds and an agent asked what became of a meeting has to find it.
        if not event.is_cancelled
    ]


def _day_event(event: calendar_schedule.ScheduleEvent, settings: config.Settings) -> dict:
    """One meeting as a day lists it.

    A plain dict rather than a dataclass: this is one JSON document promised to its
    readers, not a tool whose schema an SDK derives from annotations.

    `series_id`, `description` and `join_url` are null rather than empty when the meeting
    has none. A reader dismisses a whole series by its `series_id`, and `""` is an
    identifier every meeting without a series would share — dismissing one would dismiss
    all of them.
    """
    return {
        "event_id": event.event_id,
        "series_id": event.series_id or None,
        "subject": event.subject,
        "start": event.start.astimezone(settings.calendar_zone).isoformat(),
        "end": event.end.astimezone(settings.calendar_zone).isoformat(),
        "is_all_day": event.is_all_day,
        "organizer_name": event.organizer_name,
        "organizer_address": event.organizer_address,
        "is_important": calendar_schedule.called_by_someone_important(
            event, settings.important_organizers
        ),
        # The owner said they would be there, or called the meeting themselves. What reads
        # this opens a meeting by itself when two of them collide, so "maybe" and "never
        # answered" are both false here — see `calendar_schedule.ACCEPTED_RESPONSES`.
        "is_accepted": event.is_accepted,
        "is_organizer": event.is_organizer,
        # Marked «Show As: Free»: in the calendar, but not taking the time. A placeholder
        # or somebody else's deadline, so what shows commitments can show this one quietly
        # or not at all.
        "is_free": event.is_free,
        "attendees": _other_people_at(event, settings),
        "description": event.description or None,
        "join_url": event.join_url or None,
    }


def _other_people_at(event: calendar_schedule.ScheduleEvent, settings: config.Settings) -> list:
    """Who else is coming, named as the invitation names them.

    The owner is left out, and every one of their mailboxes with them: a meeting invited to
    two of them lists both, and neither is news to the owner. The organiser is left out
    too, being named in a field of their own.

    A name, or the address where the invitation carries no name — which happens for people
    outside the organisation, whose entry is often the address twice over.
    """
    already_named = {
        address.casefold()
        for address in [mailbox.address for mailbox in settings.mailboxes]
        + [event.organizer_address]
        if address
    }
    return [
        name or address
        for name, address in event.attendees
        if address.casefold() not in already_named
    ]


def _meeting(detail, settings: config.Settings) -> dict:
    """One meeting opened in full, in the shape the day's listing already uses where the
    two overlap — so a reader that has drawn a day can open one of its meetings and find
    the fields where it left them.

    What a listing cannot carry is here: what the meeting says, who was invited and what
    they answered, and the files on it by name. The files are named and not offered: this
    path writes nothing, so there is nothing to link to.
    """
    return {
        "event_id": detail.event_id,
        "subject": detail.subject,
        "start": detail.start.astimezone(settings.calendar_zone).isoformat(),
        "end": detail.end.astimezone(settings.calendar_zone).isoformat(),
        "is_all_day": detail.is_all_day,
        "organizer_name": detail.organizer_name,
        "organizer_address": detail.organizer_address,
        "content": detail.content or None,
        "attendees": [
            {"name": name, "is_required": is_required, "response": response or None}
            for name, is_required, response in detail.attendees
        ],
        "attachments": [
            {"filename": filename, "content_type": content_type}
            for filename, content_type in detail.attachment_names
        ],
    }


def _today_in(settings: config.Settings) -> date:
    """Today where the calendar is, not where the clock of whoever is asking happens to be."""
    return datetime.now(settings.calendar_zone).date()
