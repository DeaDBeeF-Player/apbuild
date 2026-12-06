#!/bin/bash
#
# Validate buildlist.py against buildlist.sh.
#
# Runs both scripts in fresh, separate working directories and checks that
# they exit 0 and produce identical output files (syms.log, the generated
# apsymbols.h.<arch>, stdout.txt, stderr.txt, ...).
#
# Usage: ./test-buildlist.sh [REFERENCE_DIR]
#   KEEP=1 ./test-buildlist.sh     keep the temporary directory (path is printed)
#
# REFERENCE_DIR (optional) is a directory holding the outputs of an earlier
# run, to check that a new version of the scripts still produces the same
# syms.log and apsymbols.h.<arch> (arch = uname -m).  To create a reference,
# run the OLD buildlist.sh in an empty directory and keep that directory
# (or run this script with KEEP=1 and use <kept dir>/sh).
#
# NOTE: the outputs depend on the glibc of the machine/container they are
# produced on, so a reference comparison is only meaningful when run in the
# same container/image that created the reference.
#
# Must run on Linux (glibc), e.g. inside the build container.

set -u

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ref="${1:-}"
arch="$(uname -m)"

if [ -n "$ref" ] && [ ! -d "$ref" ]; then
    echo "ERROR: REFERENCE_DIR '$ref' is not a directory" >&2
    exit 2
fi

tmp="$(mktemp -d)"
cleanup() {
    if [ "${KEEP:-}" = 1 ]; then
        echo "Kept output directory: $tmp"
    else
        rm -rf "$tmp"
    fi
}
trap cleanup EXIT

mkdir "$tmp/sh" "$tmp/py"

# Don't leave __pycache__ in the source directory.
export PYTHONDONTWRITEBYTECODE=1

fail=0

run() {  # run <name> <dir> <command...>
    local name="$1" dir="$2"
    shift 2
    local start end rc
    start=$(date +%s.%N)
    (cd "$dir" && "$@" >stdout.txt 2>stderr.txt)
    rc=$?
    end=$(date +%s.%N)
    printf '%s: exit %d, %.2fs\n' "$name" "$rc" "$(echo "$end - $start" | bc -l 2>/dev/null || awk "BEGIN{print $end - $start}")"
    if [ "$rc" -ne 0 ]; then
        echo "FAIL: $name exited with status $rc; stderr:" >&2
        head -20 "$dir/stderr.txt" >&2
        fail=1
    fi
}

run buildlist.sh "$tmp/sh" bash "$here/buildlist.sh"
run buildlist.py "$tmp/py" python3 "$here/buildlist.py"

if [ "$fail" -ne 0 ]; then
    exit 1
fi

if diff -rq "$tmp/sh" "$tmp/py"; then
    echo "OK: buildlist.sh and buildlist.py outputs are identical"
else
    echo "DIFF: buildlist.sh and buildlist.py outputs differ (files listed above)"
    exit 1
fi

if [ -n "$ref" ]; then
    for f in syms.log "apsymbols.h.$arch"; do
        if [ ! -f "$ref/$f" ]; then
            echo "DIFF: $f missing in reference $ref"
            fail=1
        elif cmp -s "$tmp/sh/$f" "$ref/$f"; then
            echo "OK: $f matches reference"
        else
            echo "DIFF: $f differs from reference"
            diff "$ref/$f" "$tmp/sh/$f" | head -20
            fail=1
        fi
    done
    [ "$fail" -eq 0 ] || exit 1
fi

exit 0
