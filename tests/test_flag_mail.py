"""Flagging is the safe half of writing: every outcome is reported, none stops the others."""

import contextlib

import pytest

from exchange_mail import ews, flag_mail


class StubAccounts:
    """Stands in for `ews.MailboxAccounts`, recording which mailbox was opened."""

    def __init__(self):
        self.used = []

    @contextlib.contextmanager
    def using(self, address):
        self.used.append(address)
        yield f"account:{address}"


class StubStore:
    """Rows as `get_message` returns them, by id."""

    def __init__(self, rows):
        self.rows = rows

    def get_message(self, message_id):
        return self.rows.get(message_id)


def row(mailbox="one@example.com", item_id="AAMk-1"):
    return {"mailbox": mailbox, "item_id": item_id}


@pytest.fixture
def flagged_items(monkeypatch):
    """Record what `set_flag` was asked to do, with `fetch_item` returning a stand-in item."""
    done = []
    monkeypatch.setattr(ews, "fetch_item", lambda account, item_id: f"item:{item_id}")
    monkeypatch.setattr(ews, "set_flag", lambda item, flagged: done.append((item, flagged)))
    return done


def test_a_stored_message_is_flagged_in_its_own_mailbox(flagged_items):
    accounts = StubAccounts()
    results = flag_mail.flag_messages(StubStore({7: row()}), accounts, [7], True)

    assert results == [flag_mail.FlagResult(7, "ok")]
    assert accounts.used == ["one@example.com"]
    assert flagged_items == [("item:AAMk-1", True)]


def test_clearing_the_flag_passes_through(flagged_items):
    flag_mail.flag_messages(StubStore({7: row()}), StubAccounts(), [7], False)
    assert flagged_items == [("item:AAMk-1", False)]


def test_an_id_the_store_does_not_have_is_reported_not_found(flagged_items):
    results = flag_mail.flag_messages(StubStore({}), StubAccounts(), [99999], True)
    assert results[0].status == "not_found"
    assert results[0].detail == "not in the store"
    assert flagged_items == [], "nothing was written"


def test_a_message_gone_from_the_mailbox_is_reported_not_found(monkeypatch):
    """Moved or deleted: its item id no longer resolves, and there is no fallback search."""
    def gone(account, item_id):
        raise ews.ItemGone(item_id)

    monkeypatch.setattr(ews, "fetch_item", gone)
    results = flag_mail.flag_messages(StubStore({7: row()}), StubAccounts(), [7], True)
    assert results[0].status == "not_found"
    assert "no longer in the mailbox" in results[0].detail


def test_any_other_failure_is_reported_as_failed_with_what_exchange_said(monkeypatch):
    def refuse(account, item_id):
        raise RuntimeError("ErrorAccessDenied: not yours")

    monkeypatch.setattr(ews, "fetch_item", refuse)
    results = flag_mail.flag_messages(StubStore({7: row()}), StubAccounts(), [7], True)
    assert results[0].status == "failed"
    assert "not yours" in results[0].detail


def test_one_failure_among_three_still_flags_the_other_two(monkeypatch):
    """An agent flagging twenty should flag the nineteen it can."""
    def fetch(account, item_id):
        if item_id == "AAMk-2":
            raise RuntimeError("ErrorInternalServerError")
        return f"item:{item_id}"

    monkeypatch.setattr(ews, "fetch", fetch, raising=False)
    monkeypatch.setattr(ews, "fetch_item", fetch)
    monkeypatch.setattr(ews, "set_flag", lambda item, flagged: None)

    store = StubStore({1: row(item_id="AAMk-1"), 2: row(item_id="AAMk-2"),
                       3: row(item_id="AAMk-3")})
    results = flag_mail.flag_messages(store, StubAccounts(), [1, 2, 3], True)

    assert [result.status for result in results] == ["ok", "failed", "ok"]
    assert [result.message_id for result in results] == [1, 2, 3], "in the order asked for"


def test_the_flag_is_available_on_meeting_items_too():
    """What the first live attempt found: a mailbox's recent mail is full of invitations.

    The meeting classes do not subclass `Message`, so registering the property on `Message`
    alone made flagging a meeting request fail with "not a valid attribute". Outlook flags an
    invitation exactly as it flags a letter.
    """
    from exchangelib import Message
    from exchangelib.items import MeetingCancellation, MeetingRequest, MeetingResponse

    for item_class in (Message, MeetingRequest, MeetingResponse, MeetingCancellation):
        assert "flag_status" in [field.name for field in item_class.FIELDS], item_class.__name__


# --- The language Exchange writes in ----------------------------------------------------------


def test_the_culture_header_is_added_only_when_one_is_configured():
    """Check the SOAP header directly.

    exchangelib sends no MailboxCulture of its own, so the envelope is checked directly.
    """
    from exchangelib.services.common import EWSService

    class Probe:
        pass

    def fake_wrap(self, content, api_version=None):
        return b'<s:Header><t:RequestServerVersion Version="Exchange2016"/></s:Header>'

    original = ews._original_wrap
    ews._original_wrap = fake_wrap
    try:
        ews.use_mailbox_culture("")
        assert b"MailboxCulture" not in ews._wrap_with_culture(Probe(), None)

        ews.use_mailbox_culture("en-GB")
        envelope = ews._wrap_with_culture(Probe(), None)
        assert b"<t:MailboxCulture>en-GB</t:MailboxCulture>" in envelope
        assert envelope.index(b"MailboxCulture") < envelope.index(b"RequestServerVersion"), (
            "the EWS schema puts it before the version"
        )
    finally:
        ews._original_wrap = original
        ews.use_mailbox_culture("")
