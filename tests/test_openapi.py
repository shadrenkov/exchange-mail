"""The specification against the service it describes.

A document that drifts from the code is worse than no document: it is believed. So nothing
here reads the prose — it checks the things that go stale on their own. Every route the
server registers is described and every described route exists; every operation names the
capability behind it and uses that capability's own parameter names; and every shape the
specification promises has exactly the fields the code puts in it.
"""

import dataclasses
import json
import re
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from exchange_mail import calendar_schedule, config, mcp_server, store, web_api

SPECIFICATION = Path(__file__).parent.parent / "openapi.json"

#: Starlette's path converters, which a URL template does not carry: `{id:int}` is `{id}`.
CONVERTER = re.compile(r":(int|str|path|float|uuid)\}")


@pytest.fixture(scope="module")
def specification():
    return json.loads(SPECIFICATION.read_text())


@pytest.fixture
def served(tmp_path):
    """A server with everything switched on, so the whole surface is there to compare."""
    with store.MessageStore(tmp_path / "mail.db") as opened:
        yield mcp_server.build_server(opened, config.Settings(
            calendar_timezone="UTC",
            mailboxes=[config.MailboxConfig(address="one@example.com",
                                            ews_url="https://mail.example.com/EWS/Exchange.asmx",
                                            username="u", password="TEST_PASSWORD")],
            serve_mcp=False, reply_from_mcp=True,
        ))


def registered_paths(server):
    """Every API path the server answers, as the specification writes them."""
    paths = set()
    for route in server.streamable_http_app().routes:
        template = getattr(route, "path", "")
        if not template.startswith("/{secret_from_url}/"):
            continue
        paths.add(CONVERTER.sub("}", template.removeprefix("/{secret_from_url}")))
    return paths


def operations(specification):
    for path, methods in specification["paths"].items():
        for method, operation in methods.items():
            yield path, method, operation


# --- The document itself --------------------------------------------------------------


def test_every_reference_resolves(specification):
    """A `$ref` with a typo in it renders as nothing at all in most viewers."""
    pointers = re.findall(r'"\$ref": "#/([^"]+)"', SPECIFICATION.read_text())
    assert pointers

    for pointer in pointers:
        held = specification
        for step in pointer.split("/"):
            assert step in held, f"$ref #/{pointer} does not resolve"
            held = held[step]


def test_nothing_in_the_document_is_unreachable(specification):
    """A schema nothing points at is a leftover, and the next reader has to work that out."""
    text = SPECIFICATION.read_text()
    for group in ("schemas", "responses"):
        for name in specification["components"][group]:
            assert f'"#/components/{group}/{name}"' in text, f"{group}/{name} is unused"


def test_every_operation_is_identified_and_tagged(specification):
    seen = set()
    for path, method, operation in operations(specification):
        assert operation["operationId"] not in seen, "operation ids must be unique"
        seen.add(operation["operationId"])
        assert operation["tags"], f"{path} has no tag"
        assert operation["summary"]


# --- Against the routes ---------------------------------------------------------------


def test_the_document_describes_exactly_the_routes_the_server_answers(specification, served):
    """Both ways round: an undocumented route is a capability nobody can find, and a
    documented route that does not exist is a promise the service does not keep."""
    assert registered_paths(served) == set(specification["paths"])


def test_every_operation_names_the_capability_that_answers_it(specification, served):
    """`x-mcp-tool` is how a reader gets from a URL to the tool, and from the tool to the
    code. A name that no longer exists sends them nowhere."""
    import asyncio

    tools = {tool.name for tool in asyncio.run(served.list_tools())}
    for path, _, operation in operations(specification):
        assert operation["x-mcp-tool"] in tools, f"{path} names no tool that exists"


def test_every_capability_appears_in_the_document(specification, served):
    """The claim the whole API makes: all of them, not most of them."""
    import asyncio

    tools = {tool.name for tool in asyncio.run(served.list_tools())}
    described = {operation["x-mcp-tool"] for _, _, operation in operations(specification)}

    assert described == tools


@pytest.mark.anyio
async def test_mail_routes_use_their_capabilitys_own_parameter_names(specification, served):
    """Mail and search promise the tool's shape field for field; the same goes for what
    they are asked. A renamed tool parameter must not leave the API describing the old
    name — nothing would reject it, it would simply be ignored."""
    schemas = {tool.name: tool.input_schema for tool in await served.list_tools()}

    for path, _, operation in operations(specification):
        if "calendar" in operation["tags"]:
            continue  # the calendar names its own: `date`, `from_date`, `to_date`
        accepted = set(schemas[operation["x-mcp-tool"]].get("properties", {}))
        asked = {parameter["name"] for parameter in operation.get("parameters", [])
                 if parameter["in"] == "query"}
        assert asked <= accepted, f"{path} asks for {asked - accepted}, which {operation['x-mcp-tool']} does not take"


