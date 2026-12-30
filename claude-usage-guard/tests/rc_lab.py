"""Scratch world for the Remote Control reconnect tests (rc_reconnect.py,
install_rc_agents.py, rc_drill.py).

Everything lives under the test's tmp_path: a home dir (.claude/settings.json,
.claude.json, the session registry, transcripts), a cswap dir (sequence.json
and the files cswap auto keeps), the guard dir, and VS Code window logs. Real
processes run against it: the fake extension host (rc_fake_vscode.py, one per
window) and rc_reconnect.py. The system boundaries that cannot run for real
in a test are stubs that record what they were asked: cswap (the drill's
switch), launchctl, osascript, and a healthchecks.io endpoint (a local HTTP
server).
"""
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TESTS = Path(__file__).resolve().parent
RC_RECONNECT = ROOT / "rc_reconnect.py"
INSTALLER = ROOT / "install_rc_agents.py"
RC_DRILL = ROOT / "rc_drill.py"
FAKE_VSCODE = TESTS / "rc_fake_vscode.py"

KEY = "remoteControlAtStartup"
ACCOUNTS = {
    1: {"uuid": "f1111111-aaaa-4aaa-8aaa-111111111111", "org": "0a111111-bbbb-4bbb-8bbb-111111111111",
        "email": "first.owner@example.com"},
    2: {"uuid": "f2222222-aaaa-4aaa-8aaa-222222222222", "org": "0a222222-bbbb-4bbb-8bbb-222222222222",
        "email": "second.owner@example.com"},
}
# The owner's settings.json shape: 13 keys, the Remote Control key 11th, written
# the way Claude Code writes it (JSON.stringify(doc, null, 2) + newline).
SETTINGS = {
    "env": {"CLAUDE_CODE_DISABLE_AUTO_MEMORY": "0"},
    "permissions": {"allow": ["Bash(python3 -m pytest:*)"], "deny": []},
    "hooks": {"PreToolUse": [{"matcher": "*", "hooks": [{"type": "command", "command": "python3 gate.py"}]}]},
    "statusLine": {"type": "command", "command": "python3 statusline.py"},
    "model": "opus",
    "enabledPlugins": {"legal@claude": True},
    "alwaysThinkingEnabled": True,
    "includeCoAuthoredBy": True,
    "cleanupPeriodDays": 99,
    "theme": "dark",
    KEY: True,
    "mcpServers": {},
    "feedbackSurveyState": {"lastShownTime": 1790000000000},
}
WINDOW_LOG = "Claude VSCode.log"
FAST = ["--poll", "0.1", "--tick", "0.3", "--settle-seconds", "0.5", "--failed-wait", "1.5",
        "--flip-gap", "0.5", "--verify-delay", "0.3", "--confirm-seconds", "2", "--retry-gap", "0.3",
        "--no-notify"]


def wait_until(check, timeout: float, what: str, step: float = 0.05):
    deadline = time.time() + timeout
    while time.time() < deadline:
        value = check()
        if value:
            return value
        time.sleep(step)
    raise AssertionError(f"timed out after {timeout}s waiting for: {what}")


def canonical(doc: dict) -> bytes:
    return (json.dumps(doc, indent=2) + "\n").encode()


def write_json_atomic(path: Path, doc: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".labtmp")
    tmp.write_text(json.dumps(doc, indent=2) + "\n")
    os.replace(tmp, path)


class FakeWindow:
    def __init__(self, state: Path, proc: subprocess.Popen, log: Path):
        self.state = state
        self.proc = proc
        self.log = log

    def _lines(self, name: str) -> list:
        path = self.state / name
        return path.read_text().splitlines() if path.exists() else []

    def flips(self) -> list:
        """Every remoteControlAtStartup change the extension saw in settings.json."""
        return self._lines("flips.log")

    def toggles(self) -> list:
        """Every channel the extension turned Remote Control on or off for."""
        return self._lines("toggles.log")

    def control(self, name: str, text: str = "") -> None:
        """Drop a control file for the fake (written whole: a temp name, then renamed)."""
        tmp = self.state / f".tmp-{name}"
        tmp.write_text(text)
        os.replace(tmp, self.state / name)

    def text(self) -> str:
        return self.log.read_text() if self.log.exists() else ""


