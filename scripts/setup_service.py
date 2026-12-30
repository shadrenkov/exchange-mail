"""First-run setup for make. Never start a mailbox connection here."""

import getpass
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from exchange_mail import config, markdownify_attachment

MAILBOX = Path("mailbox")
CONFIG = MAILBOX / "config.toml"
EXAMPLE = Path("config.example.toml")
MODELS = Path("models")


def local_zone():
    zone = str(Path("/etc/localtime").resolve()).partition("/zoneinfo/")[2]
    try:
        return ZoneInfo(zone).key
    except (ValueError, ZoneInfoNotFoundError):
        return "UTC"


def endpoint(value):
    if "://" not in value:
        value = "https://" + value
    parsed = urlsplit(value)
    if (parsed.scheme != "https" or not parsed.hostname or parsed.username is not None
            or parsed.query or parsed.fragment or any(c.isspace() for c in value)):
        raise ValueError("Enter an HTTPS EWS endpoint or a server name.")
    if parsed.path in ("", "/"):
        return value.rstrip("/") + "/EWS/Exchange.asmx"
    return value


def ask():
    address = input("Email address: ").strip()
    if not re.fullmatch(r"[^@\s]+@[^@\s]+", address):
        raise ValueError("Enter a complete email address.")
    domain = address.split("@")[1]
    url = endpoint(input("Exchange server (host or full HTTPS EWS URL): ").strip())
    login = input(f"Login [{address}]: ").strip() or address
    print(f"Using {url} and calendar time zone {local_zone()}.")
    password = getpass.getpass("Exchange password (hidden): ")
    if not password:
        raise ValueError("A password is required.")
    choice = input(f"Enable document conversion and OCR for senders at {domain}? [Y/n] ").strip().lower()
    if choice not in ("", "y", "yes", "n", "no"):
        raise ValueError("Answer yes or no.")
    return {
        "calendar_timezone": local_zone(), "address": address, "ews_url": url,
        "username": login, "password": password,
        "trusted_sender_domains": [domain] if choice in ("", "y", "yes") else [],
    }


def configure(template, values):
    # TOML basic strings support JSON escapes. Never interpolate passwords into a shell.
    lines = []
    for line in template.splitlines():
        key = line.partition("=")[0].strip()
        if key in values:
            line = f"{key} = {json.dumps(values[key], ensure_ascii=False)}"
        lines.append(line)
    return "\n".join(lines) + "\n"


def save(contents):
    # The service watches config.toml, so only expose a complete, validated file.
    with tempfile.NamedTemporaryFile(mode="w", dir=MAILBOX, delete=False, encoding="utf-8") as file:
        path = Path(file.name)
        file.write(contents)
    try:
        config.load(path)
        path.replace(CONFIG)
    finally:
        path.unlink(missing_ok=True)


def prepare_models(settings):
    if settings.trusted_domains and settings.attachment_max_convert_bytes:
        # A marker records a successful install for this lock and OCR language set.
        languages = "-".join(markdownify_attachment.OCR_LANGUAGES)
        ready = MODELS / "easyocr" / f".ready-{languages}"
        if not (ready.is_file() and ready.stat().st_mtime >= Path("uv.lock").stat().st_mtime
                and any((MODELS / "docling").rglob("*.safetensors"))
                and len(list(ready.parent.glob("*.pth"))) >= 2):
            subprocess.run(["./scripts/install-docling.sh"], check=True)
            ready.touch()
    if settings.semantic_search:
        os.environ["HF_HOME"] = str((MODELS / "huggingface").resolve())
        from huggingface_hub import snapshot_download
        from huggingface_hub.errors import LocalEntryNotFoundError

        model = settings.embedding_model
        try:
            cached = Path(snapshot_download(model, local_files_only=True))
            if (cached / "config.json").exists() and any(cached.glob("*.safetensors")):
                return
        except LocalEntryNotFoundError:
            pass
        print("Downloading the semantic search model...", flush=True)
        snapshot_download(model, allow_patterns=["*.json", "*.safetensors", "*.model", "*.txt"])


def main(install_only):
    if MAILBOX.is_symlink() or MODELS.is_symlink():
        sys.exit("Use local directories for mailbox and models.")
    MAILBOX.mkdir(mode=0o700, exist_ok=True)
    MAILBOX.chmod(0o700)
    if CONFIG.is_symlink():
        sys.exit("Use a regular file for mailbox/config.toml.")
    template = EXAMPLE.read_text()
    if not CONFIG.exists():
        save(template)
    CONFIG.chmod(0o600)
    if CONFIG.read_text() == template:
        if install_only:
            print("Installed. Run make start to set up your mailbox.")
            return
        if not sys.stdin.isatty():
            sys.exit("Run make start in a terminal or fill in mailbox/config.toml.")
        save(configure(template, ask()))
    settings = config.load(CONFIG)
    if any(box.password == "REPLACE_WITH_PASSWORD" for box in settings.mailboxes):
        sys.exit("Finish editing mailbox/config.toml. Your changes have been preserved.")
    try:
        prepare_models(settings)
    except Exception as error:
        sys.exit(f"Model setup failed ({type(error).__name__}). Check your connection and retry. "
                 "Your settings are saved in mailbox/config.toml.")


if __name__ == "__main__":
    try:
        main("--install" in sys.argv)
    except (config.ConfigError, ValueError, EOFError, KeyboardInterrupt) as error:
        sys.exit(f"Setup stopped. {error}")
