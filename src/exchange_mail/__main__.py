"""Entry point: process lifecycle and nothing else.

Load the configuration, open the store, run the scenario on a timer, stop cleanly when the
host asks, and choose an exit code. A changed configuration file is applied inside the same
process: everything built from the old one is stopped and built again from the new one.
What gets collected, from where, and what happens when a mailbox fails is in collect_mail.py.
"""

import fcntl
import logging
import os
import signal
import sys
import threading
import time
from pathlib import Path

from . import (
    calendar_schedule,
    collect_mail,
    config,
    ews,
    log_rotation,
    mail_dispatcher,
    mcp_server,
    search_mail,
    store,
    telegram_bot,
)

LOG_FILENAME = "sync.log"
#: Held open and locked for as long as the service runs. A lock rather than a bare PID file:
#: the kernel releases it however the process dies, so a crashed run never blocks the next one.
LOCK_FILENAME = "service.lock"
#: The collector died for a reason other than being asked to stop.
EXIT_COLLECTOR_FAILED = 3
#: Another instance already holds the lock.
EXIT_ALREADY_RUNNING = 4

#: How often the configuration file is compared with the one the service is running on.
CONFIG_CHECK_SECONDS = 5
#: How long an agent's open connection may hold up the server's stop. launchd would end the
#: wait on a shutdown; nothing would when the process is staying.
SERVER_STOP_SECONDS = 10

#: exchangelib and its HTTP stack narrate every request at INFO. Left alone they would
#: bury our handful of lines, so they are held to warnings and above.
NOISY_LOGGERS = ("exchangelib", "urllib3", "requests_ntlm")

#: Named explicitly, never `__name__`. Run as `python -m exchange_mail`, this module's
#: `__name__` is "__main__", whose logger does not propagate to the package logger — so
#: every line from here would silently vanish while the tests, which import the module
#: under its real name, would keep passing.
SERVICE_LOGGER = "exchange_mail"

#: Marks the handlers this module installed, so reconfiguring removes only its own.
OUR_HANDLER = "exchange_mail_handler"

log = logging.getLogger(SERVICE_LOGGER)

#: Set when the host asks the service to stop. launchd sends SIGTERM on unload or shutdown;
#: SIGINT is Ctrl-C during a manual run.
stop_requested = threading.Event()
#: Set together with `stop_requested` when the stop is for the sake of a new configuration, so
#: that main() starts again instead of leaving.
config_changed = threading.Event()


def main() -> int:
    if "--status" in sys.argv[1:]:
        return _report_status()

    _install_signal_handlers()

    lock = _claim_the_only_run()
    if lock is None:
        return EXIT_ALREADY_RUNNING

    _configure_logging()
    ews.abandon_back_offs_on(stop_requested)
    while True:
        exit_code = _run_on_the_config_on_disk()
        if not config_changed.is_set():
            return exit_code
        stop_requested.clear()
        config_changed.clear()


