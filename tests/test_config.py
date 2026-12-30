"""Config decoding and validation. Every rejection here is a startup failure (FR-007)."""

import pytest

from exchange_mail import config
from exchange_mail.config import DEFAULT_EXCLUDE_FOLDERS, ConfigError

#: A file with everything required and nothing else. `calendar_timezone` is required — it has
#: no default, because a default would be whoever wrote the code's own zone.
MINIMAL = """
calendar_timezone = "Europe/London"

[[mailbox]]
address = "one@example.com"
ews_url = "https://mail.example.com/EWS/Exchange.asmx"
username = "DOMAIN\\\\one"
password = "TEST_PASSWORD_ONE"
"""


#: The same file with the zone left out, for the tests that supply their own.
WITHOUT_ZONE = MINIMAL.replace('calendar_timezone = "Europe/London"\n', "")


def write(tmp_path, text):
    path = tmp_path / "config.toml"
    path.write_text(text)
    return path


def test_defaults_applied_when_keys_absent(tmp_path):
    settings = config.load(write(tmp_path, MINIMAL))
    assert settings.poll_interval_seconds == 60
    assert settings.backfill_days == 7
    assert settings.mailboxes[0].exclude_folders == DEFAULT_EXCLUDE_FOLDERS


def test_default_exclusions_cover_the_folders_that_are_not_correspondence(tmp_path):
    """Deleted mail, the archive, unsent drafts, and Outlook's sync diagnostics."""
    settings = config.load(write(tmp_path, MINIMAL))
    assert settings.mailboxes[0].exclusions == {
        "deleteditems", "archive", "drafts", "outbox",
        "syncissues", "conflicts", "localfailures", "serverfailures",
    }


def test_multi_mailbox_file_parses(tmp_path):
    settings = config.load(
        write(
            tmp_path,
            """
poll_interval_seconds = 60
backfill_days = 1
calendar_timezone = "Europe/London"

[[mailbox]]
address = "one@example.com"
ews_url = "https://a.example.com/EWS/Exchange.asmx"
username = "DOMAIN\\\\one"
password = "TEST_PASSWORD_ONE"

[[mailbox]]
address = "two@example.com"
ews_url = "https://b.example.com/EWS/Exchange.asmx"
username = "DOMAIN\\\\two"
password = "TEST_PASSWORD_TWO"
exclude_folders = ["JunkEmail"]
""",
        )
    )
    assert settings.poll_interval_seconds == 60
    assert settings.backfill_days == 1
    assert [m.address for m in settings.mailboxes] == ["one@example.com", "two@example.com"]
    assert settings.mailboxes[0].exclusions == set(DEFAULT_EXCLUDE_FOLDERS)


def test_folder_ids_are_case_normalized(tmp_path):
    """Ids are protocol constants; an operator writing 'JunkEmail' must still match."""
    settings = config.load(write(tmp_path, MINIMAL + '\nexclude_folders = ["JunkEmail", " Archive "]\n'))
    assert settings.mailboxes[0].exclusions == {"junkemail", "archive"}


def test_empty_exclusion_list_excludes_nothing(tmp_path):
    settings = config.load(write(tmp_path, MINIMAL + "\nexclude_folders = []\n"))
    assert settings.mailboxes[0].exclusions == frozenset()


def test_password_is_readable_but_never_in_repr(tmp_path):
    """A password in a traceback or a log line would be a leak (FR-030)."""
    settings = config.load(write(tmp_path, MINIMAL))
    assert settings.mailboxes[0].password == "TEST_PASSWORD_ONE"
    assert "TEST_PASSWORD_ONE" not in repr(settings)
    assert "TEST_PASSWORD_ONE" not in repr(settings.mailboxes[0])


def test_missing_file(tmp_path):
    with pytest.raises(ConfigError, match="not found"):
        config.load(tmp_path / "config.toml")


def test_unparseable_file(tmp_path):
    with pytest.raises(ConfigError):
        config.load(write(tmp_path, "this is not = = toml"))


def test_no_mailbox_key(tmp_path):
    with pytest.raises(ConfigError, match="missing required field `mailbox`"):
        config.load(write(tmp_path, "poll_interval_seconds = 60\n"))


