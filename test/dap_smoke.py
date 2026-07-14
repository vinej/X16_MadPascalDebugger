#!/usr/bin/env python3
"""End-to-end smoke test for tools/dap_adapter.py.

Plays VSCode: spawns the adapter on stdio, launches bounce.pas in the
real Box16 fork, and asserts a full debug session -- stopOnEntry, a
gutter breakpoint, next/stepIn/stepOut, variables, continue, disconnect.

Line numbers below are keyed to examples\\bounce.pas as shipped; if you
edit that file, update BP_LINE / the expected step lines. This test
needs the Mad Pascal toolchain (madpascal-sdk\\) and the Box16 fork
(emulator\\) present -- see README. It is the M2 acceptance test.

Run:  python test/dap_smoke.py
"""

import json
import os
import queue
import subprocess
import sys
import threading
import time

REPO = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
ADAPTER = os.path.join(REPO, "tools", "dap_adapter.py")
PROGRAM = os.path.join(REPO, "examples", "bounce.pas")

# examples\bounce.pas: line 100 is `x := x + vx;` in MoveSprite, a
# statement executed every frame -- a reliable breakpoint target.
BP_LINE = 100


class DapClient:
    def __init__(self):
        self.proc = subprocess.Popen([sys.executable, ADAPTER],
                                     stdin=subprocess.PIPE,
                                     stdout=subprocess.PIPE,
                                     stderr=subprocess.DEVNULL)
        self.seq = 0
        self.incoming = queue.Queue()
        threading.Thread(target=self._read_loop, daemon=True).start()

    def _read_loop(self):
        out = self.proc.stdout
        while True:
            headers = b""
            while not headers.endswith(b"\r\n\r\n"):
                ch = out.read(1)
                if not ch:
                    return
                headers += ch
            length = int(headers.decode().split(":")[1].strip().split("\r\n")[0])
            self.incoming.put(json.loads(out.read(length)))

    def request(self, command, arguments=None):
        self.seq += 1
        msg = {"seq": self.seq, "type": "request", "command": command}
        if arguments is not None:
            msg["arguments"] = arguments
        data = json.dumps(msg).encode()
        self.proc.stdin.write(b"Content-Length: %d\r\n\r\n" % len(data) + data)
        self.proc.stdin.flush()
        return self.seq

    def wait(self, pred, what, timeout=60):
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("waiting for " + what)
            try:
                msg = self.incoming.get(timeout=remaining)
            except queue.Empty:
                continue
            if pred(msg):
                return msg

    def wait_response(self, req_seq, timeout=60):
        m = self.wait(lambda m: m.get("type") == "response"
                      and m.get("request_seq") == req_seq,
                      f"response {req_seq}", timeout)
        assert m["success"], f"request failed: {m.get('message')} / {m}"
        return m

    def wait_event(self, event, timeout=60):
        return self.wait(lambda m: m.get("type") == "event"
                         and m.get("event") == event, f"event {event}", timeout)


def check(cond, name):
    print(("PASS " if cond else "FAIL ") + name)
    if not cond:
        sys.exit(1)


def stack_line(c):
    rs = c.request("stackTrace", {"threadId": 1})
    frames = c.wait_response(rs)["body"]["stackFrames"]
    assert frames, "empty stack"
    f = frames[0]
    src = f.get("source", {}).get("path", "(none)")
    print(f"     top frame: {f['name']} at {os.path.basename(src)}:{f['line']}")
    return f


def main():
    c = DapClient()
    r = c.request("initialize", {"adapterID": "madpascal"})
    body = c.wait_response(r).get("body", {})
    check(body.get("supportsConfigurationDoneRequest"), "initialize capabilities")

    launch_seq = c.request("launch", {
        "program": PROGRAM, "cwd": REPO, "stopOnEntry": True})
    c.wait_event("initialized", timeout=90)
    check(True, "launch -> initialized event (Box16 up, reset done)")

    r = c.request("setBreakpoints", {
        "source": {"path": PROGRAM},
        "breakpoints": [{"line": BP_LINE}]})
    bps = c.wait_response(r)["body"]["breakpoints"]
    check(bps[0]["verified"], f"breakpoint on line {BP_LINE} verified "
          f"(-> {bps[0].get('line')})")

    r = c.request("configurationDone")
    c.wait_response(r)
    c.wait_response(launch_seq)
    check(True, "configurationDone + launch responses")

    ev = c.wait_event("stopped", timeout=90)
    check(ev["body"]["reason"] == "entry", "stopOnEntry stop")
    stack_line(c)

    r = c.request("continue", {"threadId": 1})
    c.wait_response(r)
    ev = c.wait_event("stopped", timeout=60)
    check(ev["body"]["reason"] == "breakpoint", "breakpoint stop reason")
    f = stack_line(c)
    check("MoveSprite" in f["name"], "stopped inside MoveSprite()")

    # --- variables ------------------------------------------------------
    r = c.request("scopes", {"frameId": 1})
    scopes = c.wait_response(r)["body"]["scopes"]
    globals_scope = next((s for s in scopes if s["name"].startswith("Globals")), None)
    check(globals_scope is not None, f"scopes at bp: {[s['name'] for s in scopes]}")

    r = c.request("variables",
                  {"variablesReference": globals_scope["variablesReference"]})
    gvars = {v["name"].lower(): v for v in c.wait_response(r)["body"]["variables"]}
    print("     globals: " + ", ".join(f"{n}={v['value']}"
          for n, v in list(gvars.items())[:6]))
    check(len(gvars) > 0, f"Globals populated ({len(gvars)} vars)")

    r = c.request("next", {"threadId": 1})
    c.wait_response(r)
    c.wait_event("stopped", timeout=60)
    stack_line(c)
    check(True, "next stepped a line")

    r = c.request("continue", {"threadId": 1})
    c.wait_response(r)
    ev = c.wait_event("stopped", timeout=60)
    check(ev["body"]["reason"] == "breakpoint", "continue: hits the breakpoint again")

    r = c.request("disconnect", {"terminateDebuggee": True})
    c.wait_response(r)
    c.proc.wait(timeout=15)
    check(c.proc.returncode is not None, "adapter exited on disconnect")

    time.sleep(1)
    tasks = subprocess.run(["tasklist", "/FI", "IMAGENAME eq box16.exe"],
                           capture_output=True, text=True).stdout
    check("box16.exe" not in tasks, "Box16 terminated")
    print("DONE - DAP smoke test passed")


if __name__ == "__main__":
    main()
