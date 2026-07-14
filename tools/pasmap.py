#!/usr/bin/env python3
"""M0: Mad Pascal source map generator -- .pas line <-> machine address.

Mad Pascal embeds source-line markers in its generated MADS assembly:
whenever the source line changes during code generation the compiler
writes a comment

    ; optimize OK (<file>), line = N
    ; optimize FAIL ('<arg>', <file>), line = N

(see the compiler's Optimize.pas). These are the equivalent of prog8c's
`; source: file:NN` comments and give asm line -> .pas line. The MADS
listing (mads ... -l) gives asm line -> address. This tool joins the two
into a JSON table:

    { "addr": 0x0836, "file": "examples\\bounce.pas", "line": 68,
      "asm_line": 100, "text": "..." }

and resolves variable addresses from the MADS label table (mads ... -t,
a .lab file: bank / value / name columns).

The join is done in a SINGLE stream: the MADS listing echoes each .a65
line -- both the `; optimize ... line = N` comment lines AND the
assembled rows (address + code + source). pasmap walks the listing top to
bottom, tracking the current (file, .pas line) from the latest marker,
and assigns the first emitting row after each marker to that line. No
fragile cross-file line-number matching -- if the listing lacks a real
one, pasmap regenerates it by running MADS itself.

Usage:
    python pasmap.py build\bounce.a65 [--list build\bounce.lst]
                     [--lab build\bounce.lab] [--out build\bounce.pasmap.json]
                     [--dump]

It also scans the .pas sources for `// $break` directives (Mad Pascal's
analog of Prog8's %breakpoint) and records their resolved addresses so
the adapter can arm them at launch.

Also importable: SourceMap.load(json_path), .addr_to_entry(pc),
.line_to_entry(file, line), .next_mapped_line(file, line); the loaded map
carries .breakpoints (the $break addresses).

NOTE (unverified): the MADS listing/label column regexes below are
written from the MADS docs, not a live build. If a real build's listing
or .lab differs, adjust LISTING_ROW_RE / LAB_ROW_RE -- the tool raises
MapError with the offending context rather than emitting a wrong map.
"""

import argparse
import bisect
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile

# Mad Pascal source-line marker in the .a65 (see module docstring):
#   ; optimize OK (examples\bounce.pas), line = 68
#   ; optimize FAIL ('lda', examples\bounce.pas), line = 68
SOURCE_RE = re.compile(
    r"\s*;\s*optimize\s+(?:OK|FAIL)\s*\((?:[^,]*,\s*)?([^)]+?)\),\s*line\s*=\s*(\d+)")

# MADS listing emitting row. The real format (mads 2.1.x, verified against
# a live x16 build) is:
#   <listing-line>  <ADDR>  <CODE bytes...>\t<source-text>
# e.g. "  1274 0B43 AD BF 15\t\t\tlda X". The leading decimal column is the
# .a65 line number MADS echoes; then a 4-hex address (optionally a "bank,"
# prefix on banked builds), then one or more 2-hex code bytes. Rows without
# code bytes -- labels ("0AF2  START"), equates ("= 014B  VLEN = ...") and
# .print echoes -- are NOT emitting rows and must not be matched.
LISTING_ROW_RE = re.compile(
    r"^\s*\d+\s+(?:[0-9A-Fa-f]{2},)?([0-9A-Fa-f]{4})[ \t]+"
    r"((?:[0-9A-Fa-f]{2}[ \t]+)+)")

# MADS label table (.lab) row: "<bank> <value> <name>". Value is 2-6 hex
# (X16 zero-page vars have 2-digit addresses); bank is 2 hex.
LAB_ROW_RE = re.compile(r"^\s*([0-9A-Fa-f]{2})\s+([0-9A-Fa-f]{2,6})\s+(\S+)")