def test_empty_mailbox_list(tmp_path):
    with pytest.raises(ConfigError, match=r"length >= 1 - at `\$.mailbox`"):
        config.load(write(tmp_path, "mailbox = []\n"))


@pytest.mark.parametrize("missing", ["address", "ews_url", "username", "password"])
def test_incomplete_mailbox_entry_names_the_field(tmp_path, missing):
    text = "\n".join(line for line in MINIMAL.splitlines() if not line.startswith(missing))
    with pytest.raises(ConfigError, match=rf"missing required field `{missing}` - at `\$.mailbox\[0\]`"):
        config.load(write(tmp_path, text))


def test_second_mailbox_is_reported_by_its_position(tmp_path):
    """One bad entry among good ones must not be silently dropped."""
    text = MINIMAL + """
[[mailbox]]
address = "two@example.com"
ews_url = "https://b.example.com/EWS/Exchange.asmx"
username = "DOMAIN\\\\two"
"""
    with pytest.raises(ConfigError, match=r"missing required field `password` - at `\$.mailbox\[1\]`"):
        config.load(write(tmp_path, text))


@pytest.mark.parametrize("field", ["address", "ews_url", "username", "password"])
def test_blank_mailbox_field_is_rejected(tmp_path, field):
    text = "\n".join(
        f'{field} = ""' if line.startswith(field) else line for line in MINIMAL.splitlines()
    )
    with pytest.raises(ConfigError, match=rf"length >= 1 - at `\$.mailbox\[0\].{field}`"):
        config.load(write(tmp_path, text))


@pytest.mark.parametrize("key", ["poll_interval_seconds", "backfill_days"])
@pytest.mark.parametrize("bad", ["0", "-1", '"300"', "true"])
def test_non_positive_or_non_integer_is_rejected(tmp_path, key, bad):
    with pytest.raises(ConfigError, match=rf"at `\$.{key}`"):
        config.load(write(tmp_path, f"{key} = {bad}\n" + MINIMAL))


def test_bad_exclusion_type_is_rejected(tmp_path):
    with pytest.raises(ConfigError, match=r"at `\$.mailbox\[0\].exclude_folders`"):
        config.load(write(tmp_path, MINIMAL + '\nexclude_folders = "deleteditems"\n'))


def test_unwritable_working_directory_is_rejected(tmp_path):
    path = write(tmp_path, MINIMAL)
    tmp_path.chmod(0o500)
    try:
        with pytest.raises(ConfigError, match="not writable"):
            config.load(path)
    finally:
        tmp_path.chmod(0o700)


def test_attachment_min_image_bytes_defaults(tmp_path):
    assert config.load(write(tmp_path, MINIMAL)).attachment_min_image_bytes == 20480


def test_attachment_min_image_bytes_accepts_zero(tmp_path):
    """Zero means keep every image, so it must not be rejected like the other counts."""
    settings = config.load(write(tmp_path, "attachment_min_image_bytes = 0\n" + MINIMAL))
    assert settings.attachment_min_image_bytes == 0


def test_attachment_min_image_bytes_rejects_negative(tmp_path):
    with pytest.raises(ConfigError, match=r"at `\$.attachment_min_image_bytes`"):
        config.load(write(tmp_path, "attachment_min_image_bytes = -1\n" + MINIMAL))


def test_trusted_sender_domains_default(tmp_path):
    assert config.load(write(tmp_path, MINIMAL)).trusted_domains == frozenset()


def test_trusted_domains_are_normalized(tmp_path):
    """An operator writing `Example.com ` must still match (FR-010)."""
    settings = config.load(
        write(tmp_path, 'trusted_sender_domains = ["  Example.com ", "Example.ORG"]\n' + MINIMAL)
    )
    assert settings.trusted_domains == {"example.com", "example.org"}


def test_an_empty_trusted_list_means_convert_nothing(tmp_path):
    settings = config.load(write(tmp_path, "trusted_sender_domains = []\n" + MINIMAL))
    assert settings.trusted_domains == frozenset()


