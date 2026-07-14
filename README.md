# X16 Mad Pascal Debugger

**Goal: source-level debugging of [Mad Pascal](https://github.com/tebe6502/Mad-Pascal)
programs on the Commander X16 in VSCode** — breakpoints on `.pas` lines,
step, inspect — using the emulator infrastructure already proven by
[x16_CDebugger](https://github.com/vinej/x16_CDebugger) (six toolchains)
and the sibling
[X16_Prog8Debugger](https://github.com/vinej/X16_Prog8Debugger), whose
pattern this project follows one-to-one:

```
VSCode ──DAP──► custom debug adapter ──VICE binary monitor (TCP 6502)──► Box16 fork
```

The debug adapter, the monitor transport, and the whole DAP layer are the
**same source-map-agnostic code** as the Prog8 debugger. Only the
toolchain-facing piece — the source-map generator that turns a Mad Pascal
build into a `.pas line ↔ address` table — is new. That is deliberate:
X16_Prog8Debugger's charter always intended *one DAP adapter with
pluggable source-map providers*, and this repo is the Mad Pascal provider.

Status: **working end to end.** A full F5 session against a real Box16 —
build, launch, breakpoints, step over/into/out, call stack, and the
Locals / Globals / Watch panes — is verified live (2026-07-14). See
"What is and isn't verified" below for the details.

## The Mad Pascal toolchain

Mad Pascal compiles in two steps (like cc65 or Prog8): the compiler emits
MADS assembly, and MADS assembles the PRG. Getting it onto the X16 also
needs the x16_library spliced into the generated `.a65`, so the real
pipeline (run by `build.ps1`) is:

```
mp   -target:x16 -ipath:madpascal-sdk\lib -ipath:units examples\bounce.pas
     -> examples\bounce.a65   (STACKWIDTH shrunk, x16lib injected in place)
mads build\bounce.a65 -x -i:binding\compat -i:madpascal-sdk\base
     -i:binding -i:binding\x16lib -o:build\bounce.prg
     -l:build\bounce.lst -t:build\bounce.lab
```

* `mp` is the **Mad Pascal** compiler. The Commander X16 target
  (`-target:x16`) is the
  [MADRAFi fork](https://github.com/MADRAFi/Mad-Pascal/tree/x16); upstream
  [tebe6502/Mad-Pascal](https://github.com/tebe6502/Mad-Pascal) ships
  c64/c4p/neo/raw targets only.
* `mads` is the [Mad Assembler](https://mads.atari8.info/) — a 6502/65C02/
  65816 cross-assembler. `-l` writes a listing (address per line), `-t` a
  `.lab` label table; both feed the source map.

`build.ps1` runs both steps and drops the `.a65` / `.prg` / `.lst` / `.lab`
in `build\` (also what the `madpascal: build` VSCode task runs). The
x16_library injection (the zero-page and symbol-clash handling) is
described in the "Toolchain" section below.

## The source map — the key feasibility fact

A source-level debugger needs `.pas line ↔ machine address`. Mad Pascal
gives both halves:

* The compiler embeds **source-line markers** in its generated `.a65`
  assembly. Whenever the source line changes during code generation it
  writes a comment
  `; optimize OK (<file>), line = N` (or `; optimize FAIL (…, <file>),
  line = N`) — the moral equivalent of prog8c's `; source: file:NN`.
  This is confirmed in the Mad Pascal compiler source (`Optimize.pas`).
  → asm line ↔ `.pas` line.
* The **MADS listing** (`mads … -l`) gives an address for each assembled
  line → asm line ↔ address.
* Joining them yields the map — the moral equivalent of Oscar64's `.dbj`
  or DWARF's line table. `tools\pasmap.py` writes it as
  `<name>.pasmap.json` (and an Oscar64-style `<name>.dbj` for the fork's
  in-core line stepping).

The **MADS label table** (`mads … -t`, a `.lab` file: bank / value / name
columns) resolves variable addresses for the Variables panes.

## The VSCode extension

The repo doubles as a VSCode extension (no build step, no npm — the debug
adapter is Python). It contributes:

* **Debugging** (`type: "madpascal"`): F5 builds via the
  `madpascal: build` task, launches the Box16 fork with the PRG,
  regenerates the source map, and attaches over the binary monitor.
  Breakpoints on `.pas` lines (auto-adjusted to the next statement); step
  over (F10), step into (F11) and step out; stop-on-entry; call-stack line
  highlight; and **Locals / Globals / Watch** panes with hover-evaluate
  and set-value. Uses the fork's VS64 attach semantics: `CMD_RESET` holds
  the machine paused and re-arms the `-prg` boot injection, so breakpoints
  arm before the program starts.
  * **Step into (F11)** enters your own procedures and functions. Because
    the Box16 fork steps whole source lines in-core (it can't halt inside
    a callee), the adapter scans the current line's machine code for a
    `jsr` into one of your procedures and breaks at its entry. A line that
    only calls library/runtime routines has nothing to enter, so F11 there
    behaves like F10 — it steps to the next line.
  * **Variables** come from the MADS label table: program-level `var`s
    show under Globals, a procedure's locals under Locals (scoped by the
    call stack). Names are shown in the original Pascal casing, and the
    Watch window resolves them case-insensitively.
* **Language support for `.pas`**: syntax highlighting (TextMate grammar
  incl. Mad Pascal inline-assembly `asm … end` blocks with 65C02
  opcodes), comment/bracket configuration, and completions for keywords,
  types, and the common runtime units.

### Breakpoints

Two ways to stop the program:

* **Gutter breakpoints** — click the left margin of any `.pas` line (the
  extension declares `.pas` breakpoint-capable). They are set/cleared
  live over the monitor; a click on a line with no generated code is
  auto-adjusted to the next statement.
* **Source-embedded `// $break` directives** — put `// $break` on its own
  comment line in the source (block-comment forms `{ $break }` and
  `(* $break *)` work too). Mad Pascal has no native breakpoint keyword,
  so this comment marker is the analog of the Prog8 sibling's
  `%breakpoint`: `pasmap.py` resolves each to the address of the next
  statement, and the adapter **arms them automatically at launch**. The
  `$break` token is highlighted by the grammar so it stands out.
  Disable auto-arming with `"syncBreakpoints": false` in the launch
  config. `examples\bounce.pas` carries one in `MoveSprite`.

Install (junction the repo into the extensions folder and restart
VSCode):

```powershell
New-Item -ItemType Junction `
  -Path "$env:USERPROFILE\.vscode\extensions\vinej.x16-madpascal-debug" `
  -Target c:\quartus\projects\X16_MadPascalDebugger
```

Then open this folder in VSCode, open `examples\bounce.pas`, click
breakpoints in the gutter, and press **F5** (config in
`.vscode\launch.json`).

**Performance — in-core line stepping:** `pasmap.py` also writes a `.dbj`
line table next to the PRG. The Box16 fork auto-loads `<prg>.dbj` and
executes each ADVANCE as a *whole source line inside the emulator core*
(the line-granular stepping added for Oscar64/VS64, reused here): one
monitor round-trip per step instead of one per instruction, and
library/ROM code is ground through in-core without touching the wire.
Step-into is layered on top of this (the `jsr`-scan described above),
since the fork cannot stop *inside* a callee mid-line. Variable-scope
reads are batched into contiguous MEMORY_GET spans for the same reason —
both lessons imported from the Prog8 / X16_BasicDebugger fork work.

## Tools

- `tools\pasmap.py` — **M0**: builds the `.pas line ↔ address` map from a
  Mad Pascal build. Parses the `; optimize … line = N` markers in the
  `.a65` (asm ↔ `.pas` line) and joins them against a MADS listing (asm ↔
  address); reads variable addresses from the `.lab` label table. Output:
  `<name>.pasmap.json` + `<name>.dbj` next to the build.

  ```
  python tools\pasmap.py build\bounce.a65 [--dump]
  ```

- `tools\binmon.py` — the VICE binary-monitor client library (framing
  from the shared `box16-src\test\binmon_test.py`; supports the fork's
  bank-aware checkpoints). Copied from the Prog8 debugger; this is the
  transport the DAP adapter reuses.

- `tools\step_probe.py` — **M1**: sets an exec checkpoint on a `.pas`
  line's address, waits for the hit, round-trips PC → line, then steps
  until the mapped line changes. `--launch` starts Box16 itself.

  ```
  python tools\step_probe.py --launch --line 60
  ```

- `tools\dap_adapter.py` — **M2/M3**: the DAP debug adapter
  (launch/breakpoints/step/variables). The monitor transport and DAP
  framing are shared with the Prog8 debugger; the Mad-Pascal-specific
  parts are the `pasmap` source map, the `.lab` proc/variable scoping, and
  the `jsr`-scan step-into.

## Toolchain (gitignored)

The compiler, assembler, X16 library sources, and emulator are copied
into the repo but **not committed** — they're third-party. All of these
come from the sibling **`x16_MadPascal`** project (the working Mad Pascal
→ X16 build this debugger sits on top of); the emulator is the Box16 fork
shared with the other X16 debuggers.

| Folder | What | Where it comes from |
| --- | --- | --- |
| `madpascal-sdk\` | `bin\mp.exe` + `lib\` + `base\` | [`x16_MadPascal`](https://github.com/vinej/x16_MadPascal) (built from [MADRAFi/Mad-Pascal `x16`](https://github.com/MADRAFi/Mad-Pascal/tree/x16)) |
| `mads-sdk\` | `mads.exe` | [Mad-Assembler releases](https://github.com/tebe6502/Mad-Assembler/releases) |
| `binding\` | `x16lib\`, `compat\`, `x16lib_link.asm` — the x16_library MADS binding spliced into the `.a65` | `x16_MadPascal\binding` |
| `units\` | Mad Pascal `.pas` units (`x16vera`, `x16sprite`, …) | `x16_MadPascal\units` |
| `emulator\` | `box16.exe` (+ DLLs, `icons.png`) and `rom.bin` | the [Box16 fork](https://github.com/vinej/box16/tree/binary-monitor) — copy from a sibling X16 debugger's `emulator\` |

**The build is not a plain `mp` + `mads`.** Getting Mad Pascal onto the
X16 needs the x16_library spliced into the generated `.a65` (zero-page
and symbol-clash fixes), so `build.ps1` here is the proven `x16_MadPascal`
pipeline with the debugger's `-l`/`-t` outputs added:

```
mp   -target:x16 -ipath:madpascal-sdk\lib -ipath:units examples\bounce.pas
     -> examples\bounce.a65   (STACKWIDTH shrunk, x16lib injected in place)
mads build\bounce.a65 -x -i:binding\compat -i:madpascal-sdk\base
     -i:binding -i:binding\x16lib -o:build\bounce.prg
     -l:build\bounce.lst -t:build\bounce.lab
```

Build the test program into `build\` with `build.ps1` (also what the
`madpascal: build` task runs):

```
powershell -NoProfile -ExecutionPolicy Bypass -File build.ps1 -Source examples\bounce.pas
```

Verified on this machine (2026-07-14): `examples\bounce.pas` builds to a
17 KB `build\bounce.prg`, and `tools\pasmap.py build\bounce.a65` produces
54 mapped statements + the `.dbj`, with the `// $break` resolving to
`bounce.pas:100`.

## What is and isn't verified

**Verified live on this machine (2026-07-14), against a real Mad Pascal
build running in the Box16 fork:**

* the full build pipeline (`build.ps1`) — `examples\bounce.pas` →
  `build\bounce.prg` (17 KB);
* the source map — `pasmap.py` parses the real `.a65` / `.lst` / `.lab`
  (54 mapped statements, the program's variables + procedures, the
  `// $break` directive resolving to `bounce.pas:100`);
* a full F5 debug session: launch, gutter breakpoints and `// $break`,
  **step over (F10)**, **step into (F11)** entering a user procedure and
  falling back to F10 on a library-only line, step out, call-stack line
  highlight, and the **Locals / Globals / Watch** panes reading the right
  values in the right scope.

**Known limitations / future work:**

* **Multi-unit debugging** — stepping/variables across a Mad Pascal `uses`
  unit pair isn't packaged as an example/test yet.
* **Library source** — calls into the bundled x16_library units are
  stepped *over* (their source isn't opened); only your own `.pas`
  procedures are entered.
* `test\dap_smoke.py` automates a headless session against a real Box16;
  re-run it after adapter changes.

## Milestones

- [x] **Pattern port** — repo scaffold, VSCode extension (debugger
  contribution + `.pas` grammar/completions), `build.ps1`, `.vscode`
  tasks/launch, and the Python tools, all cloned from X16_Prog8Debugger.
- [x] **M0 — source map generator** (`tools\pasmap.py`): the `.a65`
  markers + MADS listing joined into a `.pas line ↔ address` table, with a
  proc table and variable scopes from the `.lab`. Verified against the
  real build.
- [x] **M1 — stepping** — breakpoints hit, PC maps back to the line, step
  over/into/out work at source level (verified live).
- [x] **M2 — the DAP adapter** (`tools\dap_adapter.py`): launch,
  breakpoints, stepping, PC→line highlight, `.pas` syntax + completions.
- [x] **M3 — variables**: Locals + Globals scopes (from the `.lab` proc
  table), original-case names, hover evaluate, set-value, Watch, batched
  MEMORY_GET reads.
- [ ] **M4 — polish**: multi-unit (`uses`) programs and banked checkpoints
  remain future work.

## Test program

`examples\bounce.pas` — the Mad Pascal port of the shared bounce demo
(from `x16_MadPascal`), the same demo every toolchain in the ecosystem
uses, so debugger behavior is directly comparable. It drives the
x16_library (VERA, sprites, PSG, IRQ) for the hardware and keeps the game
logic in plain Pascal, and carries a `// $break` in `MoveSprite`.
Multi-unit (`uses`) debugging is future work — it needs a small
self-contained unit pair that builds against this toolchain.

## References

- [Mad Pascal](https://github.com/tebe6502/Mad-Pascal) — the compiler
  (upstream). [MADRAFi X16 fork](https://github.com/MADRAFi/Mad-Pascal/tree/x16)
  — the `-t x16` target.
- [Mad Assembler (MADS)](https://mads.atari8.info/) — listing and label
  output.
- [X16_Prog8Debugger](https://github.com/vinej/X16_Prog8Debugger) — the
  sibling project whose adapter this repo reuses.
- [vinej/box16 `binary-monitor`](https://github.com/vinej/box16/tree/binary-monitor)
  — the emulator fork.
