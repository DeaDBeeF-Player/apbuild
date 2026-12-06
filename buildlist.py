#!/usr/bin/env python3
"""Build a header that pins GLIBC symbols to old symbol versions.

The rule: a symbol S that `objdump -T` reports with a GLIBC version in the
libraries of the scan paths (GLIBC_PRIVATE excluded) is pinned ONLY if it has
at least one version newer than 2.<cutoff> (a version that is not <= the
cutoff; an unparseable version counts as newer).  For such a symbol:

- if S also has versions <= the cutoff: pin S to the highest of them
  (`__asm__(".symver S,S@GLIBC_V");`);
- otherwise (S only has newer versions): pin S to GLIBC_DONT_USE_THIS_SYMBOL
  so that linking against it fails.

A symbol without a newer version (e.g. only 2.17, or 2.2.5 and 2.17) is not
pinned and gets no line: pinning it would add a version requirement to
libraries that are linked without the libc that defines it.
dl_iterate_phdr is left out (it is weak), and fcntl64 is replaced by a
hardcoded alias per architecture, emitted exactly once.

The header has one line per symbol, ordered by symbol name (bytewise).

Files written into the current directory:
- apsymbols.h.<arch>: the header.
- allsym: one `VERSION  SYMBOL` line per GLIBC entry of the objdump output,
  in scan order (files sorted, entries in objdump order).  VERSION is the
  text after `GLIBC_`.  Version definition entries (the symbol is the version
  name itself, e.g. `GLIBC_2.17 GLIBC_2.17`) have no symbol: just `VERSION`.
- syms.log: one line per allsym line (ACCEPTED or REJECTED with a reason),
  then the line for the hardcoded fcntl64 alias.

The architecture is taken from the machine type; set BUILDLIST_ARCH to
override it (for testing).  Runs silently by default (fatal errors still go to
stderr with a non-zero exit status); pass --verbose / -v to print per-file
Processing/Skipped progress and objdump stderr.  Text is handled as latin-1 so
every byte round-trips and string order equals bytewise order.

Requires Python 3.8+ (standard library only) and objdump.
"""

import argparse
import concurrent.futures
import os
import platform
import shutil
import subprocess
import sys

ENC = "latin-1"

CONFIGS = {
    "x86_64": dict(
        host="x86_64-linux-gnu",
        cutoff="2.17",
        header_file="apsymbols.h.x86_64",
        fcntl64_asm='__asm__(".symver fcntl64,fcntl@GLIBC_2.2.5");',
    ),
    "aarch64": dict(
        host="aarch64-linux-gnu",
        cutoff="2.17",
        header_file="apsymbols.h.aarch64",
        fcntl64_asm='__asm__(".symver fcntl64,fcntl@GLIBC_2.17");',
    ),
}

# More than about 4 concurrent tool runs got slower, not faster, when measured
# (aarch64 container, 10 cores; the many big mmapped libraries make the kernel
# the bottleneck).
MAX_TOOL_WORKERS = 4

ALL_SYMBOLS_FILE = "allsym"
SYMS_LOG_FILE = "syms.log"

DONT_USE = "DONT_USE_THIS_SYMBOL"
WEAK_SYMBOL = "dl_iterate_phdr"
FCNTL64 = "fcntl64"

HEADER_TEXT = r'''/* apbuild embedded metadata */
#define APBUILD_NOTE_METADATA(s)   __asm__(".section .metadata, \"MS\", @note, 1\n\t.string \"" s "\"\n\t.previous\n\t")

#ifdef APBUILD_VERSION
APBUILD_NOTE_METADATA("apbuild.version=" APBUILD_VERSION);
#endif

/* apbuild generated symbol exclusion list */
'''


# ---------------------------------------------------------------------------
# Pure core
# ---------------------------------------------------------------------------

