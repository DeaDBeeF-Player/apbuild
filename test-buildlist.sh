#!/bin/bash
#
# Regression test for buildlist.py.
#
# Runs buildlist.py in a fresh temporary directory and compares EVERY output
# file (syms, syms.log, allsym, apsymbols.h.<arch>, stdout.txt, stderr.txt,
# ...) with the file of the same name in a saved reference directory.
#
# Usage: ./test-buildlist.sh REFERENCE_DIR
#   BUILDLIST_PY=<path>   script under test (default: buildlist.py next to
#                         this script)
#   KEEP=1                keep the temporary directory (its path is printed)
#
# Exit status: 0 = all files identical, 1 = run failed or a file differs,
# 2 = usage error.
#
# Creating a reference: run buildlist.py in an empty directory (python3
# buildlist.py > stdout.txt 2> stderr.txt) and keep that directory, or run
# this script with KEEP=1 and keep the printed directory.  The "syms" file is
# huge; instead of keeping it you may store only its hash, in `shasum -a 256`
# format:  (cd DIR && sha256sum syms > syms.sha256 && rm syms)
# The test then compares the hash of the new syms with syms.sha256.
#
# WARNING: the outputs depend on the glibc of the machine/container they are
# produced on, so a reference only matches when this test runs in the same
# container image that created the reference.  Must run on Linux (glibc).

set -u
export PYTHONDONTWRITEBYTECODE=1

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ref="${1:-}"
py="${BUILDLIST_PY:-$here/buildlist.py}"

if [ -z "$ref" ] || [ ! -d "$ref" ]; then
    echo "usage: $0 REFERENCE_DIR" >&2
    echo "  REFERENCE_DIR: directory with the saved outputs of an earlier buildlist.py run" >&2
    echo "  env: BUILDLIST_PY=<script under test>  KEEP=1 (keep temp dir)" >&2
    exit 2
fi
if [ ! -f "$py" ]; then
    echo "ERROR: script under test not found: $py" >&2
    exit 2
fi
py="$(cd "$(dirname "$py")" && pwd)/$(basename "$py")"
ref="$(cd "$ref" && pwd)"

work="$(mktemp -d)"
cleanup() {
    if [ "${KEEP:-}" = 1 ]; then
        echo "kept: $work"
    else
        rm -rf "$work"
    fi
}
trap cleanup EXIT

cd "$work" || exit 1

start=$SECONDS
t0=$(date +%s%N 2>/dev/null || echo "")
python3 "$py" > stdout.txt 2> stderr.txt
rc=$?
t1=$(date +%s%N 2>/dev/null || echo "")
case "$t0$t1" in
    *[!0-9]*|"") secs="$((SECONDS - start))" ;;
    *) ms=$(( (t1 - t0) / 1000000 )); secs="$((ms / 1000)).$(( (ms % 1000) / 100 ))" ;;
esac
echo "buildlist.py: exit code $rc, ${secs}s"
if [ "$rc" -ne 0 ]; then
    echo "FAIL: buildlist.py exited with $rc; stderr tail:" >&2
    tail -n 10 stderr.txt >&2
    exit 1
fi

status=0

for f in "$ref"/*; do
    name="$(basename "$f")"
    if [ "$name" = syms.sha256 ] && [ ! -e "$ref/syms" ]; then
        continue
    fi
    if [ ! -f "$work/$name" ]; then
        echo "DIFF: $name (missing in run)"
        status=1
    elif cmp -s "$f" "$work/$name"; then
        echo "OK: $name"
    else
        echo "DIFF: $name"
        cmp "$f" "$work/$name" 2>&1 | head -10
        if grep -Iq . "$f" 2>/dev/null; then
            diff "$f" "$work/$name" 2>&1 | head -10
        fi
        status=1
    fi
done

if [ -f "$ref/syms.sha256" ] && [ ! -e "$ref/syms" ]; then
    want="$(awk '{print $1; exit}' "$ref/syms.sha256")"
    got="$(sha256sum "$work/syms" 2>/dev/null | awk '{print $1}')"
    if [ -n "$got" ] && [ "$want" = "$got" ]; then
        echo "OK: syms (sha256)"
    else
        echo "DIFF: syms (sha256) expected ${want:-?} got ${got:-<missing>}"
        status=1
    fi
fi

for f in "$work"/*; do
    name="$(basename "$f")"
    [ -e "$ref/$name" ] && continue
    if [ "$name" = syms ] && [ -f "$ref/syms.sha256" ]; then
        continue
    fi
    echo "NOTE: $name is in the run but not in the reference"
done

if [ "$status" -ne 0 ]; then
    echo "FAILED: differences found"
    exit 1
fi
echo "ALL OK"
exit 0
