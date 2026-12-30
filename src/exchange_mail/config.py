"""Read and validate config.toml on startup and when the file changes."""

import os
import zoneinfo
from pathlib import Path
from typing import Annotated

import msgspec

CONFIG_FILENAME = "config.toml"
#: Whose attachments may be handed to a document parser. Everyone's mail is still
#: collected and stored; this bounds only what reaches the converter (FR-009).
DEFAULT_TRUSTED_SENDER_DOMAINS: tuple[str, ...] = ()

DEFAULT_EXCLUDE_FOLDERS = (
    "deleteditems",
    "archive",
    "drafts",  # unsent, and re-identified on every edit — see research D4
    "outbox",
    "syncissues",  # Outlook's own sync diagnostics, not correspondence
    "conflicts",
    "localfailures",
    "serverfailures",
)

PositiveInt = Annotated[int, msgspec.Meta(gt=0)]
#: Zero is meaningful here — it means "keep every image" — so this one allows it.
NonNegativeInt = Annotated[int, msgspec.Meta(ge=0)]
PortNumber = Annotated[int, msgspec.Meta(ge=1, le=65535)]
NonEmptyStr = Annotated[str, msgspec.Meta(min_length=1)]


class ConfigError(Exception):
    """The configuration is unusable. The message says what is wrong and where."""