def parse_objdump(text):
    """The (version, symbol) entries of one `objdump -T` output.

    A symbol line looks like
        ADDR FLAGS SECTION<TAB>SIZE  VERSION  [OTHER]  NAME
    where VERSION is `GLIBC_2.17` or `(GLIBC_2.17)` (hidden) and OTHER is an
    optional st_other value such as `0x80` (aarch64 variant PCS).  Only
    entries whose version starts with GLIBC_ are kept, GLIBC_PRIVATE ones are
    dropped.  version is the text after `GLIBC_`.  symbol is "" for a version
    definition entry (its name is the version itself) or a line without name.
    """
    entries = []
    for line in text.splitlines():
        head, tab, tail = line.partition("\t")
        if not tab:
            continue
        fields = tail.split()
        if len(fields) < 2:
            continue
        version_tag = fields[1]
        if version_tag.startswith("(") and version_tag.endswith(")"):
            version_tag = version_tag[1:-1]
        if not version_tag.startswith("GLIBC_"):
            continue
        version = version_tag[len("GLIBC_"):]
        if version == "PRIVATE":
            continue
        symbol = fields[-1] if len(fields) > 2 else ""
        if symbol == version_tag:
            symbol = ""
        entries.append((version, symbol))
    return entries


def version_key(version):
    """Numeric sort key of a dotted version, or None if it is not numeric.

    "2.2.5" -> (2, 2, 5), "2.17" -> (2, 17), "2.17.0" -> (2, 17).
    A version that is not purely dotted decimal numbers (e.g. "ABI_DT_RELR",
    "2.x", "") has no key: such a version is never <= the cutoff, so it only
    ever counts as "newer" and can never be chosen.
    """
    parts = version.split(".")
    if not all(p.isdigit() and p.isascii() for p in parts):
        return None
    key = [int(p) for p in parts]
    while len(key) > 1 and key[-1] == 0:
        key.pop()
    return tuple(key)


def is_acceptable(version, cutoff_key):
    key = version_key(version)
    return key is not None and key <= cutoff_key


def choose(entries, cutoff):
    """For every symbol with a version newer than the cutoff: the highest
    version <= cutoff, or None if it has none.  Other symbols are not in the
    result (they are not pinned).

    Entries without a symbol are ignored.  Ties between versions with the
    same key (2.17 / 2.17.0) are broken by the text, for determinism.
    """
    cutoff_key = version_key(cutoff)
    best = {}
    has_newer = set()
    for version, symbol in entries:
        if symbol == "":
            continue
        if not is_acceptable(version, cutoff_key):
            has_newer.add(symbol)
        elif symbol not in best or ((version_key(version), version)
                                    > (version_key(best[symbol]), best[symbol])):
            best[symbol] = version
    return {symbol: best.get(symbol) for symbol in has_newer}


def asm_line(symbol, version):
    return '__asm__(".symver %s,%s@GLIBC_%s");' % (symbol, symbol, version)


def render_header(chosen, fcntl64_asm):
    """Header text: preamble, then one line per symbol sorted by name."""
    lines = {FCNTL64: fcntl64_asm}
    for symbol, version in chosen.items():
        if symbol in (WEAK_SYMBOL, FCNTL64):
            continue
        lines[symbol] = asm_line(symbol, DONT_USE if version is None else version)
    return HEADER_TEXT + "".join(lines[s] + "\n" for s in sorted(lines))


def render_allsym(entries):
    return "".join(("%s  %s" % (v, s) if s else v) + "\n" for v, s in entries)


def render_log(entries, chosen, cutoff, fcntl64_asm):
    """One log line per entry (allsym line), then the fcntl64 alias line."""
    cutoff_key = version_key(cutoff)
    out = []
    for number, (version, symbol) in enumerate(entries, 1):
        if symbol == "":
            out.append("REJECTED: allsym:%d GLIBC_%s (no symbol name) | "
                       "line without symbol name (version definition)"
                       % (number, version))
            continue
        target = "allsym:%d %s@GLIBC_%s" % (number, symbol, version)
        best = chosen.get(symbol)
        if symbol == FCNTL64:
            status, reason = "REJECTED", "fcntl64 replaced by hardcoded alias"
        elif symbol == WEAK_SYMBOL:
            status, reason = "REJECTED", "dl_iterate_phdr is weak, excluded"
        elif symbol not in chosen:
            status, reason = "REJECTED", (
                "no newer version exists (cutoff GLIBC_%s), not pinned" % cutoff)
        elif best is None:
            status, reason = "REJECTED", (
                "newer than GLIBC_%s and no acceptable version, mapped to GLIBC_%s"
                % (cutoff, DONT_USE))
        elif version == best:
            status, reason = "ACCEPTED", "mapped to GLIBC_" + best
        elif is_acceptable(version, cutoff_key):
            status, reason = "REJECTED", "superseded by the chosen GLIBC_" + best
        else:
            status, reason = "REJECTED", (
                "newer than GLIBC_%s, remapped to GLIBC_%s" % (cutoff, best))
        out.append("%s: %s | %s" % (status, target, reason))
    out.append("ACCEPTED: hardcoded fcntl64 alias | " + fcntl64_asm)
    return "".join(line + "\n" for line in out)


