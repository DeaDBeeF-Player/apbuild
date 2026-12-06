#!/usr/bin/env python3
"""Build a header that forces selected symbols to older GLIBC versions.

Python port of buildlist.sh: same files, byte-identical contents.  Only the
collection step calls external tools (readelf, objdump); every later stage of
the shell pipeline is reproduced in pure Python under LC_ALL=C semantics.

All files are written into the current directory.  The architecture is taken
from the machine type; set BUILDLIST_ARCH to override it (for testing).

All text is handled as latin-1 so every byte round-trips unchanged and string
comparison equals the bytewise comparison of `sort` under LC_ALL=C.
"""

import bisect
import concurrent.futures
import functools
import os
import platform
import re
import subprocess
import sys

ENC = "latin-1"

CONFIGS = {
    "x86_64": dict(
        host="x86_64-linux-gnu",
        max_minor=17,
        header_file="apsymbols.h.x86_64",
        fcntl64_asm='__asm__(".symver fcntl64,fcntl@GLIBC_2.2.5");',
    ),
    "aarch64": dict(
        host="aarch64-linux-gnu",
        max_minor=17,
        header_file="apsymbols.h.aarch64",
        fcntl64_asm='__asm__(".symver fcntl64,fcntl@GLIBC_2.17");',
    ),
}

MAX_TOOL_WORKERS = 4

SYMS_FILE = "syms"
ALL_SYMBOLS_FILE = "allsym"
NEW_SYMBOLS_FILE = "glibc2.4.syms"
SUPERSEDED_SYMBOLS_FILE = "syms-to-header"
MERGED_SYMBOLS_FILE = "output"
FILTERED_SYMBOLS_FILE = "output2"
SYMS_LOG_FILE = "syms.log"

HEADER_TEXT = r'''/* apbuild embedded metadata */
#define APBUILD_NOTE_METADATA(s)   __asm__(".section .metadata, \"MS\", @note, 1\n\t.string \"" s "\"\n\t.previous\n\t")

#ifdef APBUILD_VERSION
APBUILD_NOTE_METADATA("apbuild.version=" APBUILD_VERSION);
#endif

/* apbuild generated symbol exclusion list */
'''


# ---------------------------------------------------------------------------
# File helpers
# ---------------------------------------------------------------------------

def read_lines(path):
    """Lines of a file without line terminators (like a `read` loop sees them)."""
    try:
        with open(path, encoding=ENC, newline="") as f:
            text = f.read()
    except FileNotFoundError:
        # The shell tools fail with a message and produce no output; only
        # happens when no library was found.
        return []
    return split_lines(text)


def split_lines(text):
    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    return lines


def grep_lines(path, needle):
    """The lines of a file containing the plain text needle (grep -F).

    The file can be large (syms is ~100 MB) and few lines match, so search the
    raw bytes and only decode the matching lines.
    """
    try:
        with open(path, "rb") as f:
            data = f.read()
    except FileNotFoundError:
        return []
    needle = needle.encode(ENC)
    found = []
    pos = data.find(needle)
    while pos != -1:
        start = data.rfind(b"\n", 0, pos) + 1
        end = data.find(b"\n", pos)
        if end == -1:
            end = len(data)
        found.append(data[start:end].decode(ENC))
        pos = data.find(needle, end + 1)
    return found


def write_lines(path, lines, mode="w"):
    with open(path, mode, encoding=ENC, newline="") as f:
        if lines:
            f.write("\n".join(lines))
            f.write("\n")


def remove_if_present(path):
    if os.path.exists(path):
        os.remove(path)


# ---------------------------------------------------------------------------
# Emulation of the small tools used by the pipeline
# ---------------------------------------------------------------------------

_FIELD_RE = re.compile(r"[^ \t\n]+")


def awk_fields(line):
    """awk default field splitting: runs of blanks, leading/trailing ignored."""
    return _FIELD_RE.findall(line)


def awk_field(fields, n):
    """$n (1-based); empty string when the field does not exist."""
    return fields[n - 1] if n <= len(fields) else ""


_NUMERIC_RE = re.compile(
    r"^[ \t\n]*[+-]?(?:[0-9]+\.?[0-9]*|\.[0-9]+)(?:[eE][+-]?[0-9]+)?[ \t\n]*$")