# Source-embedded breakpoint directive: a `// $break` line comment in the
# .pas (Mad Pascal has no native %breakpoint, so we use a comment marker).
# The adapter arms these automatically at launch, like the Prog8 sibling's
# %breakpoint. Also accepts the block-comment forms { $break } / (* $break *).
BREAK_RE = re.compile(r"(?://|\{|\(\*)\s*\$break\b", re.IGNORECASE)

# Mad Pascal / MADS type sizes for variable formatting.
TYPE_SIZES = {"byte": 1, "shortint": 1, "boolean": 1, "char": 1,
              "word": 2, "smallint": 2, "integer": 4, "cardinal": 4,
              "pointer": 2, "real": 6, "single": 4}


def markers_in_asm(asm_path):
    """-> True if the .a65 carries any `; optimize ... line = N` markers.

    Used only as a friendly up-front check; the actual map is built from
    the MADS listing, which echoes both the marker comments and the
    addresses of the code they precede (see entries_from_listing)."""
    with open(asm_path, "r", encoding="utf-8", errors="replace") as f:
        return any(SOURCE_RE.match(line) for line in f)


def entries_from_listing(list_path):
    """Build source-map entries by scanning the MADS listing top to bottom.

    The listing echoes each .a65 line: the `; optimize ... line = N`
    marker comments AND the assembled rows (address + machine code +
    source text). We walk it once, tracking the current (file, .pas line)
    from the most recent marker, and assign the FIRST emitting row after
    each marker to that line. This is a single-stream join -- no fragile
    cross-file line-number matching -- so it is robust to listing layout
    as long as LISTING_ROW_RE finds the address column.

    -> [ {addr, file, line, text}, ... ] in address order (deduped: one
    entry per .pas line, at its first address)."""
    entries = []
    cur_file = cur_line = None
    seen = set()
    with open(list_path, "r", encoding="utf-8", errors="replace") as f:
        for line in f:
            mk = SOURCE_RE.search(line)
            if mk:
                cur_file, cur_line = mk.group(1).strip(), int(mk.group(2))
                continue
            row = LISTING_ROW_RE.match(line)
            if row and cur_line is not None:
                key = (cur_file, cur_line)
                if key in seen:
                    continue
                seen.add(key)
                addr = int(row.group(1), 16)
                text = line[row.end():].strip()
                entries.append({"addr": addr, "file": cur_file,
                                "line": cur_line, "text": text})
    return sorted(entries, key=lambda e: (e["addr"], e["line"]))


def listing_addresses(list_path):
    """-> sorted list of every emitting address (for code_end)."""
    addrs = []
    with open(list_path, "r", encoding="utf-8", errors="replace") as f:
        for line in f:
            if SOURCE_RE.search(line):
                continue
            m = LISTING_ROW_RE.match(line)
            if m:
                addrs.append(int(m.group(1), 16))
    return sorted(addrs)


def find_mads(explicit, asm_path):
    if explicit:
        return explicit
    found = shutil.which("mads")
    if found:
        return found
    d = os.path.dirname(os.path.abspath(asm_path))
    for _ in range(4):
        cand = os.path.join(d, "madpascal-sdk", "mads.exe")
        if os.path.isfile(cand):
            return cand
        d = os.path.dirname(d)
    return None


def reassemble_listing(mads, asm_path, workdir, base_include=None):
    """Run MADS to produce a listing + labels; -> (listing, prg, lab)."""
    lst = os.path.join(workdir, "pasmap.lst")
    prg = os.path.join(workdir, "pasmap.prg")
    lab = os.path.join(workdir, "pasmap.lab")
    cmd = [mads, os.path.abspath(asm_path), "-x", "-o:" + prg,
           "-l:" + lst, "-t:" + lab]
    if base_include:
        cmd.append("-i:" + base_include)
    r = subprocess.run(cmd, capture_output=True, text=True)
    if not os.path.isfile(lst):
        raise MapError(f"MADS failed ({r.returncode}):\n{r.stdout}\n{r.stderr}")
    return lst, prg, lab


