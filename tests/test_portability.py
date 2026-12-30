"""Constitution XI and FR-032a as a test, not a one-time audit.

The service is a per-user launchd agent today. Promoting it to a system-wide daemon must
stay a change of plist, never a change of code — which holds only as long as nothing here
reaches for the home directory, a per-user secret store, or a logged-in session.

This is a constraint check. The fix for a failure is to remove the dependency, never to
add a second mode or a switch.
"""

import re
from pathlib import Path

import pytest

SOURCE_FILES = sorted(Path(__file__).parent.parent.glob("src/exchange_mail/*.py"))

#: Reading the session environment is what launchd does not reproduce. Assigning to it is
#: a different act — it is how a library that only takes configuration that way is told
#: where to keep its files — so `os.environ[...] = ...` is allowed and every form of
#: reading is not.
FORBIDDEN = {
    "expanduser": "resolves the home directory, which a system daemon does not have",
    "os.environ.get": "reads the session environment, which launchd does not reproduce",
    "os.environ.setdefault": "reads the session environment before deciding, same problem",
    "getenv": "reads the session environment, which launchd does not reproduce",
    "keyring": "a per-user secret store; the password comes from config.toml",
    "Keychain": "a per-user secret store; the password comes from config.toml",
    "getpass": "needs a terminal, and this service never has one",
    "input(": "needs a terminal, and this service never has one",
}


@pytest.mark.parametrize("source_file", SOURCE_FILES, ids=lambda path: path.name)
def test_no_dependency_on_the_users_session(source_file):
    source = source_file.read_text()
    for forbidden, reason in FORBIDDEN.items():
        assert forbidden not in source, f"{source_file.name} uses {forbidden}: {reason}"


#: An absolute path literal starts a component right after the slash. A bare "/" is a
#: separator, not a path, so the pattern requires something to follow it.
ABSOLUTE_PATH = re.compile(r'"/\w')


def code_of(source_file):
    """The file without comments, so that discussing a path is not mistaken for using one."""
    return "\n".join(
        line for line in source_file.read_text().splitlines() if not line.lstrip().startswith("#")
    )


@pytest.mark.parametrize("source_file", SOURCE_FILES, ids=lambda path: path.name)
def test_no_absolute_or_home_relative_paths(source_file):
    """Every file the service touches is a bare name resolved against the working directory."""
    source = code_of(source_file)
    if source_file.name == "volume_compression.py":
        source = source.replace('"/usr/bin/ditto"', '""')
    assert not ABSOLUTE_PATH.search(source), f"{source_file.name} contains an absolute path"
    assert '"~' not in source, f"{source_file.name} contains a home-relative path"


def test_the_launchd_plist_is_shipped_as_a_template():
    """Only make enable installs a copy of this template for the current user."""
    plist = Path(__file__).parent.parent / "com.exchange-mail.sync.plist"
    contents = plist.read_text()
    assert "@SERVICE@" in contents and "@WORKDIR@" in contents
    assert "<key>WorkingDirectory</key>" in contents


def test_the_agent_runs_the_service_under_its_own_name():
    """The OS names a process after the file it executed, and `Python` says nothing.

    The plist must point at the renamed interpreter `make install` builds, not at
    .venv/bin/python — see scripts/name-the-process.sh.
    """
    root = Path(__file__).parent.parent
    plist = (root / "com.exchange-mail.sync.plist").read_text()
    assert "@SERVICE@" in plist and "/bin/python<" not in plist

    readme = (root / "README.md").read_text()
    assert "`make enable`" in readme and "`make disable`" in readme
    assert "launchctl " not in readme

    makefile = (root / "Makefile").read_text()
    assert "scripts/name-the-process.sh" in makefile, "`make install` must build the name"
    assert "$(SERVICE)" in makefile, "`make run` and `make start` must use it too"


# --- What conversion may never do (feature 003) --------------------------------------


# Only the converter and the system compression tool can launch child processes.
CONVERTER_PROCESS = "converter_process.py"
COMPRESSION_MODULE = "volume_compression.py"


def test_compression_only_uses_the_fixed_system_command():
    import ast

    tree = ast.parse(code_of(SOURCE_FILES[0].parent / COMPRESSION_MODULE))
    calls = [node for node in ast.walk(tree) if isinstance(node, ast.Call)
             and ast.unparse(node.func).startswith(("subprocess.", "os.exec", "os.system", "os.popen"))]
    assert len(calls) == 1
    assert ast.unparse(calls[0].func) == "subprocess.run"
    assert ast.literal_eval(calls[0].args[0]) == [
        "/usr/bin/ditto", "--hfsCompression", "source", "packed"
    ]
    assert all(arg.arg not in ("shell", "executable") for arg in calls[0].keywords)