def awk_compare(value, number):
    """awk comparison of a split() element (strnum) with a number given by -v.

    value is None for an uninitialised element (numeric 0).  Returns -1/0/1.
    A value that looks numeric is compared as a number, anything else as a
    string against the number's text.
    """
    if value is None:
        a, b = 0.0, float(number)
    elif _NUMERIC_RE.match(value):
        a, b = float(value), float(number)
    else:
        a, b = value, str(number)
    return (a > b) - (a < b)


def awk_version_minor(field):
    """Ver[2] of split(field, Ver, ".") or None if there is no such element."""
    parts = field.split(".") if field != "" else []
    return parts[1] if len(parts) >= 2 else None


@functools.lru_cache(maxsize=None)
def _read_vars_re(count):
    # Blanks, then count-1 words each followed by blanks, then the rest
    # without its trailing blanks.
    return re.compile("[ \t\n]*" + "([^ \t\n]*)[ \t\n]*" * (count - 1)
                      + "(.*?)[ \t\n]*\\Z", re.DOTALL)


def read_vars(line, count):
    """bash `read -r a b ...` with the default IFS: returns count strings."""
    return list(_read_vars_re(count).match(line).groups())


def column_t(lines):
    """util-linux `column -t`: blank-separated columns padded to widest + 2.

    Empty (or blank) lines are dropped.  Every cell except those of the last
    column is padded; shorter rows are padded with empty cells.
    """
    rows = [re.findall(r"[^ \t]+", line) for line in lines]
    rows = [row for row in rows if row]
    widths = []
    for row in rows:
        for i, cell in enumerate(row):
            if i == len(widths):
                widths.append(len(cell))
            elif len(cell) > widths[i]:
                widths[i] = len(cell)
    out = []
    last = len(widths) - 1
    for row in rows:
        # Rows with fewer cells get empty (padded) cells up to the last column.
        row = row + [""] * (len(widths) - len(row))
        out.append("".join(
            cell if i == last else cell.ljust(widths[i] + 2)
            for i, cell in enumerate(row)))
    return out


def uniq(lines):
    out = []
    for line in lines:
        if not out or out[-1] != line:
            out.append(line)
    return out


def _skip_field(line):
    """Offset after the first blank-separated field (blanks, then non-blanks)."""
    i, n = 0, len(line)
    while i < n and line[i] in " \t":
        i += 1
    while i < n and line[i] not in " \t":
        i += 1
    return i


def uniq_skip_first_field(lines):
    """uniq -f1: lines are equal when everything after field 1 is equal."""
    out = []
    prev = None
    for line in lines:
        rest = line[_skip_field(line):]
        if prev is None or rest != prev:
            out.append(line)
        prev = rest
    return out


def sort_k2(lines):
    """sort -k2: key = text after the first field, then whole-line last resort."""
    return sorted(lines, key=lambda line: (line[_skip_field(line):], line))


def sort_plain(lines):
    """sort (and sort -k2,1: the key is empty, so only the last resort counts)."""
    return sorted(lines)


# GNU filevercmp (gnulib), as used by `sort -V`.

def _isdigit(c):
    return "0" <= c <= "9"


def _isalpha(c):
    return "a" <= c <= "z" or "A" <= c <= "Z"


# gnulib's verrevcmp compares two strings piece by piece: a run of non-digits
# (character by character with the weights below; a digit or the end of the
# string weighs 0), then a run of digits (as numbers: leading zeros ignored,
# more digits is greater).  Here the same order is a sort key: a tuple of
# (non-digit weights ending in 0, (digit count, digits)) pieces.  Comparing
# two such tuples gives the verrevcmp result, so the key is computed once per
# string instead of walking both strings on every comparison.

def _char_weight(c):
    if _isalpha(c):
        return ord(c)
    if c == "~":
        return -1
    return ord(c) + 256


_WEIGHT = {chr(i): _char_weight(chr(i)) for i in range(256) if not _isdigit(chr(i))}
_PIECE_RE = re.compile("([^0-9]*)([0-9]*)")
_NO_PIECE = ((0,), (0, ""))     # what verrevcmp sees past the end of a string