def parse_lab(path):
    """-> {name: addr} from a MADS .lab label table (bank value name).

    Keeps ALL data-bank (00) labels (procedures, variables, equates); the
    callers split them. Skips FF* banks (proc/macro/struct type markers)."""
    labels = {}
    with open(path, "r", encoding="utf-8", errors="replace") as f:
        for line in f:
            m = LAB_ROW_RE.match(line)
            if m:
                bank, value, name = m.groups()
                if bank.upper().startswith("FF"):
                    continue
                labels[name] = int(value, 16)
    return labels


# a compiler-internal sub-label (loop/if targets like L_01DB / L_0291S,
# exits, var-data helpers) -- not a user procedure or variable
_INTERNAL_TAIL = re.compile(r"^(?:L_[0-9A-Fa-f]+[A-Za-z]?|@\w+)$")


def parse_procs(labels, code_start, code_end):
    """Extract Mad Pascal procedures/functions from the label table.

    A procedure is a MADS label `MAIN.<NAME>` whose value is a real CODE
    address -- inside the program's code image [code_start, code_end) --
    and whose final component is an identifier, not an internal `L_xxxx`
    jump target or an `@exit` helper. This range test is what separates
    procedures from the flood of same-named compile-time constants MADS
    also lists (BLACK=$0, SPR_PX=$10, ...) and from the KERNAL entry
    equates ($ffxx): those fall outside the code image.

    -> sorted list of {name, scope, addr, end}, each proc's end = the next
    proc's start so pc_to_proc is a range lookup. `MAIN` (the program
    body) is the outermost frame."""
    procs = []
    for name, addr in labels.items():
        if not name.startswith("MAIN"):
            continue
        if not (code_start <= addr < code_end):
            continue
        parts = name.split(".")
        tail = parts[-1]
        if len(parts) > 1 and _INTERNAL_TAIL.match(tail):
            continue
        if "@" in name:
            continue
        procs.append({"name": tail, "scope": name, "addr": addr})
    # de-dup identical addresses (keep the shortest/topmost scope name)
    by_addr = {}
    for p in sorted(procs, key=lambda p: (p["addr"], len(p["scope"]))):
        by_addr.setdefault(p["addr"], p)
    procs = sorted(by_addr.values(), key=lambda p: p["addr"])
    for i, p in enumerate(procs):
        p["end"] = procs[i + 1]["addr"] if i + 1 < len(procs) else code_end
    return procs


def parse_variables(asm_path, labels, data_origin):
    """Collect the program's real (memory-backed) variables from the label
    table, split into globals (scope MAIN) and per-procedure locals.

    Only labels in the DATA segment (addr >= data_origin) are variables;
    everything below that is code (procedures, jump targets) or a
    compile-time constant folded to a small immediate. Compiler internals
    (`@...`, `L_xxxx`, unit re-exports) are skipped. Scope is the dotted
    prefix, so `MAIN.X` is a program global and `MAIN.DRAWBOX.C` is a
    local of DRAWBOX. Type/size come from the .a65 declaration when
    available (default: word)."""
    # Type + element-count hints from the .a65 data declarations.
    # e.g. "MAIN.X\t.word ..." / "MAIN.BUF\t.ds 256" / "... .byte".
    type_by_name, count_by_name = {}, {}
    decl_re = re.compile(
        r"^([A-Za-z_][\w.]*)\s+\.(byte|word|ds|dw|db)\b\s*(.*)$")
    with open(asm_path, "r", encoding="utf-8", errors="replace") as f:
        for line in f:
            m = decl_re.match(line)
            if not m:
                continue
            name, directive, rest = m.group(1), m.group(2), m.group(3)
            if directive in ("byte", "db"):
                type_by_name[name] = "byte"
            elif directive in ("word", "dw"):
                type_by_name[name] = "word"
            elif directive == "ds":       # reserved bytes -> array
                rest = rest.split(";")[0].strip()
                try:
                    count_by_name[name] = int(rest, 0)
                    type_by_name[name] = "byte"
                except ValueError:
                    pass

    variables = []
    for name, addr in labels.items():
        # A variable lives in the data segment: at or above DATAORIGIN and
        # below the KERNAL/ROM window ($C000). This drops folded constants
        # (small values), KERNAL entry equates ($ffxx) and float-ROM
        # helpers ($bbxx) that the .lab also lists under MAIN.*.
        if not (data_origin <= addr < 0xC000):
            continue
        if not name.startswith("MAIN"):
            continue
        tail = name.split(".")[-1]
        if "@" in name or "_" == tail[:1] or _INTERNAL_TAIL.match(tail):
            continue
        scope, disp = (name.rsplit(".", 1) if "." in name else ("", name))
        variables.append({"name": disp, "scope": scope, "addr": addr,
                          "type": type_by_name.get(name, "word"),
                          "count": count_by_name.get(name, 1)})
    return variables