@pytest.mark.parametrize(
    "source_file", [f for f in SOURCE_FILES if f.name not in (CONVERTER_PROCESS, COMPRESSION_MODULE)], ids=lambda path: path.name
)
def test_nothing_launches_a_program(source_file):
    """FR-018: an attachment must never cause anything to be executed or opened."""
    source = code_of(source_file)
    for forbidden in ("subprocess", "os.system", "os.popen", "os.exec", "eval(", "exec("):
        assert forbidden not in source, f"{source_file.name} can launch a program: {forbidden}"


def test_the_converter_process_launches_only_itself():
    """FR-018 still: the child is this service's own code, on a command line fixed in source.

    The attachment travels on the child's stdin as bytes. Nothing from it — not a name, not a
    path — can reach the command line, because there is nothing variable there to reach.
    """
    source = code_of(Path(__file__).parent.parent / "src/exchange_mail" / CONVERTER_PROCESS)
    assert source.count("subprocess.Popen(") == 1
    assert '[sys.executable, "-m", __name__]' in source
    for forbidden in ("shell=True", "os.system", "os.popen", "os.exec", "eval(", "exec(",
                      "subprocess.run", "subprocess.call", "check_output"):
        assert forbidden not in source, f"{CONVERTER_PROCESS} can launch a program: {forbidden}"


def test_conversion_never_fetches_during_a_cycle():
    """A background service must not stop to download 1.4 GB of models.

    `make start` puts them in place beforehand; a missing model must fail and say
    so, not stall the cycle on a network request.
    """
    source = (Path(__file__).parent.parent / "src/exchange_mail/markdownify_attachment.py").read_text()
    assert "download_enabled=False" in source
    assert "download_enabled=True" not in source


def test_temporary_files_are_written_inside_the_project():
    """FR-020: every tempfile call names a directory rather than taking the system default."""
    for source_file in SOURCE_FILES:
        source = code_of(source_file)
        for call in ("tempfile.mkstemp(", "tempfile.TemporaryDirectory("):
            start = source.find(call)
            while start != -1:
                arguments = source[start : source.find(")", start)]
                assert "dir=" in arguments, f"{source_file.name}: {call} without dir="
                start = source.find(call, start + 1)


# --- Names that must stand alone (Constitution XII) -----------------------------------

#: A name here would be read far from where it was written — in a query, a stack trace, a
#: diff, a log line — and each of these needs its subject supplied to mean anything.
#: `CONVERTED` converted what; `PERMANENT` permanent what; `EXTENSION` an extension of what.
#: Loop variables and short-lived locals are exempt and are not checked: their whole life
#: is visible in a line or two.
NAMES_NEEDING_CONTEXT = {
    "conversion_state": "which conversion? use markdown_state",
    "CONVERTED": "converted to what? use MARKDOWN_CONVERTED",
    "UNSUPPORTED": "unsupported by what? use MARKDOWN_UNSUPPORTED",
    "TOO_LARGE": "too large for what? use MARKDOWN_TOO_LARGE",
    "UNAVAILABLE": "what is unavailable? use MARKDOWN_UNAVAILABLE",
}


@pytest.mark.parametrize("source_file", SOURCE_FILES, ids=lambda path: path.name)
def test_names_say_what_they_hold_without_their_surroundings(source_file):
    """Constitution XII: read the name with nothing around it and it must still mean something."""
    source = code_of(source_file)
    for name, correction in NAMES_NEEDING_CONTEXT.items():
        assert not re.search(rf"\b{name}\b", source), f"{source_file.name}: {name} — {correction}"


@pytest.mark.parametrize("source_file", SOURCE_FILES, ids=lambda path: path.name)
def test_every_module_level_constant_carries_its_subject(source_file):
    """A bare adjective or a bare noun as a constant is a name waiting to be misread.

    Two words is the threshold, not a style preference: one word can name a category
    (`SCHEMA`, `TRANSIENT`) without saying a category of what.
    """
    allowed_single_words = {"SCHEMA"}  # the database schema, in a module named store
    for match in re.finditer(r"^([A-Z][A-Z0-9_]{2,})\s*=", code_of(source_file), re.MULTILINE):
        name = match.group(1)
        if name in allowed_single_words:
            continue
        assert "_" in name, f"{source_file.name}: {name} names no subject"


def test_startup_asks_exchange_for_the_configured_language():
    """The culture is global to the process and set in one place, so that place must keep it.

    Anything writing to a mailbox outside the service — a one-off script — gets the server's
    default instead, which is why this is pinned rather than left to a comment.
    """
    startup = (Path(__file__).parent.parent / "src/exchange_mail/__main__.py").read_text()
    assert "ews.use_mailbox_culture(settings.mailbox_culture)" in startup