def _verrevcmp_key(s):
    pieces = []
    for letters, digits in _PIECE_RE.findall(s):
        digits = digits.lstrip("0")
        pieces.append((tuple(map(_WEIGHT.__getitem__, letters)) + (0,),
                       (len(digits), digits)))
    # Missing trailing pieces count as empty ones.  Only the first piece can
    # be empty in the middle of a string, so ending every key with one empty
    # piece makes a shorter key compare against the longer one correctly.
    while len(pieces) > 1 and pieces[-1] == _NO_PIECE:
        pieces.pop()
    pieces.append(_NO_PIECE)
    return tuple(pieces)


def _file_prefixlen(s):
    """Length of s without a suffix of the form (\\.[A-Za-z~][A-Za-z0-9~]*)*."""
    n = len(s)
    prefixlen = 0
    i = 0
    while i != n:
        i += 1
        prefixlen = i
        while i + 1 < n and s[i] == "." and (_isalpha(s[i + 1]) or s[i + 1] == "~"):
            i += 2
            while i < n and (_isalpha(s[i]) or _isdigit(s[i]) or s[i] == "~"):
                i += 1
    return prefixlen


@functools.lru_cache(maxsize=None)
def _sort_v_key(line):
    """Sort key of one line: filevercmp, then the bytewise last resort.

    filevercmp puts "" first, then ".", then "..", then other names starting
    with a dot, then everything else.  Within the last two classes it compares
    the names without their file suffix (.tar.gz, ...) and, when those are
    equal, the whole names.
    """
    if line == "":
        rank = 0
    elif line == ".":
        rank = 1
    elif line == "..":
        rank = 2
    elif line[0] == ".":
        rank = 3
    else:
        rank = 4
    prefix = line[:_file_prefixlen(line)]
    return (rank, _verrevcmp_key(prefix), _verrevcmp_key(line), line)


def sort_v(lines):
    """sort -V"""
    return sorted(lines, key=_sort_v_key)


@functools.lru_cache(maxsize=None)
def version_leq(left, right):
    """Mirror of the shell version_leq: printf '%s\\n%s\\n' | sort -V | head -n 1."""
    return sort_v([left, right])[0] == left


# grep with a basic regular expression, searching a set of lines.

_BRE_PLAIN_RE = re.compile(r"[A-Za-z0-9_@:,;=%/<>!&~# -]*\Z")


def _bre_to_python(pattern):
    out = []
    last = len(pattern) - 1
    for i, c in enumerate(pattern):
        if c == ".":
            out.append(".")
        elif c == "*":
            out.append("\\*" if i == 0 else "*")
        elif c == "^":
            out.append("^" if i == 0 else "\\^")
        elif c == "$":
            out.append("$" if i == last else "\\$")
        elif c in "\\[":
            raise NotImplementedError("BRE feature not supported: %r" % pattern)
        else:
            out.append(re.escape(c))
    return "".join(out)


class LineSet:
    """A list of lines that can be searched with grep semantics.

    matching(pattern) returns the indexes of the lines containing a match of
    the basic regular expression, in file order, each line once.
    """

    def __init__(self, lines):
        self.lines = list(lines)
        self.text = "".join(line + "\n" for line in self.lines)
        self.starts = []
        pos = 0
        for line in self.lines:
            self.starts.append(pos)
            pos += len(line) + 1

    def matching(self, pattern):
        if pattern == "":
            return list(range(len(self.lines)))
        found = []
        count = len(self.lines)
        if _BRE_PLAIN_RE.match(pattern):
            # Plain substring: jump from hit to hit, one hit per line.
            pos = self.text.find(pattern)
            while pos != -1:
                idx = bisect.bisect_right(self.starts, pos) - 1
                found.append(idx)
                if idx + 1 >= count:
                    break
                pos = self.text.find(pattern, self.starts[idx + 1])
            return found
        rx = re.compile(_bre_to_python(pattern), re.MULTILINE)
        last = -1
        for m in rx.finditer(self.text):
            idx = bisect.bisect_right(self.starts, m.start()) - 1
            if idx != last and idx < count:
                found.append(idx)
                last = idx
        return found

    def grep(self, pattern):
        return [self.lines[i] for i in self.matching(pattern)]

    def append(self, line):
        self.starts.append(len(self.text))
        self.lines.append(line)
        self.text += line + "\n"

    def contains(self, pattern):
        if pattern != "" and _BRE_PLAIN_RE.match(pattern):
            return pattern in self.text
        return bool(self.matching(pattern))