def find_breakpoints(entries, source_root):
    """Scan the mapped .pas files for `// $break` directives and resolve
    each to a code address, so the adapter can arm them at launch (the
    Mad Pascal analog of Prog8's %breakpoint).

    A directive on line L arms at the address of L if L is a mapped
    statement, else at the next mapped statement (a directive typically
    sits on its own comment line just above the code it guards).
    Duplicate addresses are collapsed."""
    sm = SourceMap(entries)
    files = sorted({e["file"] for e in entries})
    addrs = set()
    for fname in files:
        path = fname if os.path.isabs(fname) else os.path.join(source_root, fname)
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as f:
                lines = f.readlines()
        except OSError:
            continue
        base = os.path.basename(fname)
        for n, text in enumerate(lines, 1):
            if BREAK_RE.search(text):
                entry = (sm.line_to_entry(base, n)
                         or sm.next_mapped_line(base, n))
                if entry is not None:
                    addrs.add(entry["addr"])
    return sorted(addrs)


_IDENT_RE = re.compile(r"[A-Za-z_]\w*")


def source_identifier_case(entries, source_root):
    """Build {UPPERCASE -> original-case} for every identifier written in
    the .pas sources.

    MADS is case-insensitive, so the .lab uppercases every name -- procs
    (MOVESPRITE) and variables (X, BLIP) alike. The programmer wrote them
    in Pascal case (MoveSprite, x, blip), which is what they see in the
    editor and type into the Watch window. Scanning the sources for the
    original spelling lets the panes and watches use it. First spelling
    seen wins; comments/strings are close enough to ignore for casing."""
    case = {}
    for fname in {e["file"] for e in entries}:
        path = fname if os.path.isabs(fname) else os.path.join(source_root, fname)
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as f:
                for line in f:
                    # drop // and { } comment text, then $hex / %bin / char
                    # literals, so `$0C` doesn't donate a bogus 'C' spelling
                    # and shadow the real `c` variable declaration
                    line = re.sub(r"//.*|\{[^}]*\}", "", line)
                    line = re.sub(r"\$[0-9A-Fa-f]+|%[01]+|'[^']*'", " ", line)
                    for tok in _IDENT_RE.findall(line):
                        case.setdefault(tok.upper(), tok)
        except OSError:
            continue
    return case


def apply_source_case(items, case):
    """Rewrite each item's 'name' to its original source casing when known."""
    for it in items:
        it["name"] = case.get(it["name"].upper(), it["name"])
    return items