class MailboxConfig(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """One Exchange account to collect from."""

    address: NonEmptyStr
    ews_url: NonEmptyStr
    username: NonEmptyStr
    password: NonEmptyStr
    exclude_folders: tuple[str, ...] = DEFAULT_EXCLUDE_FOLDERS
    #: Put under the owner's own words in a reply sent from this mailbox, after a blank line.
    #: Per mailbox rather than global: a reply goes out as the mailbox it arrived in, and two
    #: mailboxes may sign differently. Empty adds nothing.
    signature: str = ""

    def __repr__(self) -> str:
        """Deliberately partial: a password must never reach a log or a traceback (FR-030)."""
        return f"MailboxConfig(address={self.address!r}, ews_url={self.ews_url!r})"

    @property
    def exclusions(self) -> frozenset[str]:
        """Distinguished folder ids and display names to skip, lowercased for matching.

        Ids are lowercase protocol constants; names are whatever the operator typed. Both
        are compared case-insensitively, so neither has to be reproduced exactly.
        """
        return frozenset(folder.strip().lower() for folder in self.exclude_folders)


#: The only action type there is today. An action's type is effectively the name of the
#: module that carries it out, which is what makes adding a second one a new module rather
#: than a new branch here.
TELEGRAM_ACTION = "telegram"


class TelegramAction(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """One Telegram bot: it both answers commands and receives what rules send it.

    Rules refer to a bot by its action name.
    """

    type: NonEmptyStr
    name: NonEmptyStr
    token: NonEmptyStr
    #: Telegram account ids that may use *this* bot. Per action, so being allowed on one
    #: grants nothing on another. An empty list stops the service rather than being read
    #: as "everyone" — the reading that would expose a mailbox to anyone who found the bot.
    allowed_accounts: list[int]
    #: Above this many notifications a minute, the bot says so once and pauses itself.
    #: Counted per action so one busy destination cannot silence another.
    rate_per_minute: PositiveInt = 10

    def __repr__(self) -> str:
        """Deliberately partial: the token is a credential, exactly like a mailbox password."""
        return f"TelegramAction(name={self.name!r}, allowed_accounts={self.allowed_accounts!r})"


class MessageFilter(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """One named condition on one field of a message.

    Rules can share named conditions.

    `values` for the `in_list` operators, `value` for the `match` ones. Both are optional
    here and checked at startup, because which is required depends on the operator and
    saying so in the message is more use than a type error (FR-075).
    """

    name: NonEmptyStr
    field: NonEmptyStr
    operator: NonEmptyStr
    values: tuple[str, ...] = ()
    value: str = ""

    @property
    def expression(self):
        """The compiled pattern. Built once at startup by `_check_rules`, never per message."""
        return _COMPILED_EXPRESSIONS[(self.name, self.value)]


class Rule(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """Named filters, and the named actions to carry out when every one of them matches.

    A rule knows nothing about what an action does. It names one, and the dispatcher looks
    it up — which is what lets the whole rule system be exercised with no actions at all
    (FR-045).
    """

    name: NonEmptyStr
    filters: tuple[str, ...]
    actions: tuple[str, ...]


#: Patterns compiled at startup, keyed by the filter that owns one. Module-level because a
#: msgspec Struct is frozen and has nowhere to keep a compiled object.
_COMPILED_EXPRESSIONS: dict[tuple[str, str], object] = {}


class Settings(
    msgspec.Struct, frozen=True, forbid_unknown_fields=True, rename={
        "mailboxes": "mailbox",
        "actions": "action",
        "message_filters": "filter",
        "rules": "rule",
    }
):
    """The whole config file. Holds no filesystem paths (FR-001a).

    Unknown keys are refused rather than ignored. A setting written after a `[[mailbox]]`
    table belongs to that table in TOML, not to the file, so a misplaced one would be
    silently dropped and the operator would see the default with nothing to explain it.
    """

    mailboxes: Annotated[list[MailboxConfig], msgspec.Meta(min_length=1)]
    #: A minute, and it buys two things. Mail is noticed within a minute rather than five,
    #: which is what makes an agent following a conversation useful. And the interval is
    #: shorter than the idle timeout that has the server close a pooled connection, so the
    #: next pass reuses a live socket instead of discovering a dead one and retrying —
    #: polling this often *is* the keepalive (research D6).
    #:
    #: A pass over a mailbox with nothing new costs one SyncFolderItems per folder and
    #: transfers no message bodies, which is what makes the shorter interval affordable.
    poll_interval_seconds: PositiveInt = 60
    backfill_days: PositiveInt = 7
    #: The fallback test for an inline image, used only when the body HTML declares no size
    #: for it. Size on disk is a poor guide to whether a picture carries meaning — a
    #: screenshot of a table is large on screen and small in bytes — so it decides only where
    #: there is nothing better to go on.
    attachment_min_image_bytes: NonNegativeInt = 20480
    #: Small inline images are usually logos, spacers or tracking pixels.
    attachment_min_image_pixels: NonNegativeInt = 20000
    trusted_sender_domains: tuple[str, ...] = DEFAULT_TRUSTED_SENDER_DOMAINS
    #: Omit long recipient lists from bulk mail.
    bulk_recipient_threshold: NonNegativeInt = 50
    #: Whether a Telegram reply to a message card sends a reply-all, and whether an agent gets
    #: the `reply_all` tool at all. Both off by default: this service reads a live corporate
    #: mailbox, and sending from it is not something to acquire by upgrading (FR-001).
    reply_from_telegram: bool = False
    reply_from_mcp: bool = False
    #: Whole addresses a reply may reach. **Every** recipient of a reply-all must be here or
    #: nothing is sent. Not a domain and not a pattern: a domain is every colleague, which is
    #: the mistake this list exists to make impossible (FR-006, FR-007).
    reply_allowed_recipients: tuple[str, ...] = ()
    #: Lifts the allow-list: a reply may then reach whoever was on the message. Off by default,
    #: and deliberately its own key rather than "an empty list means everyone" — a list left
    #: empty is a configuration nobody finished, and it must never be the permissive case.
    reply_to_anyone: bool = False
    #: Replies per rolling 24 hours, every interface and mailbox together. Survives a restart,
    #: because it is counted in the store rather than in memory.
    reply_limit_per_day: PositiveInt = 5
    #: An empty culture leaves generated reply headers in the server default language.
    mailbox_culture: str = ""
    #: Certificate authorities to verify the Exchange server against, as a path relative to
    #: the working directory. Empty uses `certifi`'s public roots, which is right until the
    #: front-end's certificate is signed by an authority private to the organisation: macOS
    #: trusts such a root from its keychain, Python does not, and the handshake fails with
    #: `unable to get local issuer certificate`.
    #:
    #: The bundle this names holds the public roots *and* the private one, so nothing is
    #: trusted less than before. Build it with `scripts/make-ca-bundle.sh`, which writes it
    #: into the working directory — so the value is a bare `ca-bundle.pem`. It stays
    #: untracked there, because a private root names the organisation that issued it
    #: (Constitution XIV).
    ews_ca_bundle: str = ""
    mcp_port: PortNumber = 8765
    serve_mcp: bool = True
    #: Store larger files without converting them.
    attachment_max_convert_bytes: NonNegativeInt = 20971520
    #: The zone that decides what a calendar day is. A requested date means midnight to
    #: midnight here, and the boundaries are converted at the Exchange edge (FR-004).
    calendar_timezone: NonEmptyStr | None = None
    #: Limit the text per document to bound the size of both search indexes.
    search_max_document_bytes: PositiveInt = 65536
    #: A stem occurring in more than this share of documents is left out of the full-text
    #: index — it discriminates nothing and costs a posting per document.
    search_excluded_word_document_share: float = 0.35
    #: How search trades freshness against precision, as a half-life in days. A message this
    #: old must be twice as relevant as a fresh one to rank beside it; one twice that age,
    #: four times as relevant. Zero ranks purely by relevance and ignores when mail arrived.
    #:
    #: A half-life rather than a weight because the two things being balanced have no common
    #: unit, and the alternative was measured and rejected: fusing relevance and recency as
    #: *ranks* — the trick that makes the word and meaning indexes comparable — gives a list
    #: and its own reverse identical totals, so it can express "prefer the recent a little"
    #: and cannot express "prefer the recent" at all.
    search_recency_half_life_days: NonNegativeInt = 90
    #: Build and use the semantic index. Left on by default so the service works fully out
    #: of the box; where the model is not installed this changes nothing, because search
    #: already falls back to the full-text index alone and says so (FR-018). Set it to false
    #: to skip the model download deliberately.
    semantic_search: bool = True
    #: Changing the model invalidates existing embeddings.
    embedding_model: NonEmptyStr = "intfloat/multilingual-e5-small"
    #: What to do with mail worth telling someone about. Empty by default, and empty means
    #: the service runs exactly as it did before this existed and starts no bot (FR-002).
    actions: list[TelegramAction] = []
    #: Match organizer names by substring, as in sender filters.
    important_organizers: tuple[str, ...] = ()
    #: Look ahead this many days for important meetings.
    important_meetings_days: PositiveInt = 14
    #: Show every meeting time a second time, in the zone of whoever is reading.
    #:
    #: Nothing here works out what that zone is, and nothing needs to: the time is sent as a
    #: moment and Telegram renders it on the reader's own clock. So there is no offset to
    #: configure, nothing to keep in step with a country's daylight-saving law, and the
    #: answer is right for whoever opens it rather than for whoever set it up.
    #:
    #: Off by default: where the reader sits in `calendar_timezone` the second time is the
    #: same number twice.
    show_local_time: bool = False
    #: Results on one page of bot output. Ten — raised from five once the listing became a
    #: message per result rather than a page of them. With the button beside the result it
    #: belongs to, buttons cost no height of their own, which is what five was protecting
    #: against.
    telegram_page_size: PositiveInt = 10
    #: How deep a search goes before it stops, matching the MCP search. A broader question
    #: is answered by asking a narrower one, not by paging through a hundred results.
    telegram_max_results: PositiveInt = 50
    #: Named conditions, referred to by rules. `message_filters` rather than `filters`
    #: because `filter` is a builtin and a bare `filters` says nothing about what is filtered.
    message_filters: list[MessageFilter] = []
    #: No rules means no mail notifications.
    rules: list[Rule] = []

    @property
    def calendar_zone(self) -> zoneinfo.ZoneInfo:
        """The configured zone, ready to cut days with."""
        return zoneinfo.ZoneInfo(self.calendar_timezone)

    @property
    def trusted_domains(self) -> frozenset[str]:
        """The domains whose attachments may be converted, ready for comparison.

        Lowercased and stripped, so an operator writing `Example.com ` still matches — the same
        normalisation `MailboxConfig.exclusions` does for folder ids (FR-010).
        """
        return frozenset(domain.strip().lower() for domain in self.trusted_sender_domains if domain.strip())

    @property
    def allowed_reply_recipients(self) -> frozenset[str]:
        """The addresses a reply may reach, ready for comparison.

        Strip whitespace and compare whole addresses without regard to case.
        """
        return frozenset(
            recipient.strip().lower()
            for recipient in self.reply_allowed_recipients
            if recipient.strip()
        )


def load(config_path: Path | None = None) -> Settings:
    """Load and validate the configuration, or raise ConfigError.

    Defaults to config.toml in the current working directory, which is where launchd
    points the service.
    """
    config_path = Path(CONFIG_FILENAME) if config_path is None else config_path
    try:
        settings = msgspec.toml.decode(config_path.read_bytes(), type=Settings)
    except FileNotFoundError:
        raise ConfigError(f"{config_path} not found") from None
    except OSError as error:
        raise ConfigError(f"{config_path} unreadable: {error}") from None
    except msgspec.MsgspecError as error:
        raise ConfigError(f"{config_path}: {error}") from None

    # Imported here rather than at the top: `calendar_schedule` reads its settings from this
    # module, and the two would import each other.
    from . import calendar_schedule

    if settings.important_meetings_days > calendar_schedule.MAX_RANGE_DAYS:
        raise ConfigError(
            f"{config_path}: important_meetings_days is {settings.important_meetings_days},"
            f" and the calendar reads at most {calendar_schedule.MAX_RANGE_DAYS} days at once"
        )

    try:
        if not settings.calendar_timezone:
            raise ConfigError(
                f"{config_path}: calendar_timezone is required — set it to the zone a"
                f" calendar day should be cut in, for example 'UTC'"
            )
        zoneinfo.ZoneInfo(settings.calendar_timezone)
    except (zoneinfo.ZoneInfoNotFoundError, ValueError) as error:
        # Falling back to UTC would cut every day in the wrong place and nothing would say
        # so, which is worse than not starting (contracts/config.md).
        raise ConfigError(
            f"{config_path}: unknown calendar_timezone {settings.calendar_timezone!r}: {error}"
        ) from None

    _check_actions(settings, config_path)
    _check_ca_bundle(settings, config_path)
    _check_replies(settings, config_path)
    _check_rules(settings, config_path)

    working_directory = config_path.parent or Path(".")
    if not os.access(working_directory, os.W_OK):
        raise ConfigError(f"working directory {working_directory.resolve()} is not writable")
    return settings


def _check_ca_bundle(settings: Settings, config_path: Path) -> None:
    """A named bundle that is not there would fail every Exchange request, one by one."""
    if not settings.ews_ca_bundle:
        return
    bundle_path = Path(settings.ews_ca_bundle)
    if not bundle_path.is_absolute():
        bundle_path = config_path.parent / bundle_path
    if not bundle_path.is_file():
        raise ConfigError(
            f"{config_path}: ews_ca_bundle names {bundle_path}, which is not a file. "
            f"Build it with scripts/make-ca-bundle.sh, or remove the key to use the "
            f"public certificate authorities."
        )


def _check_replies(settings: Settings, config_path: Path) -> None:
    """Refuse to start on a reply configuration that would send somewhere unintended.

    Each of these is the difference between a reply reaching the owner's own mailbox and a
    reply reaching a company. They are checked here, once, rather than at send time, so that
    a configuration that could go wrong never runs at all (FR-007).
    """
    if not (settings.reply_from_telegram or settings.reply_from_mcp):
        return
    if not settings.reply_allowed_recipients and not settings.reply_to_anyone:
        raise ConfigError(
            f"{config_path}: a reply toggle is on and reply_allowed_recipients is empty;"
            f" that is not 'everyone', it is every address a message happens to carry."
            f" Set reply_to_anyone = true to mean it"
        )
    for recipient in settings.reply_allowed_recipients:
        if "*" in recipient:
            raise ConfigError(
                f"{config_path}: reply_allowed_recipients holds a pattern {recipient!r};"
                f" only whole addresses are allowed, because a pattern is a whole company"
            )
        if "@" not in recipient:
            raise ConfigError(
                f"{config_path}: reply_allowed_recipients holds {recipient!r}, which is not"
                f" an address; a bare domain would allow every colleague on it"
            )


def _check_actions(settings: Settings, config_path: Path) -> None:
    """Refuse to start on an action that cannot do what it says, naming it.

    Each of these would otherwise fail later and quietly: an unknown type would configure
    nothing, a duplicate name would make a rule ambiguous about which bot it meant, and an
    empty allow-list would read as "everyone" — the one mistake here that costs a mailbox.
    """
    seen_names: set[str] = set()
    for action in settings.actions:
        if action.type != TELEGRAM_ACTION:
            raise ConfigError(
                f"{config_path}: action {action.name!r} has unknown type {action.type!r};"
                f" the only type is {TELEGRAM_ACTION!r}"
            )
        if action.name in seen_names:
            raise ConfigError(
                f"{config_path}: two actions are named {action.name!r};"
                f" a rule naming it could not say which it meant"
            )
        seen_names.add(action.name)
        if not action.allowed_accounts:
            raise ConfigError(
                f"{config_path}: action {action.name!r} has an empty allowed_accounts;"
                f" that is not 'everyone', it is a mailbox open to whoever finds the bot"
            )


def _check_rules(settings: Settings, config_path: Path) -> None:
    """Refuse to start on a rule or filter that cannot be understood, naming it and where.

    Everything here would otherwise be discovered one message at a time, in a log, long
    after the configuration was written — and a rule that silently never matches looks
    exactly like a quiet mailbox (FR-075).
    """
    from . import message_filters

    known_filters: dict[str, MessageFilter] = {}
    for message_filter in settings.message_filters:
        if message_filter.name in known_filters:
            raise ConfigError(f"{config_path}: two filters are named {message_filter.name!r}")
        try:
            message_filters.check(message_filter.field, message_filter.operator, message_filter.name)
        except message_filters.FilterError as error:
            raise ConfigError(f"{config_path}: {error}") from None

        comparison = message_filter.operator.rpartition("_")[2]
        if comparison == "list" and not message_filter.values:
            raise ConfigError(
                f"{config_path}: filter {message_filter.name!r} uses"
                f" {message_filter.operator!r} but gives no `values`"
            )
        if comparison == "match":
            if not message_filter.value:
                raise ConfigError(
                    f"{config_path}: filter {message_filter.name!r} uses"
                    f" {message_filter.operator!r} but gives no `value`"
                )
            try:
                _COMPILED_EXPRESSIONS[(message_filter.name, message_filter.value)] = (
                    message_filters.compile_expression(message_filter.value, message_filter.name)
                )
            except message_filters.FilterError as error:
                raise ConfigError(f"{config_path}: {error}") from None
        known_filters[message_filter.name] = message_filter

    action_names = {action.name for action in settings.actions}
    seen_rules: set[str] = set()
    for rule in settings.rules:
        if rule.name in seen_rules:
            raise ConfigError(f"{config_path}: two rules are named {rule.name!r}")
        seen_rules.add(rule.name)
        if not rule.filters:
            raise ConfigError(
                f"{config_path}: rule {rule.name!r} has no filters, so it would match"
                f" every message collected"
            )
        for named in rule.filters:
            if named not in known_filters:
                raise ConfigError(
                    f"{config_path}: rule {rule.name!r} names filter {named!r},"
                    f" which is not defined"
                )
        for named in rule.actions:
            if named not in action_names:
                raise ConfigError(
                    f"{config_path}: rule {rule.name!r} names action {named!r},"
                    f" which is not defined"
                )