def _run_on_the_config_on_disk() -> int:
    """One configuration, from reading it to letting go of everything built from it."""
    # Before loading, not after: a file changed between the two then counts as a change.
    config_read = _config_on_disk()
    try:
        settings = config.load()
    except config.ConfigError as error:
        log.error("config: %s", error)
        return 1

    log.info(
        "started, %d mailboxes, interval %ds",
        len(settings.mailboxes),
        settings.poll_interval_seconds,
    )
    mailbox_states = {
        mailbox.address: collect_mail.MailboxState() for mailbox in settings.mailboxes
    }

    _build_search_index(settings)

    # One reader for everyone who asks Exchange what a day looks like: the collector, the
    # MCP server and each bot. A day read for an agent is then not read again for the phone.
    # Asked of Exchange before any account is opened, so that every request — a reply's
    # quotation included — carries it.
    ews.use_mailbox_culture(settings.mailbox_culture)
    # Also before any account is opened, and for the same reason: it decides what every
    # request that follows will accept from the server.
    ews.trust_ca_bundle(settings.ews_ca_bundle)

    schedule_reader = calendar_schedule.ScheduleReader(settings)
    # One set of accounts for everything that writes to a mailbox — the bots and the MCP
    # server. Separate from the reader's above, because a write must never be re-posted
    # after a timeout (research D2).
    mailbox_accounts = ews.MailboxAccounts(settings.mailboxes)
    bots = _start_bots(settings, mailbox_states, schedule_reader, mailbox_accounts)
    threading.Thread(
        target=_watch_the_config,
        args=(config_read, _tell_the_owner_through(bots)),
        name="config-watch",
        daemon=True,
    ).start()

    if not settings.serve_mcp:
        with store.MessageStore() as message_store:
            _poll_forever(
                settings, message_store, mailbox_states, schedule_reader,
                _dispatcher_for(settings, message_store, bots),
                _tell_the_owner_through(bots),
            )
    else:
        _collect_and_serve(settings, mailbox_states, schedule_reader, bots, mailbox_accounts)

    if config_changed.is_set():
        _let_go_of(bots)
        return 0

    if stop_requested.is_set():
        log.info("stopped")
        return 0

    log.info("all mailboxes failed, exiting")
    return 1


def _config_on_disk() -> bytes:
    """The configuration file as it stands. Empty if unreadable, which `config.load` reports."""
    try:
        return Path(config.CONFIG_FILENAME).read_bytes()
    except OSError:
        return b""


def _watch_the_config(config_read: bytes, tell_the_owner=None) -> None:
    """Ask for everything to be rebuilt once the file has changed and can be used.

    On a thread of its own rather than between passes: a pass can sit in a back-off for
    minutes, and that is exactly when a new password is wanted.

    A file that does not load is not applied, and the service carries on with the one it
    has. A slip while editing must not cost the mail. It is reported once per version of the
    file, to the owner as well as the log, because someone who has just saved a config
    believes it is in force.
    """
    refused = config_read
    while not stop_requested.wait(CONFIG_CHECK_SECONDS):
        for handler in log.handlers:
            if isinstance(handler, log_rotation.DailyLog):
                try:
                    handler.maintain()
                except OSError:
                    log.warning("Could not rotate service logs. Check mailbox permissions.")
        on_disk = _config_on_disk()
        if on_disk in (config_read, refused):
            continue
        try:
            config.load()
        except config.ConfigError as error:
            refused = on_disk
            log.error("config not applied, keeping the running one — %s", error)
            if tell_the_owner:
                tell_the_owner(f"⚠️ Invalid configuration. Keeping the previous settings. Check sync.log.")
            continue
        log.info("config changed, applying it")
        # In this order: main() must never see the stop without the reason for it.
        config_changed.set()
        stop_requested.set()
        return


def _let_go_of(bots: dict) -> None:
    """Leave nothing of this configuration for the next one to collide with.

    Each bot is waited for, which costs the rest of a long poll at most: Telegram refuses a
    second `getUpdates` on a token while one is open. Then every session with Exchange is
    closed, because those still hold the old password and exchangelib would keep them.
    """
    for bot in bots.values():
        bot.thread.join()
        bot.store.close()
    ews.close_sessions()


def _start_bots(
    settings: config.Settings,
    mailbox_states: dict[str, collect_mail.MailboxState],
    schedule_reader: calendar_schedule.ScheduleReader,
    mailbox_accounts: ews.MailboxAccounts,
) -> dict:
    """Start a thread per configured Telegram action, and nothing at all when none is.

    With no action the service is exactly what it was before this feature existed — no
    thread, no outbound connection, no token to hold (FR-002).

    Each bot gets its own store handle because SQLite forbids sharing a connection across
    threads; each opens short-lived readers per query, as the MCP server already does.

    Daemon threads: when the process is asked to stop, it should end rather than wait out a
    long poll. A bot has nothing uncommitted to lose — it reads the store and never writes.
    """
    started: dict[str, telegram_bot.TelegramBot] = {}
    for action in settings.actions:
        bot = telegram_bot.TelegramBot(
            action,
            settings,
            store.MessageStore(),
            mailbox_states=mailbox_states,
            schedule_reader=schedule_reader,
            mailbox_accounts=mailbox_accounts,
        )
        bot.thread = threading.Thread(
            target=bot.run,
            args=(stop_requested,),
            name=f"telegram-{action.name}",
            daemon=True,
        )
        bot.thread.start()
        started[action.name] = bot
    return started