class Healthcheck:
    """A local stand-in for a healthchecks.io check: records every ping. `status` is
    the HTTP status it answers with (503: the outside check unreachable, as when the
    Mac's network is down)."""

    def __init__(self):
        self.hits = []
        self.status = 200
        hits = self.hits
        check = self

        class Handler(BaseHTTPRequestHandler):
            def _record(self):
                n = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(n).decode("utf-8", "replace") if n else ""
                hits.append((self.command, self.path, body))
                self.send_response(check.status)
                self.end_headers()
                self.wfile.write(b"OK")

            do_GET = _record
            do_POST = _record

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/ping/check-1"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def oks(self) -> list:
        return [h for h in list(self.hits) if h[1] == "/ping/check-1"]

    def fails(self) -> list:
        return [h for h in list(self.hits) if h[1] == "/ping/check-1/fail"]

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


def write_stub(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"#!{sys.executable}\n" + body)
    path.chmod(0o755)
    return path


CSWAP_STUB = r'''
import json, os, sys, time
from pathlib import Path
stub = Path(os.environ["RC_STUB_DIR"])
home = Path(os.environ["RC_LAB_HOME"])
cswap = Path(os.environ["CLAUDE_USAGE_GUARD_CSWAP_DIR"])
accounts = json.loads(os.environ["RC_LAB_ACCOUNTS"])
args = sys.argv[1:]
with open(stub / "calls.log", "a") as f:
    f.write(" ".join(args) + "\n")
if args[:1] in (["--help"], ["help"]):
    print("usage: cswap <command> [args] [options]\n\nCommands:\n"
          "  cswap switch                     rotate to the next account\n"
          "  cswap switch <num|email>         switch to a specific account\n"
          "  cswap auto                       auto-switch when nearing rate limits\n\noptions:\n"
          "  --json                Emit machine-readable JSON to stdout (use with 'list',\n"
          "                        'status', or 'switch').")
    sys.exit(0)
if args[:1] == ["--version"]:
    print("claude-swap 0.26.0")
    sys.exit(0)
if args[:1] == ["switch"] and len(args) >= 2:
    (stub / "cswap.pid").write_text(str(os.getpid()))
    target = args[1]
    seq = json.loads((cswap / "sequence.json").read_text())
    # The real cswap (switch_to, _get_current_account) takes the current slot from
    # ~/.claude.json's oauthAccount, not from sequence.json.
    live = (json.loads((home / ".claude.json").read_text()).get("oauthAccount") or {}).get("accountUuid")
    old = next((n for n, acc in accounts.items() if acc["uuid"] == live), str(seq["activeAccountNumber"]))
    ref = lambda n: {"number": int(n), "email": accounts[n]["email"]}
    switch_calls = [c for c in (stub / "calls.log").read_text().splitlines() if c.startswith("switch ")]
    if os.environ.get("RC_STUB_FAIL_ON") == str(len(switch_calls)):
        print(json.dumps({"switched": False, "from": ref(old), "to": ref(old), "reason": "error",
                          "message": "Failed to switch to " + accounts[target]["email"], "warnings": []}))
        sys.exit(1)
    # claude-swap 0.26.0 switch_to: a switch to the slot ~/.claude.json shows is a no-op only
    # when the live login is that slot's; when it diverged (here: sequence.json on another
    # account, as after a window's CLI wrote its old oauthAccount back) the switch is
    # RECONCILED: _perform_switch runs in full (~/.claude.json rewritten, sequence.json moved
    # and stamped, "Switched from account <old> to <old>" logged) and _switch_result_from_op
    # answers switched = (from != to) = false, reason already-active.
    reconcile = target == old and str(seq["activeAccountNumber"]) != target
    if target == old and not reconcile:
        print(json.dumps({"switched": False, "from": ref(old), "to": ref(old), "reason": "already-active",
                          "message": "Already on " + accounts[old]["email"], "warnings": []}))
        sys.exit(0)
    cj = home / ".claude.json"
    doc = json.loads(cj.read_text())
    doc["oauthAccount"] = {"accountUuid": accounts[target]["uuid"], "organizationUuid": accounts[target]["org"],
                           "emailAddress": accounts[target]["email"]}
    tmp = cj.with_name(".claude.json.stub")
    tmp.write_text(json.dumps(doc))
    os.replace(tmp, cj)
    # RC_STUB_SLOW: seconds between the ~/.claude.json write and the sequence.json write
    # (the real cswap's steps 4 and 5), on the switch calls named in RC_STUB_SLOW_ON (all if unset).
    slow_on = os.environ.get("RC_STUB_SLOW_ON", "")
    if not slow_on or str(len(switch_calls)) in slow_on.split(","):
        time.sleep(float(os.environ.get("RC_STUB_SLOW", "0")))
    seq["activeAccountNumber"] = int(target)
    now = time.time()                         # the real _perform_switch stamps lastUpdated (UTC) with the switch
    seq["lastUpdated"] = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(now)) + ".%03dZ" % int(now % 1 * 1000)
    tmp = cswap / "sequence.json.stub"
    tmp.write_text(json.dumps(seq))
    os.replace(tmp, cswap / "sequence.json")
    stamp = time.strftime("%Y-%m-%d %H:%M:%S") + ",000"
    with open(cswap / "claude-swap.log", "a") as f:
        f.write(f"{stamp} - INFO - Switched from account {old} to {target}\n")
    print(json.dumps({"schemaVersion": 1, "switched": not reconcile, "from": ref(old), "to": ref(target),
                      "strategy": "direct", "reason": "already-active" if reconcile else "switched",
                      "message": ("Already on " if reconcile else "Switched to ") + accounts[target]["email"],
                      "warnings": []}))
    sys.exit(0)
print("unexpected cswap call: " + " ".join(args), file=sys.stderr)
sys.exit(2)
'''

