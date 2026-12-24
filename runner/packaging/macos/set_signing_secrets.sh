#!/usr/bin/env bash
# Set the six macOS signing and notarization secrets on dimagi-internal/canopy-web
# from the two files an Apple Developer Account Holder exports, after checking them.
#
#   runner/packaging/macos/set_signing_secrets.sh CERT.p12 AuthKey_XXXXXXXXXX.p8 ISSUER_ID
#
# CERT.p12   The "Developer ID Application" certificate WITH its private key, exported from
#            Keychain Access (right-click it under My Certificates → Export → .p12). The
#            password you set there is asked for here, not typed on the command line (it is
#            handed to macOS `security` for the check, so it is briefly in this Mac's process list).
# AuthKey_*.p8  An App Store Connect API key (Users and Access → Integrations → App Store
#            Connect API → Team Keys, role Developer). Its Key ID is read from the file
#            name Apple gives it.
# ISSUER_ID  The Issuer ID shown above that keys list.
#
# Needs: macOS `security`, and `gh` signed in as someone with admin on the
# repo. Values go straight from this machine to GitHub's encrypted secrets; nothing is
# printed or written to disk except a temporary keychain, deleted on exit.
set -euo pipefail

REPO="${REPO:-dimagi-internal/canopy-web}"
die() { echo "set_signing_secrets: $*" >&2; exit 1; }

[ $# -eq 3 ] || die "usage: $0 CERT.p12 AuthKey_KEYID.p8 ISSUER_ID"
P12="$1"; P8="$2"; ISSUER="$3"
[ -f "$P12" ] || die "no such file: $P12"
[ -f "$P8" ] || die "no such file: $P8"
KEY_ID="$(basename "$P8" | sed -n 's/^AuthKey_\([A-Z0-9]\{10\}\)\.p8$/\1/p')"
[ -n "$KEY_ID" ] || die "the .p8 must keep Apple's name, AuthKey_<KEYID>.p8, so the Key ID can be read from it"
[[ "$ISSUER" =~ ^[0-9a-f-]{36}$ ]] || die "ISSUER_ID should look like a UUID (36 characters), got: $ISSUER"
grep -q "BEGIN PRIVATE KEY" "$P8" || die "$P8 is not an App Store Connect API key (.p8)"
command -v gh >/dev/null || die "gh is not installed"
gh auth status >/dev/null 2>&1 || die "gh is not signed in (gh auth login)"

IFS= read -r -s -p "Password you set when exporting $(basename "$P12"): " PASS; echo
[ -n "$PASS" ] || die "the .p12 needs a password: CI skips signing when it is empty (export it again with one)"

# Import into a throwaway keychain to prove the .p12 opens with that password and holds a
# Developer ID Application identity with its private key, and to read the identity's name.
TMP="$(mktemp -d)"; KC="$TMP/check.keychain-db"
trap 'security delete-keychain "$KC" >/dev/null 2>&1 || true; rm -rf "$TMP"' EXIT
security create-keychain -p tmp "$KC" >/dev/null
security import "$P12" -k "$KC" -P "$PASS" -T /usr/bin/codesign >/dev/null \
  || die "the .p12 did not open with that password"
# No -v: a Mac without Apple's Developer ID intermediate lists the identity as not valid,
# which says nothing about the certificate itself; CI installs the chain it needs.
IDENTITY="$(security find-identity -p codesigning "$KC" \
  | sed -n 's/.*"\(Developer ID Application: [^"]*\)".*/\1/p' | head -1)"
[ -n "$IDENTITY" ] || die "no 'Developer ID Application' identity with a private key in $P12 (export the certificate together with its key, from My Certificates)"
echo "Identity:  $IDENTITY"
echo "API key:   $KEY_ID (issuer $ISSUER)"
read -r -p "Set these six secrets on $REPO? [y/N] " OK
[ "$OK" = "y" ] || die "nothing set"

base64 -i "$P12" | gh secret set MACOS_CERTIFICATE_P12_BASE64 -R "$REPO"
printf '%s' "$PASS"     | gh secret set MACOS_CERTIFICATE_PASSWORD -R "$REPO"
printf '%s' "$IDENTITY" | gh secret set MACOS_SIGNING_IDENTITY -R "$REPO"
base64 -i "$P8"         | gh secret set APPLE_API_KEY_P8_BASE64 -R "$REPO"
printf '%s' "$KEY_ID"   | gh secret set APPLE_API_KEY_ID -R "$REPO"
printf '%s' "$ISSUER"   | gh secret set APPLE_API_ISSUER_ID -R "$REPO"
echo "Done. The next Runner release builds signed and notarized Mac installers."