def _tell_the_owner_through(bots: dict):
    """One sentence about the service, to every configured interface. None means nobody.

    The mirror of `_dispatcher_for`: the collector says what happened and this decides who
    hears it, so the scenario holds the rule and not the audience. With no action configured
    there is nothing to return, and the collector simply has nobody to tell — the service is
    then exactly what it was before this existed.
    """
    if not bots:
        return None

    def tell_the_owner(sentence: str) -> None:
        for bot in bots.values():
            bot.tell_the_owner(sentence)

    return tell_the_owner


def _dispatcher_for(settings, message_store, bots: dict):
    """The dispatcher collection hands each new message to, with the bots as its actions.

    This is the only place the two halves of the feature meet, and the meeting is one line:
    an action's configured name mapped to something callable. The dispatcher never learns
    what is on the other end of it, and a second kind of action changes only this dict
    (FR-044).
    """
    return mail_dispatcher.MailDispatcher(
        settings, message_store, actions={name: bot.notify for name, bot in bots.items()}
    )


def _build_search_index(settings: config.Settings) -> None:
    """Index whatever is not indexed yet, before the service starts serving.

    Runs here rather than in the collector because it is a one-off over mail already held:
    a store collected before search existed becomes searchable without being collected again
    (FR-020). Steady-state indexing rides along with collection and is silent.

    A failure here must not stop the service. Search is one of nine tools, and a mailbox that
    collects mail but cannot be searched is far better than one that will not start.
    """
    try:
        with store.MessageStore() as message_store:
            indexed = search_mail.build_full_text_index(message_store, settings, log)
            if indexed:
                log.info("full-text index built, %d documents", indexed)
            search_mail.build_semantic_index(message_store, settings, log)
    except Exception as error:  # noqa: BLE001 — collecting mail matters more than searching it
        log.error("search index not built, search will be incomplete — %s", ews.describe(error))


def _claim_the_only_run():
    """Take the run lock, or refuse to start because someone else has it.

    Two of these against one mailbox would double every request to Exchange and race each
    other on the store. The lock is held by the running process, so it needs no cleanup: kill
    the service any way you like and the next start finds the lock free.

    The file object is returned and never closed. Closing it would release the lock.
    """
    handle = os.open(LOCK_FILENAME, os.O_RDWR | os.O_CREAT, 0o600)
    lock = os.fdopen(handle, "r+")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        holder = lock.read().strip() or "unknown"
        lock.close()
        log.error("already running as PID %s; not starting a second time", holder)
        return None

    lock.seek(0)
    lock.truncate()
    lock.write(f"{os.getpid()}\n")
    lock.flush()
    return lock


def running_pid(lock_path=LOCK_FILENAME) -> int | None:
    """The PID of the running service, or None. Reads the lock without taking it."""
    try:
        with open(lock_path, "r+") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                return int(lock.read().strip() or 0) or None
            fcntl.flock(lock, fcntl.LOCK_UN)
            return None
    except (OSError, ValueError):
        return None