# --- Against the shapes ---------------------------------------------------------------


def test_every_shape_borrowed_from_a_tool_has_that_tools_fields(specification):
    """The mail shapes are the tools' own dataclasses. Their fields are what the SDK
    derives the MCP schema from, so a field added there and not here makes this document
    quietly incomplete."""
    checked = 0
    for name, schema in specification["components"]["schemas"].items():
        borrowed = getattr(mcp_server, name, None)
        if borrowed is None or not dataclasses.is_dataclass(borrowed):
            continue
        checked += 1
        assert set(schema["properties"]) == {
            field.name for field in dataclasses.fields(borrowed)
        }, f"{name} does not match the dataclass of that name"
    assert checked >= 12, "the mail shapes should be checked against their dataclasses"


def test_the_calendars_own_shapes_are_what_the_routes_actually_send(specification):
    """These are not a tool's dataclass — this layer writes them — so they are compared
    with what the functions that write them produce."""
    settings = config.Settings(
        calendar_timezone="UTC",
        mailboxes=[config.MailboxConfig(address="one@example.com",
                                        ews_url="https://mail.example.com/EWS/Exchange.asmx",
                                        username="u", password="TEST_PASSWORD")],
    )
    start = datetime(2026, 8, 27, 12, tzinfo=timezone.utc)
    event = calendar_schedule.ScheduleEvent(
        event_id="AAMk-1", start=start, end=start + timedelta(hours=1), is_all_day=False,
        subject="Review", organizer_name="Alex", organizer_address="alex@example.com",
        mailbox="one@example.com",
    )
    detail = calendar_schedule.ews.CalendarEventDetail(
        event_id="AAMk-1", subject="Review", start=start, end=start + timedelta(hours=1),
        is_all_day=False, organizer_name="Alex", organizer_address="alex@example.com",
        content="Agenda", attachment_names=(("slides.pdf", "application/pdf"),),
        attendees=(("Sam", True, "Accept"),),
    )

    day = calendar_schedule.DaySchedule(
        date=date(2026, 8, 27), events=(event,), schedule_hash="h", fetched_at=start,
    )
    reader = SimpleNamespace(synced_at=lambda schedule: start)

    sent = {
        "DayEvent": web_api._day_event(event, settings),
        "Day": web_api._day_document(reader, day, settings),
        "Meeting": web_api._meeting(detail, settings),
    }
    for name, document in sent.items():
        assert set(specification["components"]["schemas"][name]["properties"]) == set(document), \
            f"{name} is not what the route sends"

    nested = web_api._meeting(detail, settings)
    assert set(specification["components"]["schemas"]["MeetingAttendee"]["properties"]) == \
        set(nested["attendees"][0])
    assert set(specification["components"]["schemas"]["MeetingAttachment"]["properties"]) == \
        set(nested["attachments"][0])


def test_the_limits_the_document_quotes_are_the_limits_in_the_code(specification):
    """A number written into prose is the first thing to go stale."""
    days = specification["paths"]["/schedule/days"]["get"]["description"]
    assert str(calendar_schedule.MAX_RANGE_DAYS) in days

    listing = specification["paths"]["/messages"]["get"]
    limit = next(p for p in listing["parameters"] if p["name"] == "limit")
    assert str(mcp_server.MAX_LISTING) in limit["description"]

    for path in ("/messages/search", "/attachments/search"):
        asked = specification["paths"][path]["get"]["parameters"]
        limit = next(p for p in asked if p["name"] == "limit")
        assert str(mcp_server.MAX_SEARCH_RESULTS) in limit["description"]
        assert str(mcp_server.DEFAULT_SEARCH_RESULTS) in limit["description"]


def test_the_write_outcomes_the_document_lists_are_the_ones_that_can_happen(specification):
    """Every status a write can answer with needs a code, or a caller meets an outcome the
    document does not explain."""
    flagged = specification["components"]["schemas"]["FlagOutcome"]["properties"]["status"]
    replied = specification["components"]["schemas"]["ReplyOutcome"]["properties"]["status"]

    assert set(flagged["enum"]) | set(replied["enum"]) == set(web_api.OUTCOME_CODES)