def write_dbj(entries, code_end, out_path):
    """Emit an Oscar64-style .dbj line table next to the PRG for the Box16
    fork's in-core whole-line stepping (same format the Prog8 debugger
    writes). Objects: {"start": N, "end": M, "source": S, "line": L}."""
    by_addr = {}
    for e in sorted(entries, key=lambda e: (e["addr"], e["line"])):
        by_addr[e["addr"]] = e
    addrs = sorted(by_addr)
    with open(out_path, "w", encoding="utf-8") as f:
        f.write('{"lines": [\n')
        for i, a in enumerate(addrs):
            end = addrs[i + 1] if i + 1 < len(addrs) else code_end + 1
            e = by_addr[a]
            f.write('\t{"start": %d, "end": %d, "source": "%s", "line": %d}\n'
                    % (a, end, e["file"].replace("\\", "/"), e["line"]))
        f.write(']}\n')
    return len(addrs)


class SourceMap:
    """Lookup helper over the generated entries (used by tools + the DAP
    adapter). API identical to the Prog8 debugger's SourceMap so the
    adapter is source-map-provider-agnostic."""

    def __init__(self, entries, code_end=None, variables=None,
                 breakpoints=None, procs=None):
        self.code_end = code_end
        self.variables = variables or []
        self.breakpoints = breakpoints or []
        self.procs = sorted(procs or [], key=lambda p: p["addr"])
        self.entries = sorted(entries, key=lambda e: (e["addr"], e["line"]))
        self._by_addr = {}
        for e in self.entries:
            # for PC display prefer the last entry at an address
            self._by_addr[e["addr"]] = e
        self._addrs = sorted(self._by_addr)
        self._proc_addrs = [p["addr"] for p in self.procs]

    @classmethod
    def load(cls, json_path):
        with open(json_path, "r", encoding="utf-8") as f:
            d = json.load(f)
            return cls(d["entries"], d.get("code_end"), d.get("variables"),
                       d.get("breakpoints"), d.get("procs"))

    def pc_to_proc(self, pc):
        """-> the proc {name, scope, addr, end} whose address range contains
        pc, or None. Procs are contiguous so a simple range check works."""
        i = bisect.bisect_right(self._proc_addrs, pc) - 1
        if i < 0:
            return None
        p = self.procs[i]
        return p if pc < p.get("end", self.code_end or pc + 1) else None

    def addr_to_entry(self, pc):
        if self.code_end is not None and pc > self.code_end:
            return None
        i = bisect.bisect_right(self._addrs, pc) - 1
        return self._by_addr[self._addrs[i]] if i >= 0 else None

    def _file_matches(self, entry_file, file_suffix):
        return entry_file.replace("/", "\\").lower().endswith(
            file_suffix.replace("/", "\\").lower())

    def line_to_entry(self, file_suffix, line):
        for e in self.entries:
            if e["line"] == line and self._file_matches(e["file"], file_suffix):
                return e
        return None

    def next_mapped_line(self, file_suffix, line):
        best = None
        for e in self.entries:
            if e["line"] >= line and self._file_matches(e["file"], file_suffix):
                if best is None or e["line"] < best["line"]:
                    best = e
        return best


class MapError(Exception):
    pass