def test_blank_entries_are_dropped_rather_than_matching_everything(tmp_path):
    """A stray comma leaving an empty string must not become a domain that matches nothing
    — or worse, one that matches an address ending in a dot."""
    settings = config.load(write(tmp_path, 'trusted_sender_domains = ["example.com", "  "]\n' + MINIMAL))
    assert settings.trusted_domains == {"example.com"}


def test_attachment_max_convert_bytes_defaults(tmp_path):
    """The default conversion limit is 20 MiB."""
    assert config.load(write(tmp_path, MINIMAL)).attachment_max_convert_bytes == 20971520


def test_attachment_max_convert_bytes_accepts_zero(tmp_path):
    """Zero means convert nothing, so it must not be rejected like a positive-only count."""
    settings = config.load(write(tmp_path, "attachment_max_convert_bytes = 0\n" + MINIMAL))
    assert settings.attachment_max_convert_bytes == 0


def test_attachment_max_convert_bytes_rejects_negative(tmp_path):
    with pytest.raises(ConfigError, match=r"at `\$.attachment_max_convert_bytes`"):
        config.load(write(tmp_path, "attachment_max_convert_bytes = -1\n" + MINIMAL))


def test_mcp_settings_default(tmp_path):
    settings = config.load(write(tmp_path, MINIMAL))
    assert settings.mcp_port == 8765
    assert settings.serve_mcp is True


@pytest.mark.parametrize("port", ["0", "65536", "-1"])
def test_a_port_outside_the_valid_range_is_rejected(tmp_path, port):
    with pytest.raises(ConfigError, match=r"at `\$.mcp_port`"):
        config.load(write(tmp_path, f"mcp_port = {port}\n" + MINIMAL))


def test_serving_can_be_turned_off(tmp_path):
    """Collection alone, with nothing listening."""
    assert config.load(write(tmp_path, "serve_mcp = false\n" + MINIMAL)).serve_mcp is False


def test_the_bulk_threshold_defaults_to_fifty(tmp_path):
    """Messages with more than 50 recipients count as bulk mail by default."""
    assert config.load(write(tmp_path, MINIMAL)).bulk_recipient_threshold == 50


def test_the_bulk_threshold_can_be_raised_or_set_to_zero(tmp_path):
    assert config.load(
        write(tmp_path, "bulk_recipient_threshold = 500\n" + MINIMAL)
    ).bulk_recipient_threshold == 500
    assert config.load(
        write(tmp_path, "bulk_recipient_threshold = 0\n" + MINIMAL)
    ).bulk_recipient_threshold == 0


def test_the_calendar_zone_has_no_default_and_must_be_set(tmp_path):
    """Calendar days must use the configured time zone."""
    with pytest.raises(config.ConfigError, match="calendar_timezone is required"):
        config.load(write(tmp_path, WITHOUT_ZONE))


def test_a_calendar_zone_that_is_set_is_used(tmp_path):
    settings = config.load(write(tmp_path, MINIMAL))
    assert settings.calendar_timezone == "Europe/London"
    assert settings.calendar_zone.key == "Europe/London"


def test_a_configured_calendar_zone_is_used(tmp_path):
    # Before the mailbox table: a key after it would belong to that table, not the file.
    settings = config.load(write(tmp_path, 'calendar_timezone = "Asia/Tokyo"\n' + WITHOUT_ZONE))
    assert settings.calendar_zone.key == "Asia/Tokyo"


def test_an_unknown_calendar_zone_stops_the_service(tmp_path):
    """Falling back to UTC would cut every day wrong and say nothing about it."""
    with pytest.raises(ConfigError) as failure:
        config.load(write(tmp_path, 'calendar_timezone = "Mars/Olympus"\n' + WITHOUT_ZONE))
    assert "Mars/Olympus" in str(failure.value)


def test_a_misplaced_setting_is_refused_rather_than_ignored(tmp_path):
    """After a [[mailbox]] table a key belongs to that table; silently dropping it would
    leave the operator looking at a default with nothing to explain it."""
    with pytest.raises(ConfigError) as failure:
        config.load(write(tmp_path, WITHOUT_ZONE + '\ncalendar_timezone = "Asia/Tokyo"\n'))
    assert "calendar_timezone" in str(failure.value)


