#!/usr/bin/env python3
"""M2: DAP debug adapter for Mad Pascal on the Commander X16 (Box16 fork).

Speaks the Debug Adapter Protocol on stdio (launched by the VSCode
extension in this repo) and the VICE binary monitor to the Box16 fork.
Reuses the proven pieces: pasmap.py (M0 source map) and the monitor
framing from binmon.py (M1). The monitor and DAP layers are byte-for-byte
the sibling X16_Prog8Debugger adapter -- only the source-map provider
(pasmap instead of p8map) and the variable naming/scoping differ, because
those are the only Mad-Pascal-specific parts.

Launch config (see package.json for the schema):
    program     .pas source file (the map is keyed to it)
    cwd         directory mp was run from; default: the program's parent
                dir or its parent if the program sits in examples/
    buildDir    default <cwd>/build
    asm/prg     default <buildDir>/<stem>.a65 / .prg
    box16/rom   default: this repo's emulator\\ build + rom
    stopOnEntry break on the program's first mapped statement
    port/host   monitor endpoint (default 127.0.0.1:6502)
    scale       Box16 window scale (default 1)
"""

import json
import os
import queue
import socket
import struct
import subprocess
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import binmon
from binmon import (CMD_ADVANCE, CMD_AUTOSTART, CMD_CHECKPOINT_DELETE,
                    CMD_CHECKPOINT_SET, CMD_EXIT, CMD_MEMORY_GET,
                    CMD_MEMORY_SET, CMD_PING, CMD_REGISTERS_GET, CMD_RESET,
                    CMD_UNTIL_RETURN, EVENT_ID, RESP_CHECKPOINT_INFO,
                    RESP_RESUMED, RESP_STOPPED)
from binmon import REG_PC, parse_registers
import pasmap
from pasmap import TYPE_SIZES

REPO = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
DEF_BOX16 = os.path.join(REPO, "emulator", "box16.exe")
DEF_ROM = os.path.join(REPO, "emulator", "rom.bin")

THREAD_ID = 1
STEP_CAP = 5000
LOG = os.environ.get("MADPASCAL_DAP_LOG")


def log(msg):
    if LOG:
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(msg + "\n")


