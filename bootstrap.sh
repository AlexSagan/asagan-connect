#!/bin/sh
# SPDX-License-Identifier: MIT
# Download to a file, verify the release checksum, then invoke the installer.
set -eu
umask 077

VERSION=0.1.0
# Override ASAGAN_REPO when distributing a fork of this project.
REPO=${ASAGAN_REPO:-AlexSagan/asagan-connect}

case "$REPO" in
    ''|*[!A-Za-z0-9_./-]*) printf '%s\n' 'Set ASAGAN_REPO=OWNER/asagan-connect.' >&2; exit 1 ;;
esac
case "$REPO" in
    */*) ;;
    *) printf '%s\n' 'Repository must be OWNER/NAME.' >&2; exit 1 ;;
esac
owner=${REPO%%/*}
project=${REPO#*/}
case "$project" in */*|''|.|..) printf '%s\n' 'Invalid repository.' >&2; exit 1 ;; esac
case "$owner" in ''|.|..) printf '%s\n' 'Invalid repository owner.' >&2; exit 1 ;; esac

download() {
    if command -v uclient-fetch >/dev/null 2>&1; then
        uclient-fetch -q -T 30 -O "$2" "$1"
    elif command -v wget >/dev/null 2>&1; then
        wget -q -T 30 -O "$2" "$1"
    elif command -v curl >/dev/null 2>&1; then
        curl --fail --silent --show-error --location --connect-timeout 10 --max-time 60 --output "$2" "$1"
    else
        printf '%s\n' 'No HTTPS download tool is installed.' >&2
        return 1
    fi
}

command -v sha256sum >/dev/null 2>&1 || { printf '%s\n' 'sha256sum is required.' >&2; exit 1; }
WORK=$(mktemp -d /tmp/asagan-download.XXXXXX)
cleanup() { rm -f "$WORK/install.sh" "$WORK/install.sh.sha256"; rmdir "$WORK"; }
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM HUP

BASE="https://github.com/$REPO/releases/download/v$VERSION"
download "$BASE/install.sh" "$WORK/install.sh"
download "$BASE/install.sh.sha256" "$WORK/install.sh.sha256"
expected=$(awk 'NR==1 {print $1}' "$WORK/install.sh.sha256")
case "$expected" in ''|*[!0-9a-f]*) printf '%s\n' 'Invalid checksum file.' >&2; exit 1 ;; esac
[ "${#expected}" = 64 ] || { printf '%s\n' 'Invalid SHA-256 length.' >&2; exit 1; }
actual=$(sha256sum "$WORK/install.sh")
actual=${actual%% *}
[ "$actual" = "$expected" ] || { printf '%s\n' 'Installer checksum mismatch.' >&2; exit 1; }

sh "$WORK/install.sh" "$@"
