"""Manage one checkout of Exchange Mail and its optional macOS login agent."""

import os
import plistlib
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MAILBOX = ROOT / "mailbox"
SERVICE = ROOT / ".venv/bin/exchange-mail"
LABEL = "com.exchange-mail.sync"
DOMAIN = f"gui/{os.getuid()}"
TARGET = f"{DOMAIN}/{LABEL}"
AGENT = Path.home() / "Library/LaunchAgents" / f"{LABEL}.plist"
TEMPLATE = ROOT / AGENT.name
CONFLICT = "Another installation owns this login agent. Run make disable from that folder first."


def agent_settings():
    settings = plistlib.loads(TEMPLATE.read_bytes())
    settings["ProgramArguments"][0] = str(SERVICE)
    settings["WorkingDirectory"] = str(MAILBOX)
    settings["StandardErrorPath"] = str(MAILBOX / "launchd.err")
    return settings


def installed():
    """Return True for this checkout, False for absent, None for another installation."""
    if AGENT.is_symlink():
        return None
    if not AGENT.exists():
        return False
    try:
        settings = plistlib.loads(AGENT.read_bytes())
    except (ValueError, plistlib.InvalidFileException):
        return None
    if (not isinstance(settings, dict) or settings.get("Label") != LABEL
            or settings.get("ProgramArguments") != [str(SERVICE), "-m", "exchange_mail"]
            or settings.get("WorkingDirectory") != str(MAILBOX)):
        return None
    return True


def loaded():
    """Check the live job separately. Its plist may have been moved or replaced."""
    result = subprocess.run(["launchctl", "print", TARGET], capture_output=True, text=True)
    if result.returncode:
        if result.returncode == 113 or "Could not find service" in result.stderr:
            return False
        sys.exit("Cannot check the login agent. Run this command in your macOS login session.")
    fields = {line.strip() for line in result.stdout.splitlines()}
    if f"working directory = {MAILBOX}" not in fields or f"program = {SERVICE}" not in fields:
        sys.exit(CONFLICT)
    return True


def install():
    AGENT.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=AGENT.parent) as temp:
        plistlib.dump(agent_settings(), temp)
        temp.flush()
        # Create the final name only if no other checkout has claimed it.
        os.link(temp.name, AGENT)


def launchctl(*args):
    subprocess.run(["launchctl", *args], check=True)


def stop_agent():
    # launchctl can return while the job is still shutting down.
    launchctl("bootout", TARGET)
    for _ in range(120):
        if not loaded():
            return
        time.sleep(0.25)
    sys.exit("The login agent is still stopping. Check mailbox/sync.log.")


def pid():
    if not (MAILBOX / "service.lock").is_file():
        return None
    from exchange_mail.__main__ import running_pid

    return running_pid(MAILBOX / "service.lock")


def stop_manual():
    process = pid()
    if not process:
        return
    if process <= 1:
        sys.exit("Invalid service process ID.")
    os.kill(process, signal.SIGTERM)
    for _ in range(120):
        time.sleep(0.25)
        if pid() != process:
            return
    sys.exit("Service is still stopping. Check mailbox/sync.log.")


def start_manual():
    if pid():
        return
    with (MAILBOX / "startup.log").open("ab") as log:
        subprocess.Popen(
            [str(SERVICE), "-m", "exchange_mail"], cwd=MAILBOX, stdin=subprocess.DEVNULL,
            stdout=log, stderr=subprocess.STDOUT, start_new_session=True,
        )


def manage(action):
    active = installed()
    if action == "status":
        print("Start at login:", "enabled" if active else "disabled for this folder")
        return
    if action in ("enable", "disable") and active is None:
        sys.exit(CONFLICT)
    if action == "disable":
        if loaded():
            stop_agent()
        if active:
            AGENT.unlink()
        print("Start at login disabled.")
        return
    if action == "stop":
        if active and loaded():
            stop_agent()
        else:
            stop_manual()
        return
    if not active and action != "enable":
        if action == "restart":
            stop_manual()
        start_manual()
        return

    running = loaded()
    if not active:
        install()
    try:
        launchctl("enable", TARGET)
        if running:
            if action == "restart":
                launchctl("kickstart", "-k", TARGET)
            else:
                launchctl("kickstart", TARGET)
        else:
            manual = pid()
            stop_manual()
            try:
                launchctl("bootstrap", DOMAIN, str(AGENT))
            except (OSError, subprocess.CalledProcessError):
                if manual:
                    start_manual()
                raise
    except (OSError, subprocess.CalledProcessError, SystemExit):
        if not active:
            AGENT.unlink(missing_ok=True)
        raise
    print("Start at login enabled.")


if __name__ == "__main__":
    os.umask(0o077)
    try:
        manage(sys.argv[1])
    except (OSError, subprocess.CalledProcessError) as error:
        sys.exit(f"Service command failed. {error}")