ACTION = MINIMAL + """
[[action]]
type             = "telegram"
name             = "alerts"
token            = "TEST_TOKEN"
allowed_accounts = [42]
"""


def test_no_action_means_no_bot_and_nothing_else_changes(tmp_path):
    """The whole feature is absent by default: no thread, no token, no outbound call (FR-002)."""
    assert config.load(write(tmp_path, MINIMAL)).actions == []


def test_an_action_parses_with_its_defaults(tmp_path):
    action = config.load(write(tmp_path, ACTION)).actions[0]
    assert (action.name, action.allowed_accounts) == ("alerts", [42])
    assert action.rate_per_minute == 10


def test_an_unknown_action_type_stops_the_service_naming_it(tmp_path):
    text = ACTION.replace('type             = "telegram"', 'type             = "slack"')
    with pytest.raises(ConfigError, match="slack"):
        config.load(write(tmp_path, text))


def test_two_actions_with_one_name_are_refused(tmp_path):
    """A rule naming it could not say which of them it meant."""
    with pytest.raises(ConfigError, match="alerts"):
        config.load(write(tmp_path, ACTION + ACTION.split(MINIMAL)[1]))


def test_an_empty_allow_list_is_refused_rather_than_read_as_everyone(tmp_path):
    """The one mistake here that would cost a mailbox, so it is a startup failure."""
    text = ACTION.replace("allowed_accounts = [42]", "allowed_accounts = []")
    with pytest.raises(ConfigError, match="allowed_accounts"):
        config.load(write(tmp_path, text))


def test_the_token_is_not_in_the_actions_repr(tmp_path):
    """It reaches logs and tracebacks, exactly as the mailbox password does."""
    action = config.load(write(tmp_path, ACTION)).actions[0]
    assert "TEST_TOKEN" not in repr(action)


def test_the_page_size_and_depth_have_the_documented_defaults(tmp_path):
    settings = config.load(write(tmp_path, MINIMAL))
    assert (settings.telegram_page_size, settings.telegram_max_results) == (10, 50)


def test_the_readers_own_clock_is_off_by_default(tmp_path):
    """Where the reader sits in `calendar_timezone` the second time is the same number twice."""
    assert config.load(write(tmp_path, MINIMAL)).show_local_time is False


def test_it_is_one_switch_and_no_zone(tmp_path):
    """Nothing works out the reader's zone: Telegram renders the moment on their own clock,
    so there is no offset to configure and nothing to keep in step with a country's law."""
    settings = config.load(write(tmp_path, "show_local_time = true\n" + MINIMAL))
    assert settings.show_local_time is True


def test_nobody_is_important_by_default(tmp_path):
    settings = config.load(write(tmp_path, MINIMAL))
    assert settings.important_organizers == ()
    assert settings.important_meetings_days == 14


def test_a_window_longer_than_the_calendar_reads_is_refused(tmp_path):
    """The limit belongs to the calendar, so the message names it rather than a number
    repeated here."""
    with pytest.raises(ConfigError, match="31 days"):
        config.load(write(tmp_path, "important_meetings_days = 60\n" + MINIMAL))


# --- Replying: off unless asked for, and never to an address not written down --------------


def test_replying_is_off_and_unrestricted_by_default(tmp_path):
    settings = config.load(write(tmp_path, MINIMAL))
    assert settings.reply_from_telegram is False
    assert settings.reply_from_mcp is False
    assert settings.reply_allowed_recipients == ()
    assert settings.reply_limit_per_day == 5


def test_a_reply_toggle_without_an_allow_list_is_refused(tmp_path):
    """An empty list is not 'everyone' — it is every address a message happens to carry."""
    with pytest.raises(ConfigError, match="reply_allowed_recipients is empty"):
        config.load(write(tmp_path, "reply_from_telegram = true\n" + MINIMAL))


def test_the_mcp_toggle_alone_also_needs_the_allow_list(tmp_path):
    with pytest.raises(ConfigError, match="reply_allowed_recipients is empty"):
        config.load(write(tmp_path, "reply_from_mcp = true\n" + MINIMAL))


