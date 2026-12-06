#!/bin/bash
#
# Acceptance test for buildlist.py.
#
# Runs buildlist.py in a fresh temporary directory, then compares the
# `__asm__(".symver` lines of the header it wrote (apsymbols.h.<arch>) with a
# baseline header.  Both line sets are sorted (LC_ALL=C) and compared; every
# line only in the baseline is classified:
#   - the symbol is in the new header with another version: "version differs"
#     (informational);
#   - the symbol is not in the new header and the `allsym` file written by
#     buildlist.py shows no version newer than the cutoff (2.17) for it: it was
#     only in the baseline by accident of the old substring grep, "dropped
#     accidental pin" (informational);
#   - the symbol is not in the new header and has a newer version in allsym (or
#     is not in allsym, or allsym is missing): LOST (failure);
#   - expected exceptions: dl_iterate_phdr (deliberately dropped) and fcntl64
#     (checked separately: exactly one line, equal to the hardcoded one).
# Lines only in the new header are reported as information.  Further checks on
# the new header: no symbol twice, no empty symbol name.
#
# Usage: ./test-buildlist.sh BASELINE_HEADER
#   BASELINE_HEADER       an apsymbols.h.<arch> file of the same architecture
#   BUILDLIST_PY=<path>   script under test (default: buildlist.py next to
#                         this script)
#   BUILDLIST_ARCH=<arch> architecture (default: uname -m)
#   KEEP=1                keep the temporary directory (its path is printed)
#
# Exit status: 0 = all checks OK, 1 = run failed or a check failed,
# 2 = usage error.
#
# The header depends on the glibc of the machine/container it is produced on,
# so run this in the same container image that produced the baseline.  Must
# run on Linux (glibc).

set -u
export PYTHONDONTWRITEBYTECODE=1

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
baseline="${1:-}"
py="${BUILDLIST_PY:-$here/buildlist.py}"
arch="${BUILDLIST_ARCH:-$(uname -m)}"

usage() {
    echo "usage: $0 BASELINE_HEADER" >&2
    echo "  BASELINE_HEADER: apsymbols.h.<arch> file to compare the new header with" >&2
    echo "  env: BUILDLIST_PY=<script under test>  BUILDLIST_ARCH=<arch>  KEEP=1 (keep temp dir)" >&2
    exit 2
}

if [ -z "$baseline" ] || [ ! -f "$baseline" ]; then
    [ -n "$baseline" ] && echo "ERROR: baseline header not found: $baseline" >&2
    usage
fi
if [ ! -f "$py" ]; then
    echo "ERROR: script under test not found: $py" >&2
    usage
fi
py="$(cd "$(dirname "$py")" && pwd)/$(basename "$py")"
baseline="$(cd "$(dirname "$baseline")" && pwd)/$(basename "$baseline")"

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
echo "OK: buildlist.py exit code 0"

header="$work/apsymbols.h.$arch"
if [ ! -f "$header" ]; then
    echo "FAIL: buildlist.py did not write apsymbols.h.$arch"
    exit 1
fi

BASELINE="$baseline" NEWHDR="$header" ARCH="$arch" python3 -I - <<'PYEOF'
import os
import sys

FCNTL64 = {
    "x86_64": '__asm__(".symver fcntl64,fcntl@GLIBC_2.2.5");',
    "aarch64": '__asm__(".symver fcntl64,fcntl@GLIBC_2.17");',
}
PREFIX = '__asm__(".symver'
EXCEPTIONS = ("dl_iterate_phdr", "fcntl64")
CUTOFF = (2, 17)
ENC = "latin-1"


def newer_symbols(path):
    """Symbols of the allsym file (`VERSION  SYMBOL` lines) that have a version
    newer than the cutoff, and all symbols in it; None if there is no file."""
    if not os.path.isfile(path):
        return None
    newer, seen = set(), set()
    with open(path, encoding=ENC, newline="") as f:
        for line in f.read().split("\n"):
            version, _, symbol = line.partition("  ")
            if not symbol:
                continue
            seen.add(symbol)
            parts = version.split(".")
            if not all(p.isdigit() and p.isascii() for p in parts):
                newer.add(symbol)
                continue
            key = [int(p) for p in parts]
            while len(key) > 1 and key[-1] == 0:
                key.pop()
            if tuple(key) > CUTOFF:
                newer.add(symbol)
    return newer, seen