# ---------------------------------------------------------------------------
# Pipeline stages (named like the shell functions)
# ---------------------------------------------------------------------------

def bash_glob(pattern_dir):
    """bash `dir/*` under LC_ALL=C: sorted, no hidden files, literal if empty."""
    try:
        names = os.listdir(pattern_dir)
    except OSError:
        names = []
    names = sorted((n for n in names if not n.startswith(".")), key=os.fsencode)
    if not names:
        return [pattern_dir + "/*"]
    return [pattern_dir + "/" + n for n in names]


def run_tool(command):
    """Run a tool; return (stdout, stderr) bytes.  The exit status is ignored."""
    result = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    return result.stdout, result.stderr


def replay_stderr(data):
    if data:
        sys.stderr.flush()
        sys.stderr.buffer.write(data)
        sys.stderr.buffer.flush()


def collect_symbols(scan_paths):
    # The tools run concurrently (readelf and objdump of every file are
    # separate jobs), but the results are consumed strictly in file order:
    # syms, allsym, the Processing/Skipped lines and the tools' stderr text
    # (readelf's, then objdump's, per file) must come out exactly as if the
    # files were processed one after the other.
    # More than about 4 concurrent readelf runs got slower, not faster, when
    # measured (aarch64 container, 10 cores: 1.6 s with 4 workers, 2.7 s with
    # 6 or more; the many big mmapped libraries make the kernel the bottleneck).
    workers = min(os.cpu_count() or 1, MAX_TOOL_WORKERS)
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        jobs = {}
        for library_path in scan_paths:
            if os.path.isfile(library_path):
                jobs[library_path] = (
                    pool.submit(run_tool, ["readelf", "-s", "--wide", library_path]),
                    pool.submit(run_tool, ["objdump", "-T", library_path]))

        for library_path in scan_paths:
            print("Processing " + library_path)
            sys.stdout.flush()

            if library_path not in jobs:
                print("Skipped " + library_path)
                continue
            readelf_job, objdump_job = jobs.pop(library_path)   # free memory early

            # readelf -s --wide FILE >>syms
            readelf_out, readelf_err = readelf_job.result()
            replay_stderr(readelf_err)
            with open(SYMS_FILE, "ab") as f:
                f.write(readelf_out)
            del readelf_out

            # objdump -T FILE | grep GLIBC_ | sed ... | grep -v PRIVATE | column -t
            objdump_out, objdump_err = objdump_job.result()
            replay_stderr(objdump_err)
            write_lines(ALL_SYMBOLS_FILE, objdump_symbol_lines(objdump_out), "a")


def objdump_symbol_lines(objdump_stdout):
    """The `column -t` lines for the GLIBC_ symbols of an `objdump -T` output."""
    compact = []
    for line in split_lines(objdump_stdout.decode(ENC)):
        if "GLIBC_" not in line:
            continue
        # sed 's/\(.*\)GLIBC_//; s/)//'
        line = line[line.rindex("GLIBC_") + len("GLIBC_"):]
        line = line.replace(")", "", 1)
        if "PRIVATE" in line:
            continue
        compact.append(line)
    return column_t(compact)


def extract_newer_symbols(max_minor):
    # grep @GLIBC_ syms | awk '{print $8}' | sed ... | awk (> max_minor) | column -t
    pairs = []
    for line in grep_lines(SYMS_FILE, "@GLIBC_"):
        field = awk_field(awk_fields(line), 8)
        # sed 's/@\+/ /; /GLIBC_P/d; s/GLIBC_//'
        field = re.sub("@+", " ", field, count=1)
        if "GLIBC_P" in field:
            continue
        field = field.replace("GLIBC_", "", 1)
        fields = awk_fields(field)
        first, second = awk_field(fields, 1), awk_field(fields, 2)
        if awk_compare(awk_version_minor(second), max_minor) > 0:
            pairs.append(first + " " + second)
    write_lines(NEW_SYMBOLS_FILE, column_t(pairs))


