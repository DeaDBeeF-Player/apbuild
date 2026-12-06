#!/bin/bash

# Build a header that forces selected symbols to older GLIBC versions.
# One script for i686, x86_64 and aarch64 (replaces buildlist.<arch>).
#
# YOU MUST RUN THIS SCRIPT ON A SYSTEM WITH THE LATEST GLIBC AVAILABLE.
# The generated list blacklists symbols newer than GLIBC 2.<max_minor>.
#
# All files are written into the current directory. In addition to the header
# a log (syms.log) is written with one line per line of allsym, so the whole
# decision process can be compared between runs/versions of this script.
#
# The architecture is taken from "uname -m"; set BUILDLIST_ARCH to override it
# (for testing).

export LC_ALL=C

arch="${BUILDLIST_ARCH:-$(uname -m)}"

# Per-architecture configuration.
# "Processing"/"Skipped" lines are printed for all architectures (the original
# i686 script was quiet; printing them there too is harmless and simpler).
case "$arch" in
    i686)
        host="i386-linux-gnu"
        scan_paths=(/lib/"$host"/*)
        max_minor=3
        header_file="apsymbols.h.i686"
        # NOTE: this value for i686 is as requested by the owner and is
        # unverified: the i386 glibc has fcntl@GLIBC_2.0, not 2.2.5.
        fcntl64_asm='__asm__(".symver fcntl64,fcntl@GLIBC_2.2.5");'
        ;;
    x86_64)
        host="x86_64-linux-gnu"
        scan_paths=(/lib/* /lib/"$host"/*)
        max_minor=17
        header_file="apsymbols.h.x86_64"
        fcntl64_asm='__asm__(".symver fcntl64,fcntl@GLIBC_2.2.5");'
        ;;
    aarch64)
        host="aarch64-linux-gnu"
        scan_paths=(/lib/* /lib/"$host"/*)
        max_minor=17
        header_file="apsymbols.h.aarch64"
        fcntl64_asm='__asm__(".symver fcntl64,fcntl@GLIBC_2.17");'
        ;;
    *)
        echo "Unsupported architecture: $arch (supported: i686, x86_64, aarch64)" >&2
        exit 1
        ;;
esac

syms_file="syms"
all_symbols_file="allsym"
new_symbols_file="glibc2.4.syms"
superseded_symbols_file="syms-to-header"
merged_symbols_file="output"
filtered_symbols_file="output2"
syms_log_file="syms.log"

remove_if_present() {
    local path="$1"

    if [ -e "$path" ]; then
        rm "$path"
    fi
}

log_symbol_decision() {
    local status="$1"
    local symbol_name="$2"
    local reason="$3"

    printf '%s: %s | %s\n' "$status" "$symbol_name" "$reason" >>"$syms_log_file"
}

version_leq() {
    local left="$1"
    local right="$2"

    [ "$(printf '%s\n%s\n' "$left" "$right" | sort -V | head -n 1)" = "$left" ]
}

collect_symbols() {
    local library_path

    for library_path in "${scan_paths[@]}"; do
        echo "Processing $library_path"

        if [ ! -f "$library_path" ]; then
            echo "Skipped $library_path"
            continue
        fi

        # Save the full symbol table for later filtering by symbol version.
        readelf -s --wide "$library_path" >>"$syms_file"

        # Save exported GLIBC symbols in a compact "version symbol" format.
        objdump -T "$library_path" \
            | grep "GLIBC_" \
            | sed 's/\(.*\)GLIBC_//; s/)//' \
            | grep -v PRIVATE \
            | column -t >>"$all_symbols_file"
    done
}

extract_newer_symbols() {
    # Keep only symbols whose GLIBC minor version is newer than 2.<max_minor>.
    grep @GLIBC_ "$syms_file" \
        | awk ' { print $8 } ' \
        | sed 's/@\+/ /; /GLIBC_P/d; s/GLIBC_//' \
        | awk -v max_minor="$max_minor" ' { split($2, Ver, "."); if (Ver[2] > max_minor) print $1 " " $2 } ' \
        | column -t >"$new_symbols_file"
}

collect_superseded_symbols() {
    # For each newly-versioned symbol, find older versions that still exist.
    awk '{print $1}' "$new_symbols_file" | while read -r symbol_name; do
        grep "$symbol_name" "$all_symbols_file"
    done | sed '/2\.4/d' >"$superseded_symbols_file"
}

build_filtered_symbol_list() {
    # Combine older matches with the newer-only symbol list, then keep the
    # latest acceptable version for each symbol up to GLIBC 2.<max_minor>.
    awk '{print $2 "  " $1 }' "$superseded_symbols_file" | sort -V | uniq >"$merged_symbols_file"
    sort -V "$new_symbols_file" | uniq >>"$merged_symbols_file"

    sort "$merged_symbols_file" \
        | uniq \
        | awk '{print $2 "   " $1}' \
        | sort -k2,1 \
        | awk -v max_minor="$max_minor" '{ split($1, Ver, "."); if (Ver[2] <= max_minor) print $1 "  " $2 }' \
        | column -t \
        | sort -k2 \
        | uniq -f1 >"$filtered_symbols_file"
}

append_brand_new_symbols() {
    # Mark symbols that have no older acceptable version at all.
    awk '{ print $1 }' "$new_symbols_file" | while read -r symbol_name; do
        if ! grep "$symbol_name" "$filtered_symbols_file" >/dev/null; then
            echo "DONT_USE_THIS_SYMBOL  $symbol_name" >>"$filtered_symbols_file"
        fi
    done
}

write_full_symbol_log() {
    local line_number
    local entry_version
    local symbol_name
    local log_target
    local selected_version

    declare -A selected_versions=()
    declare -A rejected_reasons=()

    : >"$syms_log_file"

    while read -r entry_version symbol_name; do
        [ -n "$symbol_name" ] || continue

        if [ "$entry_version" = "DONT_USE_THIS_SYMBOL" ]; then
            rejected_reasons["$symbol_name"]="no acceptable GLIBC version <= 2.${max_minor} found"
            continue
        fi

        selected_versions["$symbol_name"]="$entry_version"
    done <"$filtered_symbols_file"

    rejected_reasons["dl_iterate_phdr"]="weak symbol excluded from generated output"

    while read -r line_number entry_version symbol_name; do
        if [ -z "$symbol_name" ]; then
            # Keep the log complete: one entry for every line of allsym.
            log_symbol_decision "REJECTED" "allsym:${line_number} (no symbol name)" "line has no symbol name"
            continue
        fi

        log_target="allsym:${line_number} ${symbol_name}@GLIBC_${entry_version}"

        if [ "$symbol_name" = "fcntl64" ]; then
            log_symbol_decision "REJECTED" "$log_target" "replaced by hardcoded fcntl64 alias"
            continue
        fi

        if [ -n "${rejected_reasons[$symbol_name]}" ]; then
            log_symbol_decision "REJECTED" "$log_target" "${rejected_reasons[$symbol_name]}"
            continue
        fi

        selected_version="${selected_versions[$symbol_name]}"

        if [ -n "$selected_version" ]; then
            if [ "$entry_version" = "$selected_version" ]; then
                log_symbol_decision "ACCEPTED" "$log_target" "mapped to GLIBC_${selected_version}"
            elif version_leq "$entry_version" "2.${max_minor}"; then
                log_symbol_decision "REJECTED" "$log_target" "superseded by preferred GLIBC_${selected_version}"
            else
                log_symbol_decision "REJECTED" "$log_target" "newer symbol version remapped to GLIBC_${selected_version}"
            fi

            continue
        fi

        if version_leq "$entry_version" "2.${max_minor}"; then
            log_symbol_decision "REJECTED" "$log_target" "version <= 2.${max_minor} and not part of the generated remap set"
        else
            log_symbol_decision "REJECTED" "$log_target" "newer symbol missing an explicit remap decision"
        fi
    done < <(nl -ba "$all_symbols_file")

    log_symbol_decision "ACCEPTED" "hardcoded fcntl64 alias" "$fcntl64_asm"
}

build_asm_list() {
    # Replace the fcntl64 line in place by the hardcoded alias (further fcntl64
    # lines, if any, are dropped); if there was none, append it at the end.
    column -t "$filtered_symbols_file" \
        | awk '{ print "__asm__(\".symver " $2 "," $2 "@GLIBC_" $1 "\");" }' \
        | FCNTL64_ASM="$fcntl64_asm" awk '
            BEGIN { repl = ENVIRON["FCNTL64_ASM"]; done = 0 }
            index($0, "__asm__(\".symver fcntl64,") == 1 {
                if (!done) { print repl; done = 1 }
                next
            }
            { print }
            END { if (!done) print repl }
        ' >"$merged_symbols_file"

    # Remove dl_iterate_phdr because it is weak in the original script too.
    # (This leaves an empty line in the output, as in the original.)
    sed 's/__asm__("\.symver dl_iterate_phdr.*//' "$merged_symbols_file" >"$filtered_symbols_file"
}