def symver_lines(path):
    with open(path, encoding=ENC, newline="") as f:
        return [l for l in f.read().split("\n") if l.startswith(PREFIX)]


def parse(line):
    """(symbol, version) of a .symver line: name,name@VERSION."""
    rest = line[len(PREFIX):].lstrip(" ")
    name, _, tail = rest.partition(",")
    version = tail.partition('"')[0].partition("@")[2]
    return name.strip(), version


def show(items, limit=10):
    for item in items[:limit]:
        print("    " + item)
    if len(items) > limit:
        print("    ... and %d more" % (len(items) - limit))


arch = os.environ["ARCH"]
base = sorted(symver_lines(os.environ["BASELINE"]))      # str order == LC_ALL=C
new = sorted(symver_lines(os.environ["NEWHDR"]))

if not base:
    print("ERROR: baseline header has no .symver lines", file=sys.stderr)
    sys.exit(2)

# Compare as sorted line sets (comm style, multiplicity respected).
only_base, only_new, identical = [], [], 0
i = j = 0
while i < len(base) and j < len(new):
    if base[i] == new[j]:
        identical += 1
        i += 1
        j += 1
    elif base[i] < new[j]:
        only_base.append(base[i])
        i += 1
    else:
        only_new.append(new[j])
        j += 1
only_base += base[i:]
only_new += new[j:]

new_syms = {}
for line in new:
    name, _ = parse(line)
    new_syms.setdefault(name, []).append(line)

allsym = newer_symbols(os.path.join(os.path.dirname(os.environ["NEWHDR"]), "allsym"))
newer, seen = allsym if allsym else (set(), set())

differs, lost, dropped, excepted = [], [], [], []
for line in only_base:
    name, _ = parse(line)
    if name in EXCEPTIONS:
        excepted.append(line)
    elif name in new_syms:
        differs.append(line)
    elif name in seen and name not in newer:
        dropped.append(line)
    else:
        lost.append(line)

duplicates = sorted(n for n, ls in new_syms.items() if len(ls) > 1 and n != "")
empty = [l for l in new if parse(l)[0] == ""]

fcntl_lines = new_syms.get("fcntl64", [])
want = FCNTL64.get(arch)

failed = False


def check(ok, text, detail=None):
    global failed
    print(("OK:   " if ok else "FAIL: ") + text)
    if not ok:
        failed = True
        if detail:
            show(detail)


print()
check(not lost, "no symbol lost (%d)" % len(lost), lost)
check(not duplicates, "no symbol twice in the new header (%d)" % len(duplicates),
      ["%s: %s" % (n, " | ".join(new_syms[n])) for n in duplicates])
check(not empty, "no empty symbol name (%d)" % len(empty), empty)
if want is None:
    check(False, "fcntl64 line: no hardcoded value known for architecture %s" % arch)
else:
    check(len(fcntl_lines) == 1 and fcntl_lines[0] == want,
          "fcntl64: exactly one line, equal to %s" % want,
          ["found %d line(s):" % len(fcntl_lines)] + fcntl_lines)

if differs:
    print("INFO: version differs (%d), baseline line -> new line:" % len(differs))
    for line in differs[:10]:
        print("    %s -> %s" % (line, " | ".join(new_syms[parse(line)[0]])))
    if len(differs) > 10:
        print("    ... and %d more" % (len(differs) - 10))
if dropped:
    print("INFO: dropped accidental pin (%d), no version newer than 2.17 exists:"
          % len(dropped))
    show(dropped)
if only_new:
    print("INFO: only in the new header (%d):" % len(only_new))
    show(only_new)

print()
print("Summary")
print("  baseline lines:  %d" % len(base))
print("  new lines:       %d" % len(new))
print("  identical lines: %d" % identical)
print("  version differs: %d" % len(differs))
print("  lost:            %d" % len(lost))
print("  dropped accidental pins: %d" % len(dropped))
print("  only-new:        %d" % len(only_new))
print("  duplicates:      %d" % len(duplicates))
print("  (expected exceptions only in baseline: %d)" % len(excepted))
print()
if failed:
    print("FAILED")
    sys.exit(1)
print("ALL OK")
PYEOF
exit $?
