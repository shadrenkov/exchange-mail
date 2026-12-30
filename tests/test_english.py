"""Exercise the documented configuration and local interfaces without external services."""

import logging
import re
import runpy
from datetime import date, datetime, timezone
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from exchange_mail import (
    config, invitation_text, mail_dispatcher, markdownify_attachment, mcp_server, meeting_links, message_filters,
    query_period, reply_mail, search_mail, store, strip_message_quotation, telegram_bot,
)

ROOT = Path(__file__).resolve().parents[1]
TEMPLATE = (ROOT / "config.example.toml").read_text()
TODAY = date(2026, 9, 16)


def load_settings(tmp_path, text):
    path = tmp_path / "config.toml"
    path.write_text(text)
    return config.load(path)


def test_template_is_private_by_default(tmp_path):
    settings = load_settings(tmp_path, TEMPLATE)
    assert not settings.trusted_domains and not settings.actions and not settings.rules
    assert not settings.reply_from_telegram and not settings.reply_from_mcp
    example = TEMPLATE.split("# [[action]]", 1)[1]
    optional = "\n".join(line.removeprefix("# ") for line in example.splitlines()
                         if not line.startswith("# Optional"))
    enabled = load_settings(tmp_path, TEMPLATE + "\n[[action]]" + optional)
    assert len(enabled.actions) == len(enabled.rules) == 1


def test_first_run_is_safe_to_repeat(tmp_path, monkeypatch):
    setup = runpy.run_path(str(ROOT / "scripts/setup_service.py"))
    monkeypatch.chdir(tmp_path)
    Path("config.example.toml").write_text(TEMPLATE)
    setup["main"](True)
    path = Path("mailbox/config.toml")
    assert markdownify_attachment.models_for(path.parent / "mail.db") == tmp_path.resolve() / "models"
    monkeypatch.chdir(path.parent)
    assert markdownify_attachment.models_for(Path("mail.db")) == tmp_path.resolve() / "models"
    monkeypatch.chdir(tmp_path)
    assert path.stat().st_mode & 0o777 == 0o600
    assert path.parent.stat().st_mode & 0o777 == 0o700
    assert path.read_text() == TEMPLATE
    assert setup["endpoint"]("mail.example.org") == "https://mail.example.org/EWS/Exchange.asmx"
    with pytest.raises(ValueError):
        setup["endpoint"]("http://mail.example.org")
    special = "TEST_'\\\"# &"
    setup["save"](setup["configure"](TEMPLATE, {"password": special, "username": r"EXAMPLE\user"}))
    setup["main"](False)
    assert config.load(path).mailboxes[0].password == special
    assert config.load(path).mailboxes[0].username == r"EXAMPLE\user"


def test_ocr_is_prepared_once(tmp_path, monkeypatch):
    setup = runpy.run_path(str(ROOT / "scripts/setup_service.py"))
    monkeypatch.chdir(tmp_path)
    settings = load_settings(tmp_path, TEMPLATE.replace("trusted_sender_domains = []",
                                                       'trusted_sender_domains = ["example.org"]'))
    calls = []
    def download(command, check):
        calls.append(command)
        for name in ["docling/model.safetensors", "easyocr/english.pth", "easyocr/detection.pth"]:
            path = Path("models", name)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch()
    Path("uv.lock").touch()
    monkeypatch.setattr(setup["subprocess"], "run", download)
    setup["prepare_models"](settings)
    setup["prepare_models"](settings)
    assert calls == [["./scripts/install-docling.sh"]]


@pytest.mark.parametrize("query,words,start,end", [
    ("invoices last week", "invoices", "2026-09-07", "2026-09-13"),
    ("reports over the last three days", "reports", "2026-09-14", "2026-09-16"),
    ("contracts in August", "contracts", "2026-08-01", "2026-08-31"),
    ("reports in March 2025", "reports", "2025-03-01", "2025-03-31"),
    ("reports on September 12", "reports", "2026-09-12", "2026-09-12"),
    ("reports in December", "reports", "2025-12-01", "2025-12-31"),
])
def test_periods(query, words, start, end):
    assert query_period.extract(query, TODAY) == (words, date.fromisoformat(start), date.fromisoformat(end))