def test_a_pattern_in_the_allow_list_is_refused(tmp_path):
    with pytest.raises(ConfigError, match="pattern"):
        config.load(write(tmp_path,
                          "reply_from_telegram = true\n"
                          'reply_allowed_recipients = ["*@example.com"]\n' + MINIMAL))


def test_a_bare_domain_in_the_allow_list_is_refused(tmp_path):
    with pytest.raises(ConfigError, match="not\n?.*an address|is not"):
        config.load(write(tmp_path,
                          "reply_from_telegram = true\n"
                          'reply_allowed_recipients = ["example.com"]\n' + MINIMAL))


def test_a_limit_below_one_is_refused(tmp_path):
    """A limit of zero is the toggle, which already exists."""
    with pytest.raises(ConfigError, match="reply_limit_per_day"):
        config.load(write(tmp_path, "reply_limit_per_day = 0\n" + MINIMAL))


def test_the_allow_list_is_compared_lowercased(tmp_path):
    settings = config.load(write(tmp_path,
                                 "reply_from_telegram = true\n"
                                 'reply_allowed_recipients = [" Alex@Example.COM "]\n' + MINIMAL))
    assert settings.allowed_reply_recipients == frozenset({"alex@example.com"})


def test_a_multi_line_signature_survives_loading(tmp_path):
    """It goes under the owner's words in a reply, and its line breaks are the point.

    TOML drops the newline directly after `\"\"\"`, so what is stored starts at the first
    real line. The blank line separating signature from text is added when the reply is
    built, not written into the setting.
    """
    written = MINIMAL.replace(
        'password = "TEST_PASSWORD_ONE"',
        'password = "TEST_PASSWORD_ONE"\nsignature = """\nRegards,\nAlex"""',
    )
    settings = config.load(write(tmp_path, written))
    assert settings.mailboxes[0].signature == "Regards,\nAlex"


def test_the_public_authorities_are_used_unless_a_bundle_is_named(tmp_path):
    """Most servers need nothing set, so the key is absent by default."""
    assert config.load(write(tmp_path, MINIMAL)).ews_ca_bundle == ""


def test_a_named_bundle_survives_loading(tmp_path):
    (tmp_path / "ca-bundle.pem").write_text("-----BEGIN CERTIFICATE-----\n")
    settings = config.load(write(tmp_path, 'ews_ca_bundle = "ca-bundle.pem"\n' + MINIMAL))
    assert settings.ews_ca_bundle == "ca-bundle.pem"


def test_a_bundle_that_is_not_there_stops_the_service(tmp_path):
    """Every Exchange request would fail one by one, an hour apart in the log. Failing to
    start says it once, at the moment somebody is watching."""
    with pytest.raises(ConfigError) as refused:
        config.load(write(tmp_path, 'ews_ca_bundle = "missing.pem"\n' + MINIMAL))
    assert "ews_ca_bundle" in str(refused.value)
    assert "make-ca-bundle.sh" in str(refused.value), "and says how to build one"


def test_the_mailbox_culture_is_unset_by_default(tmp_path):
    """Asking for nothing leaves the server's own default, which is what ran before."""
    assert config.load(write(tmp_path, MINIMAL)).mailbox_culture == ""


def test_a_mailbox_culture_survives_loading(tmp_path):
    settings = config.load(write(tmp_path, 'mailbox_culture = "en-GB"\n' + MINIMAL))
    assert settings.mailbox_culture == "en-GB"


def test_lifting_the_allow_list_is_a_key_of_its_own(tmp_path):
    """An empty list must never be the permissive case: it is a configuration nobody finished."""
    settings = config.load(write(tmp_path,
                                 "reply_from_telegram = true\nreply_to_anyone = true\n" + MINIMAL))
    assert settings.reply_to_anyone is True
    assert settings.reply_allowed_recipients == ()


def test_the_lift_is_off_by_default(tmp_path):
    assert config.load(write(tmp_path, MINIMAL)).reply_to_anyone is False


def test_the_refusal_says_how_to_mean_everyone(tmp_path):
    with pytest.raises(ConfigError, match="reply_to_anyone = true"):
        config.load(write(tmp_path, "reply_from_telegram = true\n" + MINIMAL))
