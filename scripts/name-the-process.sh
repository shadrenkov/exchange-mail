#!/usr/bin/env bash
# Give the service a process name of its own: `exchange-mail`, not `Python`.
#
# Activity Monitor and `ps` name a process after the file that was executed. Running `.venv/bin/python -m exchange_mail` therefore
# shows up as "Python", next to every other Python on the machine.
#
# A symlink only goes halfway: `ps` prints the symlink's name, but the file actually mapped is
# still python3.14, and that file and its signature are what Activity Monitor and a firewall or
# privacy prompt go by. So the interpreter binary is copied, under our own name, into
# .venv/bin, where pyvenv.cfg one level up still makes it a venv interpreter. uv's builds are
# linked statically, so the copy needs nothing beside it.
#
# The copy carries the original's ad-hoc signature, which no longer matches once the file is
# moved, so we sign it again — still ad-hoc, no certificate needed, but now with an identifier
# that says what this is — com.exchange-mail.sync, which is what a firewall or privacy
# prompt has to go on.
#
# Re-run whenever the interpreter changes, which is when .python-version does. `make install`
# runs this, so `make install` is the fix.
set -euo pipefail

PROJECT_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
VENV="$PROJECT_ROOT/.venv"
NAME="exchange-mail"
TARGET="$VENV/bin/$NAME"

# The interpreter the venv was made from. sys.executable would give us the venv's own
# symlink, whose name is the one we are trying to replace.
SOURCE="$("$VENV/bin/python" -c 'import sys; print(sys._base_executable)')"

# Only the interpreter in .python/ is pinned and out of reach of other package managers. A
# .venv built on any other — by a `uv sync` typed by hand on a fresh machine, say — would
# put the service back on a Python something else can delete.
case "$SOURCE" in
    "$PROJECT_ROOT/.python/"*) ;;
    *)
        echo "$VENV is built on $SOURCE, not on the pinned interpreter in .python/." >&2
        echo "Rebuild it: rm -rf .venv && make install" >&2
        exit 1
        ;;
esac

# Written aside and moved into place: overwriting the file of a running service would
# fail with ETXTBSY, and a rename leaves the running process on the old inode.
TMP="$TARGET.new"
cp "$SOURCE" "$TMP"
codesign --force --sign - --identifier com.exchange-mail.sync "$TMP" 2>/dev/null
mv -f "$TMP" "$TARGET"

# Prove it before anyone builds a launchd agent on top of it: it must start, and it must
# still see the venv rather than the system Python it was copied from.
PREFIX="$("$TARGET" -c 'import sys; print(sys.prefix)')"
if [ "$PREFIX" != "$VENV" ]; then
    echo "$NAME does not see the venv: sys.prefix is $PREFIX, expected $VENV" >&2
    exit 1
fi

echo "$NAME installed."