def check_fcntl64(header_text, fcntl64_asm):
    """True if the header has exactly one fcntl64 line, the hardcoded one."""
    lines = [l for l in header_text.splitlines() if "symver fcntl64," in l]
    return lines == [fcntl64_asm]


# ---------------------------------------------------------------------------
# Collection (runs objdump)
# ---------------------------------------------------------------------------

def glob_dir(directory):
    """bash `dir/*` under LC_ALL=C: sorted, no hidden files, literal if empty."""
    try:
        names = os.listdir(directory)
    except OSError:
        names = []
    names = sorted((n for n in names if not n.startswith(".")), key=os.fsencode)
    if not names:
        return [directory + "/*"]
    return [directory + "/" + n for n in names]


def run_objdump(path):
    """(stdout, stderr) bytes of `objdump -T path`; the exit status is ignored."""
    result = subprocess.run(["objdump", "-T", path],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    return result.stdout, result.stderr


def replay_stderr(data):
    if data:
        sys.stderr.flush()
        sys.stderr.buffer.write(data)
        sys.stderr.buffer.flush()


def collect_entries(scan_paths, verbose=False):
    """Run objdump on every file of the scan paths, concurrently.

    Results are consumed strictly in path order, so the entries (and, when
    verbose is True, the Processing/Skipped lines and objdump's stderr text)
    come out as if the files were processed one after the other.
    """
    entries = []
    workers = min(os.cpu_count() or 1, MAX_TOOL_WORKERS)
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        jobs = {path: pool.submit(run_objdump, path)
                for path in scan_paths if os.path.isfile(path)}
        for path in scan_paths:
            if verbose:
                print("Processing " + path)
                sys.stdout.flush()
            job = jobs.pop(path, None)
            if job is None:
                if verbose:
                    print("Skipped " + path)
                continue
            out, err = job.result()
            if verbose:
                replay_stderr(err)
            entries.extend(parse_objdump(out.decode(ENC)))
    return entries


def write_text(path, text):
    with open(path, "w", encoding=ENC, newline="") as f:
        f.write(text)


def parse_args(argv=None):
    parser = argparse.ArgumentParser(
        description="Build a header pinning GLIBC symbols to older versions."
    )
    parser.add_argument(
        "-v", "--verbose",
        action="store_true",
        help="print per-file progress and objdump stderr",
    )
    return parser.parse_args(argv)


def main():
    args = parse_args()
    arch = os.environ.get("BUILDLIST_ARCH") or platform.machine()
    config = CONFIGS.get(arch)
    if config is None:
        sys.stderr.write("Unsupported architecture: %s (supported: x86_64, aarch64)\n"
                         % arch)
        sys.exit(1)
    if shutil.which("objdump") is None:
        sys.stderr.write("Error: objdump not found in PATH (install binutils)\n")
        sys.exit(1)

    cutoff = config["cutoff"]
    fcntl64_asm = config["fcntl64_asm"]
    header_file = config["header_file"]
    scan_paths = glob_dir("/lib") + glob_dir("/lib/" + config["host"])

    entries = collect_entries(scan_paths, verbose=args.verbose)
    chosen = choose(entries, cutoff)
    header = render_header(chosen, fcntl64_asm)

    write_text(ALL_SYMBOLS_FILE, render_allsym(entries))
    write_text(SYMS_LOG_FILE, render_log(entries, chosen, cutoff, fcntl64_asm))
    write_text(header_file, header)

    if not check_fcntl64(header, fcntl64_asm):
        sys.stderr.write(
            "Test failed: %s must contain exactly one fcntl64 line equal to: %s\n"
            % (header_file, fcntl64_asm))
        sys.exit(1)


if __name__ == "__main__":
    main()