def _report_status() -> int:
    """Say whether the service is running AND whether it is doing anything.

    Both, because they are different questions. A collector can die at startup while the
    server carries on answering — the process looks healthy, and the mail silently stops.
    Display the age of the newest message so a stalled sync is visible.
    """
    import sqlite3
    from datetime import datetime, timezone

    pid = running_pid()
    print(f"service:  {'running, PID ' + str(pid) if pid else 'not running'}")

    try:
        with sqlite3.connect(f"file:{store.DATABASE_FILENAME}?mode=ro", uri=True) as database:
            count, newest = database.execute(
                "SELECT count(*), max(received_time) FROM message"
            ).fetchone()
    except sqlite3.Error as error:
        print(f"store:    unreadable ({error})")
        return 1 if pid else 2

    if not newest:
        print(f"messages: {count}, none collected yet")
        return 0 if pid else 2

    age = datetime.now(timezone.utc) - datetime.fromisoformat(newest)
    hours = age.total_seconds() / 3600
    print(f"messages: {count}, newest {newest[:16]} ({hours:.1f} h ago)")
    if pid and hours > 24:
        print("WARNING:  running, but nothing new for over a day — check sync.log")
        return 1
    return 0 if pid else 2


def _collect_and_serve(
    settings: config.Settings,
    mailbox_states: dict[str, collect_mail.MailboxState],
    schedule_reader: calendar_schedule.ScheduleReader,
    bots: dict,
    mailbox_accounts: ews.MailboxAccounts,
) -> None:
    """Collect on a background thread while serving agents on this one.

    Two threads, two database connections, one writer. The collecting thread writes; the
    server only reads. SQLite in WAL mode lets them coexist — without it a reader is
    refused outright during a large write (research D5), which is why T004 is not a tuning
    choice.

    The collector is a daemon thread: when the server stops, the process should end rather
    than wait out a poll interval. Its own stop flag is what makes it finish the mailbox in
    flight first.
    """
    import uvicorn

    def collect() -> None:
        """Collect until asked to stop — and say so loudly if it stops for any other reason.

        A collector that dies leaves the service serving whatever it had, indefinitely, and
        looking perfectly healthy from the outside. That is worse than not running at all,
        so the failure goes to the service log and the process is brought down with it.
        """
        try:
            with store.MessageStore() as collecting_store:
                _poll_forever(
                    settings, collecting_store, mailbox_states, schedule_reader,
                    _dispatcher_for(settings, collecting_store, bots),
                    _tell_the_owner_through(bots),
                )
        except BaseException:
            log.exception("collector stopped; the service cannot go on without it")
            for handler in log.handlers:
                handler.flush()
            # Not a signal. The collector can die before the server has installed its
            # handlers, and the signal is then lost — which is what happened: the log read
            # "collector stopped" and then "serving MCP", and the service answered agents
            # with four-day-old mail. Leaving is the only thing that cannot be ignored.
            os._exit(EXIT_COLLECTOR_FAILED)

    collector = threading.Thread(target=collect, name="collector", daemon=True)
    collector.start()

    with store.MessageStore() as serving_store:
        server = mcp_server.build_server(
            serving_store, settings, schedule_reader, mailbox_accounts
        )
        secret = serving_store.attachment_download_secret()
        # The URL path contains the access secret. Keep it out of the log.
        log.info("serving MCP on 127.0.0.1:%d", settings.mcp_port)
        http_server = uvicorn.Server(uvicorn.Config(
            server.streamable_http_app(streamable_http_path=f"/{secret}/mcp"),
            host="127.0.0.1",  # never configurable: this machine is the boundary
            port=settings.mcp_port,
            # `None` leaves uvicorn's own handlers in place and they write over our log.
            # An empty configuration silences it: what the service has to say is already
            # in sync.log, and FR-027's compactness is not negotiable because a library
            # likes to narrate.
            log_config={"version": 1, "disable_existing_loggers": False},
            access_log=False,
            timeout_graceful_shutdown=SERVER_STOP_SECONDS,
        ))

        def stop_serving_once_collection_has_ended() -> None:
            """Agents keep their answers for as long as the collector needs to finish.

            It has to finish first in any case: a second one started beside it would be a
            second writer on the store. It ends at a mailbox boundary, and the server need
            not be dark until then.
            """
            stop_requested.wait()
            collector.join()
            http_server.should_exit = True

        threading.Thread(
            target=stop_serving_once_collection_has_ended, name="server-stop", daemon=True
        ).start()
        http_server.run()
        # What `uvicorn.run` does for us, and `Server.run` does not.
        if not http_server.started and not stop_requested.is_set():
            sys.exit(uvicorn.config.STARTUP_FAILURE)
    stop_requested.set()


