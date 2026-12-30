#!/usr/bin/env bash
# Build the certificate-authority bundle the service verifies Exchange against.
#
# Needed where the Exchange front-end's certificate is signed by an authority private to the
# organisation. macOS trusts such a root from its keychain — which is why Outlook and
# `openssl s_client` are content — but Python never looks there: `requests` verifies against
# `certifi`'s bundle of public roots alone, and the handshake fails with `unable to get local
# issuer certificate`, a message that sounds like a server fault and is a local trust gap.
#
# What this writes is certifi's public roots **plus** the named private root. Nothing is
# trusted less than before, and verification stays on; the alternative — turning it off — is
# what this exists to avoid.
#
# The bundle lands in mailbox/ and is not tracked: a private root names the
# organisation that issued it. Neither is the authority's name written
# down here — it is an argument, for the same reason.
#
# Usage:
#   scripts/make-ca-bundle.sh "<authority common name>" [host to check against]
#
# Then name it in mailbox/config.toml as `ews_ca_bundle = "ca-bundle.pem"` and restart.
set -euo pipefail

if [ $# -lt 1 ]; then
    sed -n '/^# Usage:/,/^# *$/p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
    echo "Find the name with: security find-certificate -a -Z /Library/Keychains/System.keychain | grep labl"
    exit 2
fi

AUTHORITY="$1"
CHECK_HOST="${2:-}"
PROJECT_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
VENV="$PROJECT_ROOT/.venv"
WORKDIR="$PROJECT_ROOT/mailbox"
BUNDLE="$WORKDIR/ca-bundle.pem"

[ -d "$WORKDIR" ] || { echo "no $WORKDIR — run 'make install' first"; exit 1; }

PUBLIC_ROOTS="$("$VENV/bin/python" -c 'import certifi; print(certifi.where())')"

# The keychains worth asking, in the order a certificate is likely to be in them. A root
# installed for the whole machine is in the system keychain; one a person added themselves is
# in their login keychain.
PRIVATE_ROOTS="$(mktemp)"
trap 'rm -f "$PRIVATE_ROOTS"' EXIT
for keychain in /Library/Keychains/System.keychain "$HOME/Library/Keychains/login.keychain-db"; do
    [ -f "$keychain" ] || continue
    security find-certificate -a -c "$AUTHORITY" -p "$keychain" 2>/dev/null >> "$PRIVATE_ROOTS" || true
done

FOUND="$(grep -c "BEGIN CERTIFICATE" "$PRIVATE_ROOTS" || true)"
if [ "$FOUND" -eq 0 ]; then
    echo "no certificate matching '$AUTHORITY' in the keychains — nothing written."
    echo "Names available: security find-certificate -a -Z /Library/Keychains/System.keychain | grep labl"
    exit 1
fi

cat "$PUBLIC_ROOTS" "$PRIVATE_ROOTS" > "$BUNDLE"
chmod 600 "$BUNDLE"
echo "wrote $BUNDLE — certifi's roots plus $FOUND matching '$AUTHORITY'"

# A bundle that cannot be checked is a bundle debugged by restarting the service.
if [ -n "$CHECK_HOST" ]; then
    "$VENV/bin/python" - "$BUNDLE" "$CHECK_HOST" <<'PYTHON'
import socket
import ssl
import sys

bundle, host = sys.argv[1], sys.argv[2]
context = ssl.create_default_context(cafile=bundle)
try:
    with socket.create_connection((host, 443), timeout=20) as raw:
        with context.wrap_socket(raw, server_hostname=host) as tls:
            certificate = tls.getpeercert()
except ssl.SSLCertVerificationError as error:
    sys.exit(f"{host} still does not verify against the bundle: {error.verify_message}")
issued_to = dict(part[0] for part in certificate["subject"]).get("commonName", "?")
print(f"{host} verifies — certificate for {issued_to}, good until {certificate['notAfter']}")
PYTHON
fi

echo
echo "Name it in mailbox/config.toml and restart:"
echo '    ews_ca_bundle = "ca-bundle.pem"'