class ThreadedMonitor:
    """binmon framing with a dedicated reader thread: responses are routed
    to waiting callers by request id, events go to the shared work queue
    as ('mon', rtype, err, body)."""

    def __init__(self, host, port, work_queue):
        self.sock = socket.create_connection((host, port), timeout=5)
        self.sock.settimeout(0.2)
        self.work = work_queue
        self.next_id = 1
        self.pending = {}
        self.closed = False
        self.reader = threading.Thread(target=self._read_loop, daemon=True)
        self.reader.start()

    def close(self):
        self.closed = True
        try:
            self.sock.close()
        except OSError:
            pass

    def _read_loop(self):
        buf = b""
        while not self.closed:
            try:
                chunk = self.sock.recv(4096)
                if not chunk:
                    break
                buf += chunk
            except socket.timeout:
                continue
            except OSError:
                break
            while len(buf) >= 12:
                stx, api, body_len = struct.unpack_from("<BBI", buf, 0)
                if stx != binmon.STX or api != binmon.API:
                    log(f"monitor: bad frame header {buf[:2].hex()}")
                    return
                total = 12 + body_len
                if len(buf) < total:
                    break
                rtype, err, rid = struct.unpack_from("<BBI", buf, 6)
                body = buf[12:total]
                buf = buf[total:]
                if rid == EVENT_ID:
                    self.work.put(("mon", rtype, err, body))
                elif rid in self.pending:
                    self.pending.pop(rid).put((rtype, err, body))

    def command(self, cmd, body=b"", timeout=5.0):
        rq = queue.Queue(maxsize=1)
        req_id = self.next_id
        self.next_id += 1
        self.pending[req_id] = rq
        frame = struct.pack("<BBIIB", binmon.STX, binmon.API,
                            len(body), req_id, cmd) + body
        self.sock.sendall(frame)
        try:
            rtype, err, rbody = rq.get(timeout=timeout)
        except queue.Empty:
            self.pending.pop(req_id, None)
            raise TimeoutError(f"monitor command {cmd:#04x} timed out")
        if err != 0:
            raise binmon.MonitorError(f"command {cmd:#04x} -> error {err:#04x}")
        return rbody

    def ping(self):
        self.command(CMD_PING)

    def memory_get(self, start, end):
        body = struct.pack("<BHHBH", 0, start, end, 0, 0)
        rbody = self.command(CMD_MEMORY_GET, body)
        (n,) = struct.unpack_from("<H", rbody, 0)
        return rbody[2:2 + n]

    def memory_set(self, start, data):
        body = struct.pack("<BHHBH", 0, start, start + len(data) - 1, 0, 0)
        self.command(CMD_MEMORY_SET, body + bytes(data))

    def checkpoint_set(self, start, end=None, op=4, temporary=False,
                       bank=None):
        end = start if end is None else end
        body = struct.pack("<HHBBBBB", start, end, 1, 1, op, int(temporary), 0)
        if bank is not None:
            body += struct.pack("<H", bank)
        rbody = self.command(CMD_CHECKPOINT_SET, body)
        (cp_num,) = struct.unpack_from("<I", rbody, 0)
        return cp_num

    def checkpoint_delete(self, cp_num):
        self.command(CMD_CHECKPOINT_DELETE, struct.pack("<I", cp_num))

    def resume(self):
        self.command(CMD_EXIT)

    def advance(self, step_over=False, count=1):
        self.command(CMD_ADVANCE, struct.pack("<BH", int(step_over), count))

    def until_return(self):
        self.command(CMD_UNTIL_RETURN)

    def reset_paused(self):
        self.command(CMD_RESET, b"\x00")

    def registers(self):
        return parse_registers(self.command(CMD_REGISTERS_GET, b"\x00"))

    def sp(self):
        """65C02 stack pointer (0x00..0xff). Deeper calls -> lower SP, so
        the step engine uses it to tell a descent (into a callee) from a
        return (back to the caller)."""
        return self.registers().get(4, 0) & 0xff

    def autostart(self, prg_path):
        name = str(prg_path).encode()
        self.command(CMD_AUTOSTART, bytes([1, 0, 0, len(name)]) + name)