write_header() {
    # The macro is on one line on purpose: the originals used an unquoted
    # heredoc, in which backslash-newline joins the lines.
    cat <<'HEADER_EOF' >"$header_file"
/* apbuild embedded metadata */
#define APBUILD_NOTE_METADATA(s)   __asm__(".section .metadata, \"MS\", @note, 1\n\t.string \"" s "\"\n\t.previous\n\t")

#ifdef APBUILD_VERSION
APBUILD_NOTE_METADATA("apbuild.version=" APBUILD_VERSION);
#endif

/* apbuild generated symbol exclusion list */
HEADER_EOF

    cat "$filtered_symbols_file" >>"$header_file"
    rm "$filtered_symbols_file"
}

assert_fcntl64_symbol() {
    # The header must contain exactly one fcntl64 line: the hardcoded alias.
    local count
    local line

    count=$(grep -c 'symver fcntl64,' "$header_file")
    line=$(grep 'symver fcntl64,' "$header_file")

    if [ "$count" != "1" ] || [ "$line" != "$fcntl64_asm" ]; then
        echo "Test failed: $header_file must contain exactly one fcntl64 line equal to: $fcntl64_asm" >&2
        exit 1
    fi
}

remove_if_present "$syms_file"
remove_if_present "$all_symbols_file"
remove_if_present "$syms_log_file"

collect_symbols
extract_newer_symbols
collect_superseded_symbols
build_filtered_symbol_list
append_brand_new_symbols
write_full_symbol_log
build_asm_list
write_header
assert_fcntl64_symbol