def _poll_forever(
    settings: config.Settings,
    message_store: store.MessageStore,
    mailbox_states: dict[str, collect_mail.MailboxState],
    schedule_reader: calendar_schedule.ScheduleReader | None = None,
    dispatcher=None,
    tell_the_owner=None,
) -> None:
    """Run the scenario, then wait out the rest of the interval and run it again.

    The wait is paced by the monotonic clock, so a host clock jump — sleep, DST, an NTP
    correction — cannot skip a pass or run two back to back. A pass that overruns its
    interval simply starts the next one immediately: the tick is skipped, never queued.
    It is an Event rather than a sleep, so a stop signal takes effect at once instead of
    after the rest of the interval.

    Returns when the host asks the service to stop, or when every mailbox has failed
    permanently and there is nothing left to poll.
    """
    while not stop_requested.is_set():
        pass_started = time.monotonic()
        collect_mail.collect_all_mailboxes(
            settings, message_store, mailbox_states, stop_requested, schedule_reader, dispatcher,
            tell_the_owner,
        )
        if all(state.permanently_failed for state in mailbox_states.values()):
            return
        elapsed = time.monotonic() - pass_started
        stop_requested.wait(max(0.0, settings.poll_interval_seconds - elapsed))


def _install_signal_handlers() -> None:
    """Ask the loop to stop on SIGTERM or SIGINT.

    The signal only raises a flag; the stop takes effect at the next mailbox boundary, so
    the folder being collected finishes and commits first (FR-033). A folder already
    committed is durable regardless, so even a SIGKILL costs nothing but a replay.
    """
    def stop_for_good(*_signal_arguments) -> None:
        config_changed.clear()  # a host asking us to leave outranks a reload under way
        stop_requested.set()

    for signal_number in (signal.SIGTERM, signal.SIGINT):
        signal.signal(signal_number, stop_for_good)


def _configure_logging() -> None:
    """Write sync.log in the working directory: UTC, one line per event, nothing else."""
    formatter = logging.Formatter("%(asctime)s %(levelname)s %(message)s", "%Y-%m-%dT%H:%M:%SZ")
    formatter.converter = time.gmtime

    service_log = logging.getLogger(SERVICE_LOGGER)
    # Remove only what we put there. Clearing everything would also take away a handler
    # somebody else attached — a test capturing our output, for instance — and the reason
    # for removing any of it is narrow: configuring twice would double every line.
    for existing in [h for h in service_log.handlers if getattr(h, "name", "") == OUR_HANDLER]:
        service_log.removeHandler(existing)
        existing.close()
    service_log.setLevel(logging.INFO)
    # Our lines go to our handlers and nowhere else. Libraries install handlers on the
    # root logger — the MCP SDK adds a rich one — and without this every line would appear
    # twice, once compact and once decorated. FR-027 is a promise about what the operator
    # reads, so it cannot depend on what a dependency does to the root logger.
    service_log.propagate = False

    file_handler = log_rotation.DailyLog(LOG_FILENAME)
    file_handler.setFormatter(formatter)
    file_handler.name = OUR_HANDLER
    service_log.addHandler(file_handler)

    # Background stderr is reserved for startup failures and library diagnostics.
    if sys.stderr.isatty():
        console_handler = logging.StreamHandler(sys.stderr)
        console_handler.name = OUR_HANDLER
        service_log.addHandler(console_handler)

    for logger_name in NOISY_LOGGERS:
        logging.getLogger(logger_name).setLevel(logging.WARNING)


if __name__ == "__main__":
    raise SystemExit(main())