def generate(asm, listing=None, lab=None, out=None, mads=None,
             source_root=None, base_include=None):
    """Build the map for a Mad Pascal build and write the JSON.

    -> (SourceMap, out_path, summary). Raises MapError on failure. Used by
    the CLI below and by the DAP adapter at launch time."""
    base = os.path.splitext(asm)[0]
    listing = listing or (base + ".lst")
    lab = lab or (base + ".lab")
    out = out or (base + ".pasmap.json")
    if source_root is None:
        source_root = os.path.dirname(os.path.dirname(os.path.abspath(asm)))

    if not markers_in_asm(asm):
        raise MapError(
            "no '; optimize ... line = N' markers found in the .a65 -- was "
            "it produced by Mad Pascal with optimization comments enabled?")

    # The map is built from the MADS listing, which echoes both the marker
    # comments and the addresses of the code they precede. Regenerate it if
    # one wasn't supplied.
    if not os.path.isfile(listing):
        mads_exe = find_mads(mads, asm)
        if not mads_exe:
            raise MapError("no listing found and MADS was not located; pass "
                           "--list or put mads on PATH / in madpascal-sdk\\")
        with tempfile.TemporaryDirectory() as workdir:
            listing, _prg, lab_gen = reassemble_listing(
                mads_exe, asm, workdir, base_include)
            if os.path.isfile(lab_gen) and not os.path.isfile(lab):
                lab = lab_gen
            entries = entries_from_listing(listing)
            addrs = listing_addresses(listing)
    else:
        entries = entries_from_listing(listing)
        addrs = listing_addresses(listing)

    if not addrs:
        raise MapError(
            f"no address rows parsed from {listing}; the MADS listing "
            "format may differ from the assumed layout (see pasmap.py "
            "LISTING_ROW_RE)")
    if not entries:
        raise MapError(
            "the listing had addresses but no '; optimize ... line = N' "
            "markers in it -- MADS may be suppressing comment lines from the "
            "listing; run mads with comments echoed, or supply --list from a "
            "listing that includes them")

    labels = parse_lab(lab) if os.path.isfile(lab) else {}
    code_end = max(addrs) + 3
    # DATAORIGIN separates code from the variable-data segment; without it
    # (no .lab) fall back to code_end so only clearly-data labels are vars.
    data_origin = labels.get("DATAORIGIN", code_end)
    code_start = min(addrs)
    procs = parse_procs(labels, code_start, data_origin)
    variables = parse_variables(asm, labels, data_origin)
    # MADS uppercases every name; restore the programmer's Pascal casing so
    # the panes and Watch window show/accept names as written in the .pas.
    case = source_identifier_case(entries, source_root)
    apply_source_case(procs, case)
    apply_source_case(variables, case)
    breakpoints = find_breakpoints(entries, source_root)

    with open(out, "w", encoding="utf-8") as f:
        json.dump({"version": 1, "asm": asm, "code_end": code_end,
                   "data_origin": data_origin, "entries": entries,
                   "procs": procs, "variables": variables,
                   "breakpoints": breakpoints}, f, indent=1)

    spans = write_dbj(entries, code_end, base + ".dbj")

    files = sorted({e["file"] for e in entries})
    summary = (f"{len(entries)} mapped statements across {len(files)} "
               f"file(s), {len(procs)} procs, {len(variables)} variables"
               f"{', $break x' + str(len(breakpoints)) if breakpoints else ''}"
               f", {spans} dbj spans")
    return SourceMap(entries, code_end, variables, breakpoints, procs), \
        out, summary


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("asm", help="Mad Pascal-generated .a65 (with ; optimize "
                    "... line = N markers)")
    ap.add_argument("--list", dest="listing",
                    help="MADS listing (default: <asm>.lst next to the asm)")
    ap.add_argument("--lab", help="MADS label table (default: <asm>.lab)")
    ap.add_argument("--out", help="output JSON (default: <asm>.pasmap.json)")
    ap.add_argument("--mads", help="mads executable (default: PATH, then a "
                    "madpascal-sdk\\mads.exe found above the asm)")
    ap.add_argument("--base", help="MADS base include dir (-i:), used only "
                    "when re-assembling for a listing")
    ap.add_argument("--source-root", help="directory the asm's source paths "
                    "are relative to (default: the asm's parent's parent)")
    ap.add_argument("--dump", action="store_true", help="print the full table")
    args = ap.parse_args()

    try:
        smap, out, summary = generate(args.asm, args.listing, args.lab,
                                      args.out, args.mads, args.source_root,
                                      args.base)
    except MapError as e:
        sys.exit(str(e))

    print(summary)
    print(f"wrote {out}")
    if args.dump:
        for e in smap.entries:
            print(f"${e['addr']:04x}  {e['file']}:{e['line']:<4} {e['text']}")


if __name__ == "__main__":
    main()