class Adapter:
    def __init__(self):
        self.work = queue.Queue()
        self.seq = 0
        self.out_lock = threading.Lock()
        self.mon = None
        self.box16 = None
        self.smap = None
        self.cfg = {}
        self.cwd = None
        self.breakpoints = {}
        self.entry_cp = None
        self.stopped_pc = None
        self.stop_reason = "pause"
        self.launch_req = None
        self.running = True

    def _send(self, msg):
        data = json.dumps(msg).encode("utf-8")
        with self.out_lock:
            sys.stdout.buffer.write(
                b"Content-Length: " + str(len(data)).encode() + b"\r\n\r\n" + data)
            sys.stdout.buffer.flush()
        log(f"-> {msg.get('type')} {msg.get('command') or msg.get('event')}")

    def send_response(self, request, body=None, success=True, message=None):
        self.seq += 1
        msg = {"seq": self.seq, "type": "response",
               "request_seq": request["seq"], "command": request["command"],
               "success": success}
        if body is not None:
            msg["body"] = body
        if message:
            msg["message"] = message
        self._send(msg)

    def send_event(self, event, body=None):
        self.seq += 1
        msg = {"seq": self.seq, "type": "event", "event": event}
        if body is not None:
            msg["body"] = body
        self._send(msg)

    def output(self, text, category="console"):
        self.send_event("output", {"category": category, "output": text + "\n"})

    def stdin_loop(self):
        stream = sys.stdin.buffer
        while True:
            headers = b""
            while not headers.endswith(b"\r\n\r\n"):
                ch = stream.read(1)
                if not ch:
                    self.work.put(("dap-eof",))
                    return
                headers += ch
            length = 0
            for line in headers.decode().split("\r\n"):
                if line.lower().startswith("content-length:"):
                    length = int(line.split(":")[1])
            data = stream.read(length)
            try:
                self.work.put(("dap", json.loads(data)))
            except ValueError:
                log(f"bad DAP payload: {data[:200]!r}")

    def wait_mon(self, rtype, timeout=30.0):
        deferred = []
        deadline = time.monotonic() + timeout
        try:
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError(f"monitor event {rtype:#04x} timed out")
                try:
                    item = self.work.get(timeout=remaining)
                except queue.Empty:
                    continue
                if item[0] == "mon":
                    _, etype, err, body = item
                    if etype == rtype:
                        return err, body
                else:
                    deferred.append(item)
        finally:
            for item in deferred:
                self.work.put(item)

    def wait_stopped(self, timeout=30.0):
        err, body = self.wait_mon(RESP_STOPPED, timeout)
        (pc,) = struct.unpack_from("<H", body, 0)
        return pc

    def entry_source(self, entry):
        f = entry["file"]
        path = f if os.path.isabs(f) else os.path.normpath(os.path.join(self.cwd, f))
        return {"name": os.path.basename(path), "path": path}

    def frame_name(self, pc=None):
        """Enclosing procedure/function name for a PC, from the .lab proc
        table. `MAIN` (the program body) shows as 'main'. Library procs
        keep their unit-qualified tail (e.g. 'ScreenPut')."""
        if pc is None:
            pc = self.stopped_pc
        proc = self.smap.pc_to_proc(pc) if pc is not None else None
        if proc is None:
            return "(program)"
        if proc["scope"] == "MAIN":
            return "main"
        return proc["name"] + "()"

    def report_stop(self, pc, reason):
        self.stopped_pc = pc
        self.stop_reason = reason
        self.send_event("stopped", {"reason": reason, "threadId": THREAD_ID,
                                    "allThreadsStopped": True})

    def handle(self, req):
        cmd = req["command"]
        handler = getattr(self, "req_" + cmd, None)
        log(f"<- {cmd}")
        if handler is None:
            self.send_response(req, success=True)
            return
        try:
            handler(req)
        except Exception as e:
            log(f"ERROR in {cmd}: {e!r}")
            self.send_response(req, success=False, message=str(e))

    def req_initialize(self, req):
        self.send_response(req, {
            "supportsConfigurationDoneRequest": True,
            "supportsTerminateRequest": True,
            "supportTerminateDebuggee": True,
            "supportsSetVariable": True,
            "supportsEvaluateForHovers": True,
        })

    def req_launch(self, req):
        a = req.get("arguments", {})
        self.cfg = a
        program = a["program"]
        stem = os.path.splitext(os.path.basename(program))[0]
        prog_dir = os.path.dirname(os.path.abspath(program))
        default_cwd = (os.path.dirname(prog_dir)
                       if os.path.basename(prog_dir).lower() == "examples"
                       else prog_dir)
        self.cwd = a.get("cwd") or default_cwd
        build = a.get("buildDir") or os.path.join(self.cwd, "build")
        asm = a.get("asm") or os.path.join(build, stem + ".a65")
        prg = a.get("prg") or os.path.join(build, stem + ".prg")
        box16 = a.get("box16") or DEF_BOX16
        rom = a.get("rom") or DEF_ROM

        for path, what in ((asm, "generated assembly (build first!)"),
                           (prg, "program"), (box16, "Box16 fork"), (rom, "rom")):
            if not os.path.isfile(path):
                raise FileNotFoundError(f"{what} not found: {path}")

        self.smap, _, summary = pasmap.generate(asm, source_root=self.cwd)
        self.output(f"source map: {summary}")

        port = int(a.get("port") or 6502)
        host = a.get("host") or "127.0.0.1"
        try:
            socket.create_connection((host, port), timeout=0.3).close()
            raise RuntimeError(
                f"port {port} is already in use -- a Box16 from an earlier "
                "session is probably still running; close it and retry")
        except OSError:
            pass
        cmdline = [box16, "-ignore_ini", "-binarymonitor", "-rom", rom,
                   "-prg", os.path.abspath(prg), "-run",
                   "-scale", str(a.get("scale") or 1)]
        self.output("launching Box16 ...")
        self.box16 = subprocess.Popen(cmdline, cwd=os.path.dirname(box16),
                                      stdout=subprocess.DEVNULL,
                                      stderr=subprocess.DEVNULL)
        deadline = time.monotonic() + 25
        while True:
            try:
                self.mon = ThreadedMonitor(host, port, self.work)
                break
            except OSError:
                if time.monotonic() > deadline:
                    raise TimeoutError("Box16 monitor port never opened")
                time.sleep(0.5)
        self.mon.ping()

        # VS64-proven attach: RESET holds the machine paused at the reset
        # vector and re-arms the -prg boot injection, so breakpoints get
        # installed before any program code runs.
        self.mon.reset_paused()
        self.prg = prg

        self.launch_req = req
        self.send_event("initialized")

    def req_setBreakpoints(self, req):
        a = req["arguments"]
        path = a["source"]["path"]
        wanted = [bp.get("line") for bp in a.get("breakpoints", [])]
        old = self.breakpoints.pop(path, {})
        for cp in old.values():
            try:
                self.mon.checkpoint_delete(cp)
            except Exception as e:
                log(f"checkpoint_delete: {e!r}")
        result, current = [], {}
        for line in wanted:
            entry = (self.smap.line_to_entry(os.path.basename(path), line)
                     or self.smap.next_mapped_line(os.path.basename(path), line))
            if entry is None:
                result.append({"verified": False, "line": line,
                               "message": "no code for this line"})
                continue
            cp = self.mon.checkpoint_set(entry["addr"])
            current[entry["line"]] = cp
            result.append({"verified": True, "line": entry["line"]})
        self.breakpoints[path] = current
        self.send_response(req, {"breakpoints": result})

    def req_configurationDone(self, req):
        # `// $break` directives baked into the source (map-collected),
        # armed automatically like the Prog8 sibling's %breakpoint.
        if self.cfg.get("syncBreakpoints", True):
            for addr in self.smap.breakpoints:
                self.mon.checkpoint_set(addr)
                e = self.smap.addr_to_entry(addr)
                where = f"{e['file']}:{e['line']}" if e else f"${addr:04x}"
                self.output(f"$break armed at {where}")
        if self.cfg.get("stopOnEntry"):
            first = min(self.smap.entries, key=lambda e: e["addr"])
            self.entry_cp = self.mon.checkpoint_set(first["addr"],
                                                    temporary=True)
        self.send_response(req)
        if self.launch_req is not None:
            self.send_response(self.launch_req)
            self.launch_req = None
        self.mon.resume()
        self.output(f"running {os.path.basename(self.prg)}")

    def req_threads(self, req):
        self.send_response(req, {"threads": [{"id": THREAD_ID, "name": "65C02"}]})

    def req_stackTrace(self, req):
        frames = []
        if self.stopped_pc is not None:
            entry = self.smap.addr_to_entry(self.stopped_pc)
            if entry is not None:
                frame = {"id": 1, "name": self.frame_name(self.stopped_pc),
                         "line": entry["line"], "column": 1,
                         "source": self.entry_source(entry)}
                frames.append(frame)
            else:
                frames.append({"id": 1, "name": f"${self.stopped_pc:04x}",
                               "line": 0, "column": 0})
        self.send_response(req, {"stackFrames": frames,
                                 "totalFrames": len(frames)})

    # -- variables (M3) ----------------------------------------------------
    # Mad Pascal allocates statically, so a variable is (name, scope, addr,
    # type, count) straight from the map. Reads are BATCHED into contiguous
    # MEMORY_GET spans (the X16_BasicDebugger lesson).

    LOCALS_REF, GLOBALS_REF = 1001, 1002

    @staticmethod
    def var_size(v):
        return TYPE_SIZES.get(v["type"], 2) * v["count"]

    @staticmethod
    def display_name(v):
        return v["name"]

    def current_var_scopes(self):
        """-> (locals, globals, block_name) for the stopped location.

        The current procedure comes from the .lab proc table (PC -> proc
        scope, e.g. MAIN.MOVESPRITE). Locals are the variables in exactly
        that scope; globals are the program-level variables (scope MAIN).
        In the program body itself there are no separate locals."""
        proc = (self.smap.pc_to_proc(self.stopped_pc)
                if self.stopped_pc is not None else None)
        proc_scope = proc["scope"] if proc else None
        locs = ([v for v in self.smap.variables if v["scope"] == proc_scope]
                if proc_scope and proc_scope != "MAIN" else [])
        globs = [v for v in self.smap.variables if v["scope"] == "MAIN"]
        name = proc["name"].lower() if proc else "main"
        return locs, globs, name

    def read_var_block(self, variables):
        out = {}
        svars = sorted(variables, key=lambda v: v["addr"])
        i = 0
        while i < len(svars):
            start = svars[i]["addr"]
            end = start + self.var_size(svars[i]) - 1
            j = i + 1
            while j < len(svars):
                aa = svars[j]["addr"]
                ee = aa + self.var_size(svars[j]) - 1
                if aa - end <= 32 and ee - start < 256:
                    end = max(end, ee)
                    j += 1
                else:
                    break
            data = self.mon.memory_get(start, end)
            for k in range(i, j):
                off = svars[k]["addr"] - start
                out[id(svars[k])] = data[off:off + self.var_size(svars[k])]
            i = j
        return out

    @staticmethod
    def format_value(v, raw):
        def scalar(data, vtype):
            if vtype in ("byte", "word", "cardinal", "char"):
                n = int.from_bytes(data, "little")
                if vtype == "char" and len(data) == 1:
                    return f"'{chr(n)}' (${n:02x})" if 32 <= n < 127 else f"${n:02x}"
                return f"{n} (${n:0{len(data) * 2}x})"
            if vtype in ("shortint", "smallint", "integer"):
                return str(int.from_bytes(data, "little", signed=True))
            if vtype == "boolean":
                return "true" if data[0] else "false"
            if vtype == "pointer":
                n = int.from_bytes(data, "little")
                return f"${n:04x}"
            return "$" + data.hex()

        size = TYPE_SIZES.get(v["type"], 2)
        if v["count"] > 1:
            elems = [scalar(raw[i * size:(i + 1) * size], v["type"]).split()[0]
                     for i in range(min(v["count"], 32))]
            tail = ", ..." if v["count"] > 32 else ""
            return "[" + ", ".join(elems) + tail + "]"
        return scalar(raw, v["type"])

    def req_scopes(self, req):
        locs, globs, block = self.current_var_scopes()
        self._vars_by_ref = {}
        scopes = []
        if locs:
            self._vars_by_ref[self.LOCALS_REF] = locs
            scopes.append({"name": "Locals", "presentationHint": "locals",
                           "variablesReference": self.LOCALS_REF,
                           "expensive": False})
        if globs:
            self._vars_by_ref[self.GLOBALS_REF] = globs
            scopes.append({"name": f"Globals ({block})",
                           "variablesReference": self.GLOBALS_REF,
                           "expensive": False})
        self.send_response(req, {"scopes": scopes})

    def req_variables(self, req):
        variables = getattr(self, "_vars_by_ref", {}).get(
            req["arguments"]["variablesReference"], [])
        raws = self.read_var_block(variables)
        body = []
        for v in variables:
            typ = v["type"] + (f"[{v['count']}]" if v["count"] > 1 else "")
            body.append({"name": self.display_name(v),
                         "value": self.format_value(v, raws[id(v)]),
                         "type": typ,
                         "memoryReference": f"0x{v['addr']:04x}",
                         "variablesReference": 0})
        self.send_response(req, {"variables": body})

    def find_variable(self, ref, name):
        for v in getattr(self, "_vars_by_ref", {}).get(ref, []):
            if self.display_name(v) == name:
                return v
        return None

    @staticmethod
    def parse_int(text):
        t = text.strip().lower()
        if t in ("true", "false"):
            return 1 if t == "true" else 0
        if t.startswith("$"):
            return int(t[1:], 16)
        if t.startswith("0x"):
            return int(t, 16)
        if t.startswith("%"):
            return int(t[1:], 2)
        return int(t, 10)

    def req_setVariable(self, req):
        a = req["arguments"]
        v = self.find_variable(a["variablesReference"], a["name"])
        if v is None or v["count"] > 1:
            raise ValueError(f"cannot set {a['name']}")
        size = TYPE_SIZES.get(v["type"], 2)
        value = self.parse_int(a["value"]) & ((1 << (8 * size)) - 1)
        self.mon.memory_set(v["addr"], value.to_bytes(size, "little"))
        raw = self.mon.memory_get(v["addr"], v["addr"] + size - 1)
        self.send_response(req, {"value": self.format_value(v, raw)})

    def req_evaluate(self, req):
        a = req["arguments"]
        expr = a.get("expression", "").strip()
        # Watch/hover names are what the user typed, in Pascal case; the
        # map's names come from the MADS .lab and are UPPERCASE. Mad Pascal
        # is case-insensitive, so match case-insensitively. The lookup
        # prefers the current proc's locals, then program globals, then any
        # variable in the map (so a watch on another proc's global-ish var
        # still resolves) -- the last mirrors what the panes would show.
        if self.stopped_pc is None or self.mon is None:
            # VSCode re-evaluates watches while running; there's nothing to
            # read then. Report empty rather than an error to avoid a red
            # watch row.
            self.send_response(req, {"result": "", "variablesReference": 0})
            return
        name = expr.split(".")[-1].strip().lower()
        locs, globs, _ = self.current_var_scopes()
        v = (next((v for v in locs if v["name"].lower() == name), None)
             or next((v for v in globs if v["name"].lower() == name), None)
             or next((v for v in self.smap.variables
                      if v["name"].lower() == name), None))
        if v is None:
            self.send_response(req, success=False,
                               message=f"unknown variable: {expr}")
            return
        raw = self.mon.memory_get(v["addr"],
                                  v["addr"] + self.var_size(v) - 1)
        self.send_response(req, {"result": self.format_value(v, raw),
                                 "type": v["type"],
                                 "variablesReference": 0})

    def req_continue(self, req):
        self.stopped_pc = None
        self.send_response(req, {"allThreadsContinued": True})
        self.mon.resume()

    def _current_line(self, pc):
        e = self.smap.addr_to_entry(pc)
        if e is None:
            return None
        return (e["file"], e["line"])

    def _advance(self, step_over):
        self.mon.advance(step_over=step_over)
        self.wait_mon(RESP_RESUMED, 10)
        return self.wait_stopped(60)

    def _is_user_line(self, pc):
        """pc sits on a line of a real user source FILE (an openable .pas),
        not a library unit. Mad Pascal's library units appear in the map
        under a bare unit name like 'X16SCREEN' (no path/extension); F11
        should step over calls into those, only descending into the user's
        own procedures."""
        e = self.smap.addr_to_entry(pc)
        if e is None:
            return False
        f = e["file"]
        if f.lower().endswith((".pas", ".pp", ".inc")):
            return True
        # a bare unit name (no separator, no extension) is a library unit
        return ("\\" in f or "/" in f) and "." in os.path.basename(f)

    def _line_range(self, pc):
        """Byte span [start, end) of the source line containing pc, from the
        map's entry addresses (the next entry's address bounds this one)."""
        addrs = self.smap._addrs
        import bisect
        i = bisect.bisect_right(addrs, pc) - 1
        if i < 0:
            return None
        start = addrs[i]
        end = addrs[i + 1] if i + 1 < len(addrs) else (self.smap.code_end or start + 3)
        return start, end

    def _user_call_target(self, pc):
        """If the current source line contains a `jsr` (opcode $20) into a
        USER procedure, return that proc's entry address, else None.

        The Box16 fork steps whole source lines in-core (it auto-loads the
        `.dbj`), so a single ADVANCE executes any calls on the line without
        stopping inside them -- instruction-level step-in is impossible.
        Instead, F11 finds the user call statically and breaks at its
        target. Only the user's own procedures count; a line that only
        calls library/RTL routines has no user target and F11 falls back to
        F10 (plain line step)."""
        rng = self._line_range(pc)
        if rng is None:
            return None
        start, end = rng
        try:
            code = self.mon.memory_get(start, max(start, end - 1))
        except Exception as e:
            log(f"_user_call_target read: {e!r}")
            return None
        i = 0
        while i + 2 < len(code):
            if code[i] == 0x20:                      # JSR abs
                target = code[i + 1] | (code[i + 2] << 8)
                proc = self.smap.pc_to_proc(target)
                if proc is not None and self._is_user_line(target):
                    return target
                i += 3
            else:
                i += 1
        return None

    def _step_line(self, start):
        """Advance whole source lines until we land on a user .pas line that
        differs from `start`. Shared by F10 and by F11's fallback."""
        pc = self.stopped_pc
        for _ in range(STEP_CAP):
            pc = self._advance(step_over=True)
            here = self._current_line(pc)
            if here is not None and here != start and self._is_user_line(pc):
                break
        return pc

    def _step(self, req, step_over):
        start = self._current_line(self.stopped_pc)
        self.send_response(req)
        if not step_over:
            # F11: if this line calls one of the user's own procedures, run
            # to that procedure's entry (the fork's line-stepping can't stop
            # inside a callee, so we break at it explicitly). Otherwise F11
            # behaves exactly like F10 -- step to the next line.
            target = self._user_call_target(self.stopped_pc)
            if target is not None:
                # Break at the callee's entry. Also guard the line's end
                # address: if the call is conditional and not taken this
                # pass, we stop there instead of running away.
                rng = self._line_range(self.stopped_pc)
                cps = [self.mon.checkpoint_set(target, temporary=True)]
                if rng is not None:
                    cps.append(self.mon.checkpoint_set(rng[1], temporary=True))
                self.mon.resume()
                pc = self.wait_stopped(60)
                for cp in cps:
                    try:
                        self.mon.checkpoint_delete(cp)
                    except Exception:
                        pass
                # if we landed at the line-end guard (call not taken),
                # continue as a normal line step from there
                if not self._is_user_line(pc) or self.smap.pc_to_proc(pc) is None \
                        or pc == (rng[1] if rng else -1):
                    self.stopped_pc = pc
                    if self._current_line(pc) == start:
                        pc = self._step_line(start)
                self.report_stop(pc, "step")
                return
        pc = self._step_line(start)
        self.report_stop(pc, "step")

    def req_next(self, req):
        self._step(req, step_over=True)

    def req_stepIn(self, req):
        self._step(req, step_over=False)

    def req_stepOut(self, req):
        self.send_response(req)
        pc = self.stopped_pc
        for _ in range(20):
            self.mon.until_return()
            self.wait_mon(RESP_RESUMED, 10)
            pc = self.wait_stopped(60)
            if self._current_line(pc) is not None:
                break
        self.report_stop(pc, "step")

    def req_pause(self, req):
        self.send_response(req)
        self.mon.checkpoint_set(0x0000, 0xFFFF, temporary=True)

    def req_disconnect(self, req):
        self.shutdown()
        self.send_response(req)
        self.running = False

    def req_terminate(self, req):
        self.shutdown()
        self.send_response(req)
        self.send_event("terminated")

    def shutdown(self):
        if self.mon is not None:
            try:
                for per_file in self.breakpoints.values():
                    for cp in per_file.values():
                        self.mon.checkpoint_delete(cp)
                self.mon.resume()
            except Exception as e:
                log(f"shutdown: {e!r}")
            self.mon.close()
            self.mon = None
        if self.box16 is not None:
            self.box16.terminate()
            try:
                self.box16.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.box16.kill()
            self.box16 = None

    def on_mon_event(self, rtype, err, body):
        if rtype == RESP_STOPPED:
            (pc,) = struct.unpack_from("<H", body, 0)
            reason = "breakpoint"
            if self.entry_cp is not None:
                entry = min(self.smap.entries, key=lambda e: e["addr"])
                if pc == entry["addr"]:
                    reason = "entry"
                self.entry_cp = None
            self.report_stop(pc, reason)

    def run(self):
        threading.Thread(target=self.stdin_loop, daemon=True).start()
        while self.running:
            item = self.work.get()
            if item[0] == "dap":
                self.handle(item[1])
            elif item[0] == "mon":
                self.on_mon_event(item[1], item[2], item[3])
            elif item[0] == "dap-eof":
                self.shutdown()
                break


if __name__ == "__main__":
    Adapter().run()