def test_date_and_message_handling():
    for phrase in ["tomorrow", "17 September", "2026-09-17", "17/09", "September 17, 2026"]:
        assert query_period.parse_day(phrase, TODAY) == date(2026, 9, 17)
    assert query_period.parse_day("31 February", TODAY) is None
    assert query_period.extract("May budget", TODAY) == ("May budget", None, None)
    assert strip_message_quotation.strip_quotation("Yes\n> **From:** Alex")[0] == "Yes"
    assert invitation_text.description_of("Review<br>Join Zoom Meeting<br>Meeting ID: 42") == "Review"
    url = "https://meet.google.com/test"
    assert meeting_links.join_url("", url) == url
    assert not meeting_links.join_url("", "https://meet.google.com.example.org/test")
    assert reply_mail.refusal_reason(["user@example.com"], frozenset(), True, 50)
    assert reply_mail.refusal_reason(["user@example.com"], frozenset({"user@example.com"}), True, 50) is None


def test_readme_rules_and_http_search(tmp_path):
    snippets = re.findall(r"```toml\n(.*?)```", (ROOT / "README.md").read_text(), re.S)
    settings = load_settings(tmp_path, TEMPLATE + "\n".join(snippets))
    assert len(settings.mailboxes) == 2
    assert len(settings.rules) == 2
    with store.MessageStore(tmp_path / "mail.db") as db:
        mid = db.add_message(
            mailbox_address="user@example.com", item_id="first", dedupe_key="first",
            folder_name="Inbox", received_time=datetime.now(timezone.utc), conversation_id="first",
            sender_address="billing@example.org", sender_name="Accounts", recipients="[]", cc="[]",
            subject="Invoices", body_text="Approval needed", content="Approval needed", body_html="",
        )
        db.commit()
        assert search_mail.build_full_text_index(db, settings, logging.getLogger()) == 1
        delivered = []
        dispatcher = mail_dispatcher.MailDispatcher(settings, db, {"alerts": delivered.append})
        assert dispatcher.rules_matching(mid) == ["Urgent requests"]
        db.attachment_filenames = lambda _: ["copy.PDF"]
        dispatcher.dispatch([mid])
        assert len(delivered) == 1
        assert delivered[0].rule_names == ["Invoices", "Urgent requests"]
        bot = telegram_bot.TelegramBot(settings.actions[0], settings, db)
        assert "Invoices" in bot.page_search("invoice", 0).written()
        assert "Calendar unavailable" in bot.page_schedule("tomorrow").written()
        server = mcp_server.build_server(db, settings)
        client = TestClient(server.streamable_http_app())
        base = "/" + db.attachment_download_secret()
        assert client.get("/incorrect/messages").status_code == 404
        assert client.get(base + "/messages").json()["messages"][0]["message_id"] == mid
        result = client.get(base + "/messages/search", params={"query": "invoice"})
        assert result.status_code == 200 and result.json()["total_matched"] == 1
        assert client.post(base + f"/messages/{mid}/reply", json={"text": "test"}).status_code == 404


@pytest.mark.parametrize("operator,files,expected", [
    ("any_match", ["a.zip", "b.pdf"], True),
    ("any_not_match", ["a.zip", "b.pdf"], True),
    ("all_not_match", ["a.zip", "b.pdf"], False),
    ("all_not_match", [], False),
    ("empty", [], True),
])
def test_list_filters(tmp_path, operator, files, expected):
    text = TEMPLATE + f"""
[[filter]]
name = "files"
field = "attachments"
operator = "{operator}"
"""
    if operator != "empty":
        text += r"value = '(?i)\.zip$'"
    condition = load_settings(tmp_path, text).message_filters[0]
    assert message_filters.matches(condition, {"attachments": files}) == expected