LAUNCHCTL_STUB = r'''
import json, os, plistlib, sys
from pathlib import Path
stub = Path(os.environ["RC_STUB_DIR"])
state_path = stub / "launchctl_state.json"
state = json.loads(state_path.read_text()) if state_path.exists() else {}
args = sys.argv[1:]
with open(stub / "launchctl_calls.log", "a") as f:
    f.write(" ".join(args) + "\n")
verb = args[0] if args else ""
if verb == "print":
    label = args[1].rsplit("/", 1)[-1]
    if label in state:
        print(f"{args[1]} = {{\n\tstate = running\n\tpid = {state[label]}\n}}")
        sys.exit(0)
    print(f'Bad request.\nCould not find service "{label}" in domain', file=sys.stderr)
    sys.exit(113)
if verb == "bootstrap":
    label = plistlib.loads(Path(args[2]).read_bytes())["Label"]
    if label in state:
        print("Bootstrap failed: 5: Input/output error", file=sys.stderr)
        sys.exit(5)
    loads = int(state.pop("#loads", 0)) + 1          # each load starts a new process: a new pid
    state["#loads"] = loads
    state[label] = 4241 + loads
elif verb == "bootout":
    label = args[1].rsplit("/", 1)[-1]
    if label not in state:
        print("Boot-out failed: 3: No such process", file=sys.stderr)
        sys.exit(3)
    state.pop(label)
else:
    print("unexpected launchctl call", file=sys.stderr)
    sys.exit(64)
state_path.write_text(json.dumps(state))
'''

OSASCRIPT_STUB = r'''
import os, sys
from pathlib import Path
with open(Path(os.environ["RC_STUB_DIR"]) / "osascript.log", "a") as f:
    f.write(" ".join(sys.argv[1:]) + "\n")
'''