def new_symbol_names():
    # awk '{print $1}' glibc2.4.syms | while read -r symbol_name
    return [read_vars(awk_field(awk_fields(line), 1), 1)[0]
            for line in read_lines(NEW_SYMBOLS_FILE)]


def collect_superseded_symbols():
    allsym = LineSet(read_lines(ALL_SYMBOLS_FILE))
    found = {}      # symbol name -> its matching lines, as the sed leaves them
    out = []
    for symbol_name in new_symbol_names():
        if symbol_name not in found:
            # sed '/2\.4/d'
            found[symbol_name] = [l for l in allsym.grep(symbol_name)
                                  if "2.4" not in l]
        out.extend(found[symbol_name])
    write_lines(SUPERSEDED_SYMBOLS_FILE, out)


def build_filtered_symbol_list(max_minor):
    # Every `sort | uniq` below is a sort of the distinct lines: the file has
    # far more lines than distinct ones, so deduplicate first.
    swapped = set()
    for line in set(read_lines(SUPERSEDED_SYMBOLS_FILE)):
        f = awk_fields(line)
        swapped.add(awk_field(f, 2) + "  " + awk_field(f, 1))
    merged = sort_v(swapped)
    merged += sort_v(set(read_lines(NEW_SYMBOLS_FILE)))
    write_lines(MERGED_SYMBOLS_FILE, merged)

    lines = sorted(set(merged))     # what the file just written contains
    swapped = []
    for line in lines:
        f = awk_fields(line)
        swapped.append(awk_field(f, 2) + "   " + awk_field(f, 1))
    lines = sort_plain(swapped)                       # sort -k2,1
    kept = []
    for line in lines:
        f = awk_fields(line)
        if awk_compare(awk_version_minor(awk_field(f, 1)), max_minor) <= 0:
            kept.append(awk_field(f, 1) + "  " + awk_field(f, 2))
    lines = sort_k2(column_t(kept))
    write_lines(FILTERED_SYMBOLS_FILE, uniq_skip_first_field(lines))


def append_brand_new_symbols():
    # The file grows while the loop runs, so later greps see earlier appends.
    base = LineSet(read_lines(FILTERED_SYMBOLS_FILE))
    appended = LineSet([])
    for symbol_name in new_symbol_names():
        if base.contains(symbol_name) or appended.contains(symbol_name):
            continue
        appended.append("DONT_USE_THIS_SYMBOL  " + symbol_name)
    write_lines(FILTERED_SYMBOLS_FILE, appended.lines, "a")


def write_full_symbol_log(max_minor, fcntl64_asm):
    selected_versions = {}
    rejected_reasons = {}
    log = []

    def log_symbol_decision(status, symbol_name, reason):
        log.append("%s: %s | %s" % (status, symbol_name, reason))

    for line in read_lines(FILTERED_SYMBOLS_FILE):
        entry_version, symbol_name = read_vars(line, 2)
        if symbol_name == "":
            continue
        if entry_version == "DONT_USE_THIS_SYMBOL":
            rejected_reasons[symbol_name] = (
                "no acceptable GLIBC version <= 2.%d found" % max_minor)
            continue
        selected_versions[symbol_name] = entry_version

    rejected_reasons["dl_iterate_phdr"] = "weak symbol excluded from generated output"

    limit = "2.%d" % max_minor
    # while read -r line_number entry_version symbol_name < <(nl -ba allsym)
    for number, line in enumerate(read_lines(ALL_SYMBOLS_FILE), 1):
        line_number, entry_version, symbol_name = read_vars(
            "%6d\t%s" % (number, line), 3)

        if symbol_name == "":
            log_symbol_decision("REJECTED", "allsym:%s (no symbol name)" % line_number,
                                "line has no symbol name")
            continue

        log_target = "allsym:%s %s@GLIBC_%s" % (line_number, symbol_name, entry_version)

        if symbol_name == "fcntl64":
            log_symbol_decision("REJECTED", log_target,
                                "replaced by hardcoded fcntl64 alias")
            continue

        if rejected_reasons.get(symbol_name, "") != "":
            log_symbol_decision("REJECTED", log_target, rejected_reasons[symbol_name])
            continue

        selected_version = selected_versions.get(symbol_name, "")

        if selected_version != "":
            if entry_version == selected_version:
                log_symbol_decision("ACCEPTED", log_target,
                                    "mapped to GLIBC_" + selected_version)
            elif version_leq(entry_version, limit):
                log_symbol_decision("REJECTED", log_target,
                                    "superseded by preferred GLIBC_" + selected_version)
            else:
                log_symbol_decision(
                    "REJECTED", log_target,
                    "newer symbol version remapped to GLIBC_" + selected_version)
            continue

        if version_leq(entry_version, limit):
            log_symbol_decision(
                "REJECTED", log_target,
                "version <= %s and not part of the generated remap set" % limit)
        else:
            log_symbol_decision("REJECTED", log_target,
                                "newer symbol missing an explicit remap decision")

    log_symbol_decision("ACCEPTED", "hardcoded fcntl64 alias", fcntl64_asm)
    write_lines(SYMS_LOG_FILE, log)


def build_asm_list(fcntl64_asm):
    # column -t filtered | awk '{ print "__asm__(\".symver " $2 "," $2 "@GLIBC_" $1 "\");" }'
    asm = []
    for line in column_t(read_lines(FILTERED_SYMBOLS_FILE)):
        f = awk_fields(line)
        asm.append('__asm__(".symver %s,%s@GLIBC_%s");'
                   % (awk_field(f, 2), awk_field(f, 2), awk_field(f, 1)))

    # Replace the first fcntl64 line by the hardcoded alias, drop further ones,
    # append the alias if there was none.
    prefix = '__asm__(".symver fcntl64,'
    merged = []
    done = False
    for line in asm:
        if line.startswith(prefix):
            if not done:
                merged.append(fcntl64_asm)
                done = True
            continue
        merged.append(line)
    if not done:
        merged.append(fcntl64_asm)
    write_lines(MERGED_SYMBOLS_FILE, merged)

    # sed 's/__asm__("\.symver dl_iterate_phdr.*//'
    rx = re.compile(r'__asm__\("\.symver dl_iterate_phdr.*')
    write_lines(FILTERED_SYMBOLS_FILE,
                [rx.sub("", line, count=1) for line in merged])


def write_header(header_file):
    with open(header_file, "w", encoding=ENC, newline="") as f:
        f.write(HEADER_TEXT)
    write_lines(header_file, read_lines(FILTERED_SYMBOLS_FILE), "a")
    os.remove(FILTERED_SYMBOLS_FILE)


def assert_fcntl64_symbol(header_file, fcntl64_asm):
    # The header must contain exactly one fcntl64 line: the hardcoded alias.
    matching = [l for l in read_lines(header_file) if "symver fcntl64," in l]
    count = len(matching)
    line = "\n".join(matching).rstrip("\n")   # $(...) strips trailing newlines

    if count != 1 or line != fcntl64_asm:
        sys.stderr.write(
            "Test failed: %s must contain exactly one fcntl64 line equal to: %s\n"
            % (header_file, fcntl64_asm))
        sys.exit(1)


def main():
    os.environ["LC_ALL"] = "C"

    arch = os.environ.get("BUILDLIST_ARCH") or platform.machine()
    config = CONFIGS.get(arch)
    if config is None:
        sys.stderr.write("Unsupported architecture: %s (supported: x86_64, aarch64)\n"
                         % arch)
        sys.exit(1)

    host = config["host"]
    scan_paths = bash_glob("/lib") + bash_glob("/lib/" + host)
    max_minor = config["max_minor"]
    header_file = config["header_file"]
    fcntl64_asm = config["fcntl64_asm"]

    remove_if_present(SYMS_FILE)
    remove_if_present(ALL_SYMBOLS_FILE)
    remove_if_present(SYMS_LOG_FILE)

    collect_symbols(scan_paths)
    extract_newer_symbols(max_minor)
    collect_superseded_symbols()
    build_filtered_symbol_list(max_minor)
    append_brand_new_symbols()
    write_full_symbol_log(max_minor, fcntl64_asm)
    build_asm_list(fcntl64_asm)
    write_header(header_file)
    assert_fcntl64_symbol(header_file, fcntl64_asm)


if __name__ == "__main__":
    main()