class RcLab:
    """One scratch world. `close()` stops every process it started."""

    def __init__(self, root: Path):
        self.root = root
        self.home = root / "home"
        self.guard = root / "guard"
        self.cswap = root / "cswap"
        self.logs = root / "vscode-logs"
        self.stubs = root / "stubs"
        self.bin = self.stubs / "bin"
        for d in (self.home / ".claude" / "sessions", self.guard, self.cswap / "cache", self.logs, self.bin):
            d.mkdir(parents=True, exist_ok=True)
        self.procs = []
        self.windows = 0
        self.write_settings(SETTINGS)
        (self.home / ".claude.json").write_text(json.dumps({"numStartups": 7, "oauthAccount": {}}))
        self.set_account(1)
        self.cswap_stub = write_stub(self.stubs / "cswap", CSWAP_STUB)
        self.launchctl = write_stub(self.stubs / "launchctl", LAUNCHCTL_STUB)
        write_stub(self.bin / "osascript", OSASCRIPT_STUB)

    # --- the owner's files -----------------------------------------------------
    @property
    def settings_path(self) -> Path:
        return self.home / ".claude" / "settings.json"

    def write_settings(self, doc: dict) -> None:
        self.settings_path.write_bytes(canonical(doc))

    def settings_bytes(self) -> bytes:
        return self.settings_path.read_bytes()

    def settings_doc(self) -> dict:
        return json.loads(self.settings_path.read_text())

    def set_account(self, n: int) -> None:
        """What a cswap switch writes, in cswap's order: ~/.claude.json, then sequence.json."""
        cj = self.home / ".claude.json"
        doc = json.loads(cj.read_text())
        doc["oauthAccount"] = {"accountUuid": ACCOUNTS[n]["uuid"], "organizationUuid": ACCOUNTS[n]["org"],
                               "emailAddress": ACCOUNTS[n]["email"], "displayName": "Owner"}
        write_json_atomic(cj, doc)
        self.set_sequence_only(n)

    def set_sequence_only(self, n: int) -> None:
        """cswap stamps lastUpdated (UTC) when it switches (the real file: second precision;
        here milliseconds, so a line the test writes right after the switch is after it)."""
        stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
        write_json_atomic(self.cswap / "sequence.json", {
            "activeAccountNumber": n, "sequence": [1, 2], "lastUpdated": stamp,
            "accounts": {str(k): {"email": v["email"], "uuid": v["uuid"], "organizationUuid": v["org"],
                                  "organizationName": "Org", "added": "2026-09-01"} for k, v in ACCOUNTS.items()}})

    def set_usage(self, pct1: float, pct2: float, age_seconds: float = 30) -> None:
        now = time.time()
        reset = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now + 3 * 3600))

        def row(pct):
            return {"lastGood": {"five_hour": {"pct": pct, "resets_at": reset},
                                 "seven_day": {"pct": pct, "resets_at": reset}, "scoped": []},
                    "fetchedAt": now - age_seconds, "lastError": None, "backoffUntil": None, "authDeadStrikes": 0}
        write_json_atomic(self.cswap / "cache" / "usage.json",
                          {"schemaVersion": 2, "accounts": {"1": row(pct1), "2": row(pct2)}})

    def set_last_auto_switch(self, seconds_ago: float) -> None:
        write_json_atomic(self.cswap / "autoswitch_state.json", {
            "schemaVersion": 1, "lastSwitchAt": time.time() - seconds_ago, "lastSwitchTo": "1",
            "lastSwitchFrom": 2, "leftTrigger": "at-limit"})

    # --- environment -----------------------------------------------------------
    def env(self, **extra) -> dict:
        """HOME is the scratch home too: a bug that ignored --home could still never reach the owner's ~."""
        env = dict(os.environ, CLAUDE_USAGE_GUARD_DIR=str(self.guard), CLAUDE_USAGE_GUARD_CSWAP_DIR=str(self.cswap),
                   RC_STUB_DIR=str(self.stubs), RC_LAB_HOME=str(self.home), HOME=str(self.home),
                   RC_LAB_ACCOUNTS=json.dumps({str(k): v for k, v in ACCOUNTS.items()}))
        env["PATH"] = f"{self.bin}{os.pathsep}{env.get('PATH', '')}"
        env.update(extra)
        return env

    def named(self) -> list:
        """The lab's dirs named again on a command line: rc_reconnect.py's hand-run modes, the
        drill and the installer refuse a non-default dir merely inherited from the shell."""
        return ["--guard-dir", str(self.guard), "--cswap-dir", str(self.cswap)]

    def give_consent(self) -> None:
        """The installer acts on a non-default guard dir only when it is named (a dir
        merely inherited from the shell is refused in every mode)."""
        out = subprocess.run([sys.executable, str(INSTALLER), "--consent", "--guard-dir", str(self.guard),
                              "--cswap-dir", str(self.cswap)], capture_output=True, text=True,
                             timeout=30, env=self.env())
        assert out.returncode == 0, out.stdout + out.stderr

    # --- the fake VS Code window ------------------------------------------------
    def window_log(self, n: int) -> Path:
        return self.logs / "20261011T090000" / f"window{n}" / "exthost" / "Anthropic.claude-code" / WINDOW_LOG

    def fake(self, *args: str, session_id: str = "", cwd: str = "", registry: bool = True,
             resume: bool = True) -> FakeWindow:
        self.windows += 1
        n = self.windows
        state = self.root / f"fake{n}"
        sid = session_id or f"0000000{n}-1111-4222-8333-44444444444{n}"
        cmd = [sys.executable, str(FAKE_VSCODE), "--home", str(self.home), "--log", str(self.window_log(n)),
               "--state-dir", str(state), "--session-id", sid, "--cwd", cwd or str(self.root / f"project{n}"),
               "--max-seconds", "120", *args]
        if registry:
            cmd.append("--registry")
        if resume:
            cmd.append("--spawn-resume")
        proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, env=self.env())
        self.procs.append(proc)
        fake = FakeWindow(state, proc, self.window_log(n))
        wait_until(lambda: (state / "ready").exists() or proc.poll() is not None, 10, "the fake window to start")
        assert proc.poll() is None, proc.stderr.read().decode()
        return fake

    # --- rc_reconnect.py ----------------------------------------------------------
    def args(self, *extra: str, drop: tuple = ()) -> list:
        """The agent's command line: the FAST timings, minus the flags named in `drop`
        (those then run at the agent's own defaults)."""
        fast = [x for pair in zip(FAST[0:-1:2], FAST[1::2]) if pair[0] not in drop for x in pair] + FAST[-1:]
        return [sys.executable, str(RC_RECONNECT), "--home", str(self.home), "--vscode-logs", str(self.logs),
                "--managed-settings", str(self.root / "managed-settings.json"), *self.named(), *fast, *extra]

    def daemon(self, *extra: str, consent: bool = True, wait: bool = True, drop: tuple = ()) -> subprocess.Popen:
        if consent and not (self.guard / "rc_reconnect.consent").exists():
            self.give_consent()
        proc = subprocess.Popen(self.args(*extra, drop=drop), stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                                env=self.env())
        self.procs.insert(0, proc)
        if wait:
            wait_until(lambda: "watching cswap account" in self.log() or proc.poll() is not None, 15,
                       "rc_reconnect to start")
            assert proc.poll() is None, proc.stderr.read().decode()
        return proc

    def run(self, *extra: str, timeout: float = 60) -> subprocess.CompletedProcess:
        return subprocess.run(self.args(*extra), capture_output=True, text=True, timeout=timeout, env=self.env())

    def log(self) -> str:
        path = self.guard / "rc_reconnect.log"
        return path.read_text() if path.exists() else ""

    def alerts(self) -> list:
        return [line for line in self.log().splitlines() if " ALERT " in line]

    def wait_log(self, text: str, timeout: float = 15) -> str:
        return wait_until(lambda: text in self.log() and self.log(), timeout, f"{text!r} in rc_reconnect.log")

    def status(self) -> dict:
        path = self.guard / "rc_status.json"
        return json.loads(path.read_text()) if path.exists() else {}

    def stub_calls(self, name: str = "calls.log") -> list:
        path = self.stubs / name
        return path.read_text().splitlines() if path.exists() else []

    def loaded_agents(self) -> dict:
        """What the launchctl stub has loaded: {label: pid of its running process}."""
        path = self.stubs / "launchctl_state.json"
        state = json.loads(path.read_text()) if path.exists() else {}
        return {k: v for k, v in state.items() if not k.startswith("#")}

    def mark_agent_running(self, label: str = "com.claude-usage-guard.rc-reconnect") -> None:
        """launchd says the agent runs (the daemon itself is started by the test)."""
        path = self.stubs / "launchctl_state.json"
        state = json.loads(path.read_text()) if path.exists() else {}
        state[label] = 4242
        path.write_text(json.dumps(state))

    # --- teardown -------------------------------------------------------------------
    def close(self) -> None:
        for proc in self.procs:
            if proc.poll() is None:
                proc.send_signal(signal.SIGTERM)
        for proc in self.procs:
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
        marker = str(self.root)
        wait_until(lambda: subprocess.run(["pgrep", "-f", marker], capture_output=True).returncode == 1,
                   10, f"every process started under {marker} to exit")
