#!/usr/bin/env python3
"""claude-usage-guard: the Remote Control live drill.

Proves from files and logs alone that Remote Control comes back after an
account switch on this machine, with nobody looking at a phone. It is run by
the parent agent, not by the owner. It never types into, reads the screen of,
or restarts the owner's sessions; the only session it types into is the
throwaway terminal session it starts itself (--terminal).

Stages, each recorded in <out-dir>/drill_report.json with its checks:
  0-preflight  read-only. The rc-reconnect agent is loaded and running
               (launchctl print) with a fresh heartbeat; the owner's consent
               file exists; ~/.claude/settings.json has remoteControlAtStartup
               true in Claude Code's own format; cswap's active account is
               readable (~/.claude.json agreeing with it is recorded as
               evidence, not required: a long-lived Claude Code process can
               write an old oauthAccount back); the live VS Code sessions are found in
               their window logs (each window's Remote Control state and
               extension version are recorded). With --live also: `cswap switch
               <num|email>` and its --json are what `cswap --help` offers
               (the verb routes to switch_to). With --terminal: tmux works.
               Any failure: exit 2, nothing done.
  A-tests      python3 -m pytest claude-usage-guard/tests -q (--skip-tests).
  C-terminal   (--terminal) a throwaway Claude terminal session in tmux on the
               watcher's socket (-L claude), session "rc-drill", 130x40, the
               classic renderer, --remote-control rc-drill; a leftover rc-drill
               session is killed first. Pass: its footer pill reads connected
               (rc_watcher's own screen reader). The terminal watcher must run:
               the rc-watcher agent, else one the drill starts for its duration.
  B-flip       (--mode flip) one flip now through the running agent, no switch.
               Pass: every window's CLI logged seeing settings.json change
               (write1_seen_by_every_cli), every window not up before that the
               agent re-arms (not 'ignored': a broken /login, idle for a day)
               logged a new Remote Control line after it (connected, or the
               extension's error), every window up before logged no new state
               line, and the key is true at its old position. With no such
               down window (all up, or only ignored ones down) and every other
               check ok: could not run ("no channel the flip could turn on").
  D            --mode passive (the default): wait up to --wait-hours for the
               next switch cswap auto makes on its own, then check it.
               --live (same as --allow-switch): wait, polling every --poll s,
               until a switch is safe: both accounts below --usage-max % on
               readings at most --usage-max-age-minutes old (cswap auto would
               switch straight back from an account at its 90% limit),
               cswap auto's and the never-idle guard's last switch (its
               switch_state.json) at least --cooldown-seconds ago,
               cswap's lock free, every session idle for --idle-minutes, no
               webview request for --quiet-minutes, no Remote Control state
               line for --extension-quiet-seconds. Then: a notification with
               both switch times, `cswap switch <other> --json`, the checks,
               --hold-seconds on the other account, `cswap switch <original>
               --json` - always, even after a failed check; a failed switch
               back is a loud alert - the checks again, a notification at the end.
               Checks after a switch: sequence.json on the new account within
               10 s, and ~/.claude.json too after the drill's own switches (the
               passive mode records it as evidence: a window's CLI can write
               its old account back ~2 s after a switch, before a poll looks;
               the passive mode dates the switch by cswap's own lastUpdated
               stamp, not its poll); every window that was up logged its bridge
               stopped by the account change; the agent's episode for that
               account ended "reconnected"; each such window's own log proves
               the reconnect (rc_signals.window_proof, no owner's click in
               between); the key true at its old position; with --terminal,
               rc_watcher typed /remote-control into rc-drill and saw it back.
               --live also: claude-swap.log gained exactly two switch lines,
               both the drill's own (a call counts as the drill's switch when
               cswap answered switched, or when sequence.json moved to the
               target or claude-swap.log gained a line during it: cswap
               reconciles a switch to the account ~/.claude.json shows while
               the login is on another one, answering already-active; a
               switch back someone else made during the hold - already-active
               with nothing moved - is named, not alarmed as a failed switch
               back), and
               neither cswap auto nor the guard switched meanwhile. One live
               drill at a time (<guard>/rc_drill.lock; a second: exit 2).
               A cswap cut short between its ~/.claude.json and sequence.json
               writes (half-switched) counts as a switch made: switched back.
  E-teardown   the throwaway session gets /exit, then kill-session; a watcher
               the drill started is stopped.

Timings recorded: switch to the bridge's stop, flip to connected, and write 1
to each window's CLI logging that it saw settings.json change (the agent's
delivery evidence; the extension's own watcher logs nothing), so the settle
time and the flip gap can be tuned on evidence.

Live VS Code sessions are found in their window logs by rc_signals.
session_index (on 2.1.292+ through the CLI's temp-file names once a busy
window's launch lines have rotated out).

Output: drill_report.json and drill.md in --out-dir (ids cut to 8
characters; no e-mail; log lines are described, never copied whole), plus
drill.log. Exit 0 pass, 1 fail, 2 could not run. Stopped by SIGTERM, SIGHUP
or SIGINT: a live drill that had switched switches back at once (a cswap
switch under way is let finish: cswap runs in its own session, so a stop
sent to the drill's process group - a closed terminal, Ctrl-C - does not
reach it; later signals are ignored), notifies (also when no switch had been
made), and writes the report with verdict 'killed' (exit 2; exit 1 when the
switch back failed). SIGKILL cannot be caught: after one, `cswap status`, and `cswap
switch <original>` by hand. A CLAUDE_USAGE_GUARD_DIR / CLAUDE_USAGE_GUARD_CSWAP_DIR
merely inherited from the shell (a test left it) is refused before anything
is done (exit 2, no report); name a non-default dir with --guard-dir /
--cswap-dir. Python 3.9.
"""
from __future__ import annotations

import argparse
import fcntl
import json
import os
import signal
import subprocess
import sys
import time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from guard_common import guard_dir, load_config  # noqa: E402
import cswap_accounts  # noqa: E402
import guard_switch  # noqa: E402  (read-only: its last switch time)
import rc_reconnect  # noqa: E402
import rc_signals as sig  # noqa: E402
import rc_watcher  # noqa: E402

REPO = HERE.parent
DEFAULT_OUT = guard_dir() / "rc_drill"
AGENT_LABEL = "com.claude-usage-guard.rc-reconnect"
WATCHER_LABEL = "com.claude-usage-guard.rc-watcher"
TERMINAL = "rc-drill"
LOCK_FILE = "rc_drill.lock"
SLACK = 5.0          # the CLI logs the stop ~2 s after cswap's switch; a passive drill sees it up to 2 s late


def stamp(t: Optional[float]) -> str:
    return "-" if t is None else datetime.fromtimestamp(t).strftime("%Y-%m-%d %H:%M:%S")


def hhmm(t: float) -> str:
    return datetime.fromtimestamp(t).strftime("%H:%M")


def run(cmd: List[str], timeout: float = 60, own_session: bool = False) -> subprocess.CompletedProcess:
    """own_session: the child gets its own session and process group, so a stop delivered
    to the drill's group (a closed terminal's SIGHUP, Ctrl-C, a group kill) reaches the
    drill only."""
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, start_new_session=own_session)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return subprocess.CompletedProcess(cmd, 99, "", str(exc))


def wait_for(check: Callable[[], object], timeout: float, step: float = 0.2, stoppable: bool = True):
    """Polls check() until it holds or timeout; returns at once once the drill was told
    to stop (stoppable), so a stopped drill reaches its switch back without waiting out
    a proof."""
    deadline = time.time() + timeout
    while True:
        value = check()
        if value or time.time() >= deadline or (stoppable and _STOP["signal"]):
            return value
        time.sleep(step)


class CouldNotRun(Exception):
    pass


# --------------------------------------------------------------------------
# Being stopped: SIGTERM (a stopped background task, launchd), SIGHUP (a closed
# terminal, an ended session), SIGINT (Ctrl-C). Python's default for the first
# two ends the process at once, skipping the switch back. Here the first such
# signal raises Killed (a BaseException: the drill's own `except Exception`
# must not swallow it) unless a step that must not be cut in half runs (a cswap
# switch, the switch back): then it is raised when that step is done. Later
# signals are ignored, so the switch back always finishes. SIGKILL cannot be
# caught: after one, `cswap status` and `cswap switch <original>` by hand.
# --------------------------------------------------------------------------

class Killed(BaseException):
    def __init__(self, name: str):
        super().__init__(name)
        self.name = name


_STOP = {"signal": "", "shield": 0, "raised": False}


def _on_signal(signum, frame) -> None:
    if _STOP["signal"]:
        return
    _STOP["signal"] = signal.Signals(signum).name
    if not _STOP["shield"]:
        _STOP["raised"] = True
        raise Killed(_STOP["signal"])


def install_signal_handlers() -> None:
    _STOP.update(signal="", shield=0, raised=False)
    for s in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
        signal.signal(s, _on_signal)


@contextmanager
def shielded():
    """A step a stop must not cut in half: a signal during it is acted on when it ends."""
    _STOP["shield"] += 1
    try:
        yield
    finally:
        _STOP["shield"] -= 1
    if _STOP["signal"] and not _STOP["shield"] and not _STOP["raised"]:
        _STOP["raised"] = True
        raise Killed(_STOP["signal"])


# --------------------------------------------------------------------------
# The report
# --------------------------------------------------------------------------

class Report:
    def __init__(self, out_dir: Path, mode: str):
        self.out_dir = out_dir
        self.data = {"started_at": stamp(time.time()), "mode": mode, "verdict": "", "reason": "",
                     "stages": [], "timings": {}, "notes": []}
        self.current: Optional[dict] = None

    def stage(self, name: str) -> None:
        self.current = {"name": name, "result": "running", "checks": [], "evidence": []}
        self.data["stages"].append(self.current)
        print(f"== {name}", flush=True)

    def check(self, name: str, ok: bool, detail: str = "") -> bool:
        self.current["checks"].append({"name": name, "ok": bool(ok), "detail": detail})
        print(f"  [{'ok' if ok else 'FAIL'}] {name}: {detail}", flush=True)
        return bool(ok)

    def evidence(self, text: str) -> None:
        self.current["evidence"].append(text)
        print(f"  - {text}", flush=True)

    def end_stage(self, result: str = "") -> None:
        if self.current is not None and self.current["result"] == "running":
            ok = all(c["ok"] for c in self.current["checks"])
            self.current["result"] = result or ("pass" if ok else "fail")

    def passed(self) -> bool:
        return all(c["ok"] for s in self.data["stages"] for c in s["checks"])

    def finish(self, verdict: str, reason: str = "") -> int:
        self.end_stage()
        self.data["verdict"], self.data["reason"] = verdict, reason
        self.data["finished_at"] = stamp(time.time())
        self.out_dir.mkdir(parents=True, exist_ok=True)
        (self.out_dir / "drill_report.json").write_text(json.dumps(self.data, indent=2) + "\n")
        (self.out_dir / "drill.md").write_text(self.markdown())
        print(f"drill: {verdict}" + (f" ({reason})" if reason else ""), flush=True)
        return {"pass": 0, "fail": 1}.get(verdict, 2)

    def markdown(self) -> str:
        d = self.data
        out = [f"# Remote Control drill — {d['verdict'].upper()}", "",
               f"Mode {d['mode']}, {d['started_at']} → {d.get('finished_at', '')}."
               + (f" Reason: {d['reason']}." if d["reason"] else ""), ""]
        if d["timings"]:
            out += ["Timings: " + ", ".join(f"{k} {v}" for k, v in d["timings"].items()), ""]
        for s in d["stages"]:
            out.append(f"## {s['name']} — {s['result']}")
            out += [f"- {'✓' if c['ok'] else '✗'} {c['name']}: {c['detail']}" for c in s["checks"]]
            out += [f"  - {e}" for e in s["evidence"]]
            out.append("")
        if d["notes"]:
            out += ["## Notes"] + [f"- {n}" for n in d["notes"]] + [""]
        return "\n".join(out)


# --------------------------------------------------------------------------
# What the drill reads
# --------------------------------------------------------------------------

class World:
    def __init__(self, a: argparse.Namespace, out_dir: Path):
        self.a = a
        self.home = Path(a.home).expanduser()
        self.settings = self.home / ".claude" / "settings.json"
        self.claude_json = self.home / ".claude.json"
        self.sessions_dir = self.home / ".claude" / "sessions"
        self.logs_root = (Path(a.vscode_logs).expanduser() if a.vscode_logs
                          else self.home / "Library" / "Application Support" / "Code" / "logs")
        self.gdir = guard_dir()
        self.cfg = load_config()
        self.cswap = cswap_accounts.cswap_dir(self.cfg)
        self.windows: Dict[str, sig.WindowLog] = {}
        self.session_files = sig.SessionFiles(grace=0)
        self.reporter = rc_watcher.Reporter(notify=not a.no_notify, log_path=out_dir / "drill.log")
        self.observe_start = time.time()
        self.key_index = -1
        self.children: List[subprocess.Popen] = []
        self.terminal_started = False

    def refresh(self) -> None:
        for path in sig.window_logs(self.logs_root, 14):
            if str(path) not in self.windows:
                w = sig.WindowLog(path)
                w.load()
                self.windows[str(path)] = w
        for w in self.windows.values():
            w.poll()
        now = time.time()           # as the agent reads them where the CLI logs no Remote Control line
        self.session_files.update(self.mapped()[0], {w.label: w for w in self.windows.values()},
                                  (self.active(), self.identity()), rc_reconnect.cswap_switched_at(self.cfg, now), now)

    def window(self, label: str) -> Optional[sig.WindowLog]:
        return next((w for w in self.windows.values() if w.label == label), None)

    def sessions(self) -> List[sig.RegSession]:
        return [s for s in sig.registry_sessions(self.sessions_dir) if s.kind in ("interactive", "")]

    def mapped(self) -> Tuple[Dict[str, List[sig.RegSession]], List[sig.RegSession]]:
        return sig.session_index(self.sessions(), list(self.windows.values()))

    def states(self) -> Dict[str, Tuple[str, str, Optional[float]]]:
        """Each live VS Code window's Remote Control state, judged as the agent judges it
        (a window holding several live sessions by its bridges)."""
        mapped, _ = self.mapped()
        return {label: sig.window_state(self.window(label).events, live=len(ss))
                for label, ss in mapped.items()}

    def active(self) -> Optional[str]:
        return cswap_accounts.active_account(self.cfg)

    def identity_ok(self, account: Optional[str]) -> bool:
        ids = cswap_accounts.account_ids(self.cfg, account) if account else None
        return bool(ids and ids[0] and sig.claude_identity(self.claude_json)[0] == ids[0])

    def identity(self) -> Optional[str]:
        """~/.claude.json's oauthAccount.accountUuid (what cswap's own switch reads as the
        current account, and what the CLIs follow)."""
        return sig.claude_identity(self.claude_json)[0]

    def last_guard_switch(self) -> Optional[float]:
        """The live never-idle guard's last switch (it runs `cswap switch N`, which writes no
        lastSwitchAt, so cswap auto's state does not show it)."""
        return guard_switch.last_switched_at()

    def last_episode(self) -> dict:
        st = rc_reconnect.read_json(self.gdir / rc_reconnect.STATUS_FILE) or {}
        return st.get("last_episode") or {}

    def switch_lines(self) -> int:
        try:
            return (self.cswap / "claude-swap.log").read_text(errors="replace").count("Switched from account")
        except OSError:
            return 0

    def last_auto_switch(self) -> Optional[float]:
        view = cswap_accounts.load_view(self.cfg)
        return view.last_switch_at if view is not None else None

    def watcher_log(self) -> List[str]:
        try:
            return (self.gdir / "rc_watcher.log").read_text(errors="replace").splitlines()
        except OSError:
            return []

    def launchd_running(self, label: str) -> Tuple[bool, str]:
        out = run([self.a.launchctl, "print", f"gui/{os.getuid()}/{label}"], timeout=30)
        return out.returncode == 0 and "state = running" in out.stdout, (out.stderr or "").strip()[:120]

    def notify(self, text: str) -> None:
        self.reporter.log(text)
        self.reporter.show(text)

    def alarm(self, text: str) -> None:
        self.reporter.alert(text)


def cswap_lock_held(cswap: Path) -> bool:
    path = cswap / ".lock"
    if not path.exists():
        return False
    try:
        with open(path, "r") as f:
            fcntl.flock(f.fileno(), fcntl.LOCK_SH | fcntl.LOCK_NB)
            fcntl.flock(f.fileno(), fcntl.LOCK_UN)
    except BlockingIOError:
        return True
    except OSError:
        return False
    return False


def cswap_switch(w: World, account: str, into: Optional[dict] = None) -> dict:
    """`cswap switch <n> --json`; only the outcome and the account numbers are kept
    (the payload's from/to also carry e-mail addresses). Never cut short by a stop: cswap
    runs in its own session (a stop sent to the drill's process group does not reach it;
    cswap 0.26.0's `switch` has no SIGTERM/SIGHUP handler and rolls back only from an
    exception) and the drill holds a stop until it is done. The outcome is written into
    `into` inside the shield, so a stop raised as the shield closes still leaves the
    caller knowing whether cswap switched.

    `made`: cswap made this switch, whatever `switched` says. claude-swap 0.26.0 takes the
    current slot from ~/.claude.json; a switch to the slot that file shows while the login
    is on another (a window's CLI wrote its old account back) is reconciled: a real switch
    (sequence.json moves, one claude-swap.log line) answered switched=false /
    already-active. So a call counts as made when cswap said switched, or when, during the
    call, sequence.json moved to the target or claude-swap.log gained a line and
    sequence.json is on the target after it (the never-idle guard's run_switch counts its
    switch the same way: `switched or landed`)."""
    res = into if into is not None else {}
    with shielded():
        active_before, lines_before = w.active(), w.switch_lines()
        out = run([w.a.cswap_bin, "switch", str(account), "--json"], timeout=180, own_session=True)
        try:
            doc = json.loads(out.stdout)
        except ValueError:
            doc = {}
        doc = doc if isinstance(doc, dict) else {}
        number = lambda ref: ref.get("number") if isinstance(ref, dict) else None  # noqa: E731
        switched = doc.get("switched") is True
        landed = w.active() == str(account) and (active_before != str(account) or w.switch_lines() > lines_before)
        res.update({"switched": switched, "made": switched or landed, "reconciled": landed and not switched,
                    "reason": str(doc.get("reason") or f"exit {out.returncode}"),
                    "from": number(doc.get("from")), "to": number(doc.get("to"))})
    return res


# --------------------------------------------------------------------------
# Stages
# --------------------------------------------------------------------------

def preflight(w: World, rep: Report, mode: str) -> bool:
    a = w.a
    rep.stage("0-preflight")
    running, err = w.launchd_running(AGENT_LABEL)
    rep.check("daemon_loaded", running, f"{AGENT_LABEL} {'running' if running else 'not running: ' + err}")
    try:
        age = time.time() - (w.gdir / rc_reconnect.HEARTBEAT_FILE).stat().st_mtime
    except OSError:
        age = None
    rep.check("daemon_heartbeat", age is not None and age < a.heartbeat_max_age,
              "none" if age is None else f"{age:.0f} s old")
    rep.check("consent", rc_reconnect.consent_given(w.gdir), str(w.gdir / rc_reconnect.CONSENT_FILE))
    s = sig.read_settings(w.settings)
    w.key_index = s.key_index()
    rep.check("settings_key", s.key == "true" and s.style is not None,
              f"remoteControlAtStartup {s.key} at position {w.key_index}; Claude Code's format: "
              f"{'yes' if s.style else 'no'}")
    acct = w.active()
    rep.check("cswap_account", acct is not None, f"cswap account {acct or 'unreadable'}")
    agrees = w.identity_ok(acct)
    rep.evidence(f"cswap account {acct}; ~/.claude.json account {sig.short(w.identity()) or '-'} ("
                 + ("agrees" if agrees else "does not agree: noted, not a gate — the agent acts on cswap's account, "
                    "and each switch the drill makes is checked against ~/.claude.json right after it") + ")")
    w.refresh()
    mapped, unmapped = w.mapped()
    states = w.states()
    rep.check("vscode_windows", bool(mapped), "; ".join(
        f"{label}: {states[label][0]} ({', '.join(x.name or str(x.pid) for x in ss)})"
        for label, ss in sorted(mapped.items())) or "no live VS Code session found in a window log")
    for label in sorted(mapped):
        win = w.window(label)
        rep.evidence(f"{label}: extension {', '.join(sorted(win.versions)) or '?'}; Remote Control "
                     f"{states[label][0]}" + (f" — {states[label][1]}" if states[label][1] else ""))
    for x in unmapped:
        rep.evidence(f"session {x.name or x.pid}: no window log found")
    if mode == "live":
        help_text = run([a.cswap_bin, "--help"], timeout=60).stdout
        rep.check("cswap_switch_verb", "cswap switch <num|email>" in help_text and "'switch'" in help_text,
                  "`cswap switch <num|email>` with --json (routes to switch_to)")
    if a.terminal:
        rep.check("tmux", run(["tmux", "-V"], timeout=10).returncode == 0, "tmux -V")
    auto = run(["pgrep", "-f", "cswap auto"], timeout=10)
    rep.evidence(f"cswap auto {'running' if auto.returncode == 0 else 'not running'}")
    rep.end_stage()
    return rep.current["result"] == "pass"


def offline_tests(w: World, rep: Report) -> bool:
    rep.stage("A-tests")
    out = run([sys.executable, "-m", "pytest", str(HERE / "tests"), "-q"], timeout=1800)
    tail = (out.stdout.strip().splitlines() or ["(no output)"])[-1]
    rep.check("offline_suite", out.returncode == 0, tail)
    rep.end_stage()
    return out.returncode == 0


def start_terminal(w: World, rep: Report, need_watcher: bool) -> None:
    """need_watcher: a switch follows, so the terminal watcher must run and must
    have kept a copy of the screen from before it."""
    a = w.a
    rep.stage("C-terminal")
    t = rc_watcher.Tmux(socket_name=a.tmux_socket)
    had = run(["tmux", "-L", a.tmux_socket, "has-session", "-t", TERMINAL], timeout=10).returncode == 0
    if had:
        run(["tmux", "-L", a.tmux_socket, "kill-session", "-t", TERMINAL], timeout=10)
    gone = run(["tmux", "-L", a.tmux_socket, "has-session", "-t", TERMINAL], timeout=10).returncode != 0
    rep.check("leftover_killed", gone, "a leftover rc-drill session was killed" if had else "none was running")
    debug = rep.out_dir / "drill_term.debug.log"
    try:
        t.run("new-session", "-d", "-s", TERMINAL, "-x", "130", "-y", "40", "-c", str(a.terminal_cwd), "--",
              a.claude_bin, "--remote-control", TERMINAL, "-n", TERMINAL, "--settings", '{"tui":"classic"}',
              "--debug-file", str(debug))
        w.terminal_started = True
    except rc_watcher.TmuxError as exc:
        rep.check("terminal_connected", False, f"tmux new-session failed: {exc}")
        rep.end_stage()
        return

    def pill() -> str:
        try:
            panes = [p for p in t.panes() if p.where.startswith(TERMINAL + ":")]
            if not panes:
                return ""
            scr = t.screen(panes[0].id, 50, rc_watcher.DEFAULT_BUSY_MARKERS)
            return "connected" if scr.footer_pill == "connected" else ""
        except (rc_watcher.TmuxError, ValueError):
            return ""
    connected = wait_for(pill, a.terminal_timeout, 0.3)
    rep.check("terminal_connected", bool(connected),
              "footer pill reads connected" if connected else
              f"no connected pill within {a.terminal_timeout:g} s (a trust or Remote Control prompt may be open)")
    if not need_watcher:
        rep.end_stage()
        return
    running, _ = w.launchd_running(WATCHER_LABEL)
    if running:
        rep.evidence("the rc-watcher agent watches the terminal session")
        settle = 45.0
    else:
        proc = subprocess.Popen([sys.executable, str(HERE / "rc_watcher.py"), "--socket-name", a.tmux_socket,
                                 "--no-notify", "--quiet-when-no-panes", "--poll", str(a.watcher_poll)],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        w.children.append(proc)
        started = wait_for(lambda: any("watching cswap account" in line for line in w.watcher_log()), 20)
        rep.check("terminal_watcher", bool(started), "started rc_watcher.py for the drill (the rc-watcher agent "
                                                     "is not installed)")
        settle = max(2 * a.watcher_poll, 2.0)
    time.sleep(settle)                      # the watcher keeps a copy of the screen from before the switch
    rep.end_stage()


def flip_trace(e: sig.Event) -> bool:
    """A line a flip that reached a connected channel would leave: a state line other
    than a bare 'connected' (a bridge refreshing its transport logs that every few
    hours on its own), a reattach decision, a created or reattached session."""
    return ((e.kind == "state" and e.state != "connected") or e.kind in sig.DECISIONS
            or e.kind in sig.STARTS)


def flip_stage(w: World, rep: Report) -> None:
    a = w.a
    rep.stage("B-flip")
    w.refresh()
    mapped, _ = w.mapped()
    states = w.states()
    before = {label: (states[label][0], w.window(label).seq) for label in mapped}
    rid = rc_reconnect.request_flip(w.gdir, "drill")
    rep.evidence(f"asked the agent for one flip (request {rid}) at {stamp(time.time())}")
    ep = wait_for(lambda: (lambda e: e if e.get("request_id") == rid and e.get("phase") == "done" else None)(
        w.last_episode()), a.outcome_timeout)
    rep.check("flip_written", bool(ep) and ep.get("outcome") in ("flipped", "reconnected"),
              f"episode {ep.get('id')}: {ep.get('outcome')} {ep.get('reason') or ''}".strip() if ep
              else f"no answer from the agent within {a.outcome_timeout:g} s")
    delivery_timings(rep, ep)
    seen = (ep or {}).get("settings_seen_s") or {}
    silent = {label for label in mapped if label not in seen and w.session_files.reads(label)}
    rep.check("write1_seen_by_every_cli", bool(mapped) and all(label in seen or label in silent for label in mapped),
              "; ".join(f"{label}: " + (f"{seen[label]:.1f} s after write 1" if label in seen else
                                        "this version logs no such line (from 2.1.347)" if label in silent else
                                        "its CLI logged no 'Detected change to …settings.json'")
                        for label in sorted(mapped)) or "no live VS Code session")
    w.refresh()
    # Reactors: windows down before the flip that the agent re-arms. One it ignores (a
    # broken /login, idle for a day) may well not react, and says nothing about the flip.
    ignored = {x.get("window") for x in (rc_reconnect.read_json(w.gdir / rc_reconnect.STATUS_FILE) or {})
               .get("windows") or [] if x.get("rc") == "ignored"}
    down = [label for label, (state, _) in before.items() if state != "up" and label not in ignored]
    up = [label for label, (state, _) in before.items() if state == "up"]
    for label in sorted(set(before) & ignored):
        rep.evidence(f"{label}: not up and ignored by the agent (not re-armed): not counted as a reactor")
    reacted = {}
    for label in down:
        seq = before[label][1]
        reacted[label] = [e for e in w.window(label).events
                          if e.seq > seq and e.kind in ("state", "flip_error", "layers_error")]
    if down:
        rep.check("down_windows_reacted", all(reacted[l] for l in down),
                  "; ".join(f"{l}: " + (", ".join(e.evidence() for e in reacted[l][:3]) or "nothing new")
                            for l in down))
    touched = {label: [e for e in w.window(label).events if e.seq > before[label][1] and flip_trace(e)]
               for label in up}
    rep.check("up_windows_untouched", not any(touched.values()),
              "; ".join(f"{l}: " + (", ".join(e.evidence() for e in touched[l][:3]) or "no new bridge line")
                        for l in up) or "no window was up")
    key_after(w, rep)
    rep.end_stage()
    if not down and rep.current["result"] == "pass":
        raise CouldNotRun("no channel the flip could turn on: no window the agent re-arms was down before the "
                          "flip (the flip reached every CLI: write1_seen_by_every_cli); run it again while a "
                          "window is down, or read the passive drill")


def delivery_timings(rep: Report, ep: Optional[dict], suffix: str = "") -> None:
    """How long after write 1 each window's CLI saw settings.json change (the agent's
    evidence that the write reached the processes; the extension's own watcher logs
    nothing)."""
    for label, seconds in sorted(((ep or {}).get("settings_seen_s") or {}).items()):
        rep.data["timings"].setdefault(f"write1_seen_by_cli_s_{label}{suffix}", seconds)


def key_after(w: World, rep: Report) -> None:
    s = sig.read_settings(w.settings)
    rep.check("settings_key_after", s.key == "true" and s.key_index() == w.key_index,
              f"remoteControlAtStartup {s.key} at position {s.key_index()} (was {w.key_index})")


def after_switch(w: World, rep: Report, target: str, t0: float, before: Dict[str, tuple],
                 strict: bool = True, passive: bool = False) -> None:
    """The checks after one switch. strict: no window had Remote Control up before it
    means the switch can prove nothing (could not run); otherwise (the switch back
    after a failed first reconnect) it is a failed check. passive: a switch cswap auto
    made, first seen at a poll: ~/.claude.json is evidence, not a check (a window's CLI
    can write its old account back ~2 s after the switch, before the poll looks; cswap
    writes that file before sequence.json, so a moved sequence.json is a whole switch).
    The drill's own switches are checked right after cswap returns."""
    a = w.a
    rep.check("sequence_active", bool(wait_for(lambda: w.active() == target, 10)),
              f"cswap's sequence.json says account {w.active()}")
    shown = f"~/.claude.json account {sig.short(sig.claude_identity(w.claude_json)[0])}"
    if passive:
        rep.evidence(shown + (" (the new account)" if w.identity_ok(target) else
                              " (not the new account: a window's CLI wrote its old account back; a note, as for "
                              "the agent)"))
    else:
        rep.check("claude_json", bool(wait_for(lambda: w.identity_ok(target), 10)),
                  f"~/.claude.json account {sig.short(sig.claude_identity(w.claude_json)[0])}")
    up_before = sorted(label for label, st in before.items() if st[0] == "up")
    if not up_before:
        if strict:
            raise CouldNotRun("no VS Code window had Remote Control up before the switch: nothing to prove")
        rep.check("bridges_stopped", False, "no window had Remote Control up before the switch back "
                                            "(the reconnect after the first switch failed)")
        key_after(w, rep)
        return

    def stops(label: str) -> List[sig.Event]:
        win = w.window(label)
        return [e for e in (win.events if win else [])
                if sig.is_account_change_failure(e) and (e.utc or 0) >= t0 - SLACK]

    def all_stopped():
        w.refresh()
        return all(stops(label) for label in up_before)
    stopped = bool(wait_for(all_stopped, 30))
    rep.check("bridges_stopped", stopped,
              ", ".join(up_before) + " stopped by the account change" if stopped else
              "not every window that was up logged its bridge stopped: " + ", ".join(
                  l for l in up_before if not stops(l)))
    firsts = [e.utc for l in up_before for e in stops(l) if e.utc]
    if firsts:
        rep.data["timings"].setdefault(f"switch_to_stop_s_account_{target}", round(min(firsts) - t0, 2))
    ep = wait_for(lambda: (lambda e: e if e.get("account") == target and (e.get("started_at") or 0) >= t0 - 30
                           and e.get("phase") == "done" else None)(w.last_episode()), a.outcome_timeout)
    rep.check("episode", bool(ep) and ep.get("outcome") == "reconnected",
              f"episode {ep.get('id')} ({ep.get('trigger')}): {ep.get('outcome')} {ep.get('reason') or ''}".strip()
              if ep else f"no finished episode for account {target} within {a.outcome_timeout:g} s")
    delivery_timings(rep, ep, f"_account_{target}")
    w.refresh()
    mapped, _ = w.mapped()
    details, oks = [], []
    for label in up_before:
        win = w.window(label)
        fails = stops(label)
        if not fails:
            oks.append(False)
            details.append(f"{label}: no stop line")
            continue
        anchor = fails[-1].seq
        live = len(mapped.get(label, [])) or None
        needed, _ = sig.down_bridges([e for e in win.events if e.seq <= anchor], live=live)
        proof = sig.window_proof(win.events, anchor, needed, shared=(live or 0) > 1)
        ok = proof.proven and not proof.by_owner
        oks.append(ok)
        how = "+".join(sorted(set(proof.decisions))) or "-"
        details.append(f"{label}: " + (f"back ({how})" if ok else
                                        "reconnected by the owner's click, not by the flip" if proof.by_owner else
                                        f"not back: {proof.why}"))
        connects = [e for e in win.events if e.seq > anchor and e.kind == "state" and e.state == "connected"]
        if ok and ep and ep.get("flip_time") and connects and connects[0].utc:
            rep.data["timings"].setdefault(f"flip_to_connected_s_account_{target}",
                                           round(connects[0].utc - ep["flip_time"], 2))
        if ok and "vetoed" in proof.decisions:
            rep.data["notes"].append(f"{label}: a fresh, non-persisted Remote Control session was created on "
                                     f"account {target} (archive it at claude.ai/code at leisure)")
    rep.check("windows_up", all(oks), "; ".join(details))
    key_after(w, rep)
    if a.terminal and w.terminal_started:
        rep.check("terminal_reconnected", terminal_back(w, t0), "rc_watcher typed /remote-control into "
                                                                 "rc-drill and saw it reconnect")


def terminal_back(w: World, t0: float) -> bool:
    def seen():
        lines = [line for line in w.watcher_log() if TERMINAL + ":" in line and _log_time(line) >= t0 - 2]
        return any("typed /remote-control" in line for line in lines) and any("reconnected" in line for line in lines)
    return bool(wait_for(seen, w.a.outcome_timeout))


def _log_time(line: str) -> float:
    try:
        return time.mktime(time.strptime(line[:19], "%Y-%m-%dT%H:%M:%S"))
    except ValueError:
        return 0.0


def gates(w: World, now: float) -> List[str]:
    a = w.a
    reasons = []
    view = cswap_accounts.load_view(w.cfg, now)
    if view is None:
        reasons.append("usage: cswap's usage readings cannot be read")
    else:
        for n in view.sequence:
            acct = view.accounts.get(n)
            if acct is None or acct.disabled:
                continue
            if not acct.fresh(now, a.usage_max_age_minutes * 60):
                reasons.append(f"usage: account {n}'s reading is older than {a.usage_max_age_minutes:g} min")
                continue
            over = acct.over(a.usage_max, now)
            if over:
                reasons.append(f"usage: account {n} at " + ", ".join(f"{name} {pct:.0f}%" for name, pct, _ in over)
                               + f" (the drill needs every window below {a.usage_max:g}%)")
        if view.last_switch_at is not None and now - view.last_switch_at < a.cooldown_seconds:
            reasons.append(f"cooldown: cswap auto switched {now - view.last_switch_at:.0f} s ago "
                           f"(waits {a.cooldown_seconds:g} s)")
    guard_at = w.last_guard_switch()
    if guard_at is not None and now - guard_at < a.cooldown_seconds:
        reasons.append(f"cooldown: the never-idle guard switched {now - guard_at:.0f} s ago "
                       f"(waits {a.cooldown_seconds:g} s)")
    if cswap_lock_held(w.cswap):
        reasons.append("cswap_lock: cswap holds its lock")
    busy = [s for s in w.sessions() if not (s.status == "idle" and s.status_since is not None
                                             and now - s.status_since >= a.idle_minutes * 60)]
    if busy:
        reasons.append("idle: " + ", ".join(f"{s.name or s.pid} is {s.status or 'unknown'}" for s in busy)
                       + f" (every session must be idle for {a.idle_minutes:g} min)")
    activity = max([w.observe_start] + [x.last_webview_seen or 0 for x in w.windows.values()])
    if now - activity < a.quiet_minutes * 60:
        reasons.append(f"quiet: the last webview request was {now - activity:.0f} s ago "
                       f"(needs {a.quiet_minutes:g} min)")
    recent = [e for x in w.windows.values() for e in x.events
              if e.kind == "state" and e.utc is not None and now - e.utc < a.extension_quiet_seconds]
    if recent:
        reasons.append(f"extension_quiet: a Remote Control state line {now - max(e.utc for e in recent):.0f} s ago")
    if not any(st[0] == "up" for st in w.states().values()):
        reasons.append("rc_up: no VS Code window has Remote Control up, so a switch would prove nothing (the agent "
                       "re-arms a window an earlier switch left down; one failed on /login needs the owner)")
    return reasons


def live_stage(w: World, rep: Report) -> None:
    a = w.a
    rep.stage("D-gates")
    deadline = time.time() + a.wait_hours * 3600
    while True:
        w.refresh()
        reasons = gates(w, time.time())
        if not reasons:
            break
        if time.time() >= deadline:
            rep.check("gates", False, "; ".join(reasons))
            raise CouldNotRun("; ".join(reasons))
        time.sleep(a.poll)
    rep.check("gates", True, "usage, cooldown, cswap lock, owner idle and quiet, extension quiet: all clear")
    rep.end_stage()
    orig = w.active()
    view = cswap_accounts.load_view(w.cfg)
    others = [n for n in (view.sequence if view else [])
              if n != orig and n in view.accounts and not view.accounts[n].disabled]
    if not orig or not others:
        raise CouldNotRun("no second account to switch to")
    other = others[0]
    lines_before = w.switch_lines()
    auto_before = (w.last_auto_switch(), w.last_guard_switch())
    id_before = w.identity()
    back_at = time.time() + a.hold_seconds + a.outcome_timeout
    w.notify(f"Remote Control drill: switching to account {other} now ({hhmm(time.time())}) and back to account "
             f"{orig} at about {hhmm(back_at)}")
    rep.stage("D-switch")
    before = w.states()
    t0 = time.time()
    sw = {"switched": False, "made": False, "reconciled": False, "reason": "not run", "from": None, "to": None}
    try:
        cswap_switch(w, other, into=sw)
        rep.evidence(f"cswap switch {other} --json at {stamp(t0)}: switched={sw['switched']} reason={sw['reason']}")
        if sw["made"]:
            rep.check("switched", True, f"account {orig} -> {other}" + (
                f" (reconciled: cswap answered {sw['reason']} because ~/.claude.json showed account {other}, and "
                "moved sequence.json)" if sw["reconciled"] else ""))
        elif w.identity() != id_before and w.active() == orig:
            # cswap writes ~/.claude.json before sequence.json: one cut short between them
            # leaves the login on the other account and cswap's sequence on this one.
            rep.check("switched", False, f"cswap switch {other} was cut short ({sw['reason']}) after it moved "
                                         f"~/.claude.json and before sequence.json: the machine is half-switched; "
                                         f"switching back to account {orig}")
            return
        else:
            rep.check("switched", False, f"cswap did not switch: {sw['reason']}")
            if w.active() == orig:
                raise CouldNotRun(f"cswap did not switch ({sw['reason']})")
        after_switch(w, rep, other, t0, before)
        rep.end_stage()
        time.sleep(a.hold_seconds)
    finally:
        with shielded():                  # the switch back always finishes, whatever stops the drill
            if _STOP["signal"] and sw["reason"] != "not run" and not rep.current["evidence"]:
                rep.evidence(f"cswap switch {other} --json (finished under the stop): switched={sw['switched']} "
                             f"reason={sw['reason']}")
            rep.end_stage()
            # A switch was made when cswap said so, when its sequence moved, or when the
            # identity moved without it (a cswap cut short: `cswap switch <orig>` repairs it,
            # cswap reading the current account from ~/.claude.json).
            if sw["made"] or w.active() != orig or w.identity() != id_before:
                switch_back(w, rep, orig, other, lines_before, auto_before, made=1 if sw["made"] else 0)


def switch_back(w: World, rep: Report, orig: str, other: str, lines_before: int,
                auto_before: Tuple[Optional[float], Optional[float]], made: int) -> None:
    """`cswap switch <original> --json`, always; then (unless the drill was stopped or someone
    else switched back first) the checks for the original account, the invariants, and the
    end notification. made: the drill's own switches that cswap made so far (0 or 1).
    Back means sequence.json and ~/.claude.json both on the original account, whoever
    put them there."""
    rep.stage("D-switch-back")
    before = w.states()
    t1 = time.time()
    sw2 = cswap_switch(w, orig)
    made += 1 if sw2["made"] else 0
    back = bool(wait_for(lambda: w.active() == orig and w.identity_ok(orig), 10, stoppable=False))
    stranger = back and not sw2["made"] and sw2["reason"] == "already-active"
    rep.check("switched_back", back, f"cswap switch {orig} --json: switched={sw2['switched']} reason={sw2['reason']}"
              + (f"; reconciled: ~/.claude.json showed account {orig} (written back), and cswap moved "
                 "sequence.json" if sw2["reconciled"] else "")
              + ("; someone else had switched back to it during the hold (the never-idle guard, cswap auto or the "
                 "owner)" if stranger else "")
              + ("" if back else f"; sequence.json says {w.active()}, ~/.claude.json "
                                 f"{sig.short(w.identity()) or '-'}"))
    if not back:
        w.alarm(f"Remote Control drill: the switch back FAILED — still on account {other} (cswap says "
                f"{w.active()}); run: cswap switch {orig}")
    elif _STOP["signal"]:
        rep.evidence(f"the drill was stopped by {_STOP['signal']}: switched back at once; the checks for account "
                     f"{orig} were not run")
    elif stranger:
        rep.evidence(f"the checks for account {orig} were not run: the drill did not make that switch")
    else:
        after_switch(w, rep, orig, t1, before, strict=False)
    rep.end_stage()
    rep.stage("invariants")
    gained = w.switch_lines() - lines_before
    rep.check("two_switch_lines", gained == 2 and made == 2,
              f"claude-swap.log gained {gained} 'Switched from account' line(s); the drill's own cswap calls switched "
              f"{made} time(s)" + ("" if gained == made else
                                   f": someone else switched {gained - made:+d} time(s) during the drill"))
    auto_after = (w.last_auto_switch(), w.last_guard_switch())
    rep.check("autoswitch_untouched", auto_after == auto_before,
              "neither cswap auto nor the never-idle guard switched during the drill" if auto_after == auto_before
              else f"cswap auto's last switch {stamp(auto_after[0])}, the guard's {stamp(auto_after[1])} "
                   f"(were {stamp(auto_before[0])}, {stamp(auto_before[1])})")
    rep.end_stage()
    where = (f"back on account {orig}" + (" (someone else switched back during the hold)" if stranger else "")
             if back else f"still on account {other}")
    if _STOP["signal"]:
        w.notify(f"Remote Control drill stopped by {_STOP['signal']}: {where}")
    else:
        w.notify(f"Remote Control drill finished: {'PASS' if rep.passed() else 'FAIL'}; {where}")


def passive_stage(w: World, rep: Report) -> None:
    a = w.a
    rep.stage("D-passive")
    first = w.active()
    rep.evidence(f"waiting up to {a.wait_hours:g} h for cswap auto to switch away from account {first}")
    deadline = time.time() + a.wait_hours * 3600
    before = w.states()
    while True:
        w.refresh()
        acct = w.active()
        if acct and first and acct != first:
            seen = time.time()
            break
        before = w.states()
        if time.time() >= deadline:
            raise CouldNotRun(f"no account switch within {a.wait_hours:g} h")
        time.sleep(min(a.poll, 2.0))
    # Dated by cswap's own stamp (the agent dates it the same way), not by this poll, which
    # may come up to a poll late: switch_to_stop is then cswap's switch to the CLI's stop.
    stamped = rc_reconnect.cswap_switched_at(w.cfg, seen)
    t0 = seen if stamped is None else min(seen, stamped)
    rep.evidence(f"cswap switched {first} -> {acct} (seen {stamp(seen)}; "
                 + (f"cswap's stamp {stamp(stamped)})" if stamped is not None else "no fresh cswap stamp)"))
    after_switch(w, rep, acct, t0, before, passive=True)
    rep.end_stage()


def teardown(w: World, rep: Report) -> None:
    a = w.a
    if not w.terminal_started and not w.children:
        return
    rep.stage("E-teardown")
    if w.terminal_started:
        run(["tmux", "-L", a.tmux_socket, "send-keys", "-t", TERMINAL, "-l", "/exit"], timeout=10)
        run(["tmux", "-L", a.tmux_socket, "send-keys", "-t", TERMINAL, "Enter"], timeout=10)
        time.sleep(1.0)
        run(["tmux", "-L", a.tmux_socket, "kill-session", "-t", TERMINAL], timeout=10)
        gone = run(["tmux", "-L", a.tmux_socket, "has-session", "-t", TERMINAL], timeout=10).returncode != 0
        rep.evidence("throwaway terminal session " + ("closed" if gone else "STILL RUNNING: kill it by hand"))
        rep.data["notes"].append("the throwaway terminal session registered a Remote Control session named "
                                 "rc-drill on each account it ran on (archive at claude.ai/code at leisure)")
    for proc in w.children:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
    rep.end_stage("done")


def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="The Remote Control live drill (run by the parent agent).")
    p.add_argument("--mode", choices=["passive", "flip", "live"], default="passive")
    p.add_argument("--live", "--allow-switch", dest="live", action="store_true",
                   help="opt-in: one real `cswap switch` and back (same as --mode live)")
    p.add_argument("--terminal", action="store_true", help="also a throwaway tmux terminal session")
    p.add_argument("--skip-tests", action="store_true")
    p.add_argument("--out-dir", default=str(DEFAULT_OUT))
    p.add_argument("--wait-hours", type=float, default=6.0)
    p.add_argument("--poll", type=float, default=60.0, help="seconds between safety checks (live)")
    p.add_argument("--hold-seconds", type=float, default=120.0)
    p.add_argument("--outcome-timeout", type=float, default=240.0)
    p.add_argument("--usage-max", type=float, default=80.0)
    p.add_argument("--usage-max-age-minutes", type=float, default=15.0)
    p.add_argument("--cooldown-seconds", type=float, default=300.0)
    p.add_argument("--idle-minutes", type=float, default=10.0)
    p.add_argument("--quiet-minutes", type=float, default=10.0)
    p.add_argument("--extension-quiet-seconds", type=float, default=60.0)
    p.add_argument("--heartbeat-max-age", type=float, default=180.0)
    p.add_argument("--home", default=str(Path.home()))
    p.add_argument("--vscode-logs", default=None)
    p.add_argument("--cswap-bin", default=str(Path.home() / ".local" / "bin" / "cswap"))
    p.add_argument("--claude-bin", default=str(Path.home() / ".local" / "bin" / "claude"))
    p.add_argument("--launchctl", default="/bin/launchctl")
    p.add_argument("--tmux-socket", default="claude")
    p.add_argument("--terminal-cwd", default=str(REPO))
    p.add_argument("--terminal-timeout", type=float, default=90.0)
    p.add_argument("--watcher-poll", type=float, default=20.0)
    p.add_argument("--no-notify", action="store_true")
    p.add_argument("--guard-dir", default="", help="a guard dir other than ~/.claude/usage-guard (one merely "
                                                   "inherited from the shell is refused)")
    p.add_argument("--cswap-dir", default="", help="a cswap dir other than the configured one (likewise)")
    return p.parse_args(argv)


def main(argv: Optional[List[str]] = None) -> int:
    a = parse_args(argv)
    refused = rc_reconnect.inherited_dirs(a.guard_dir, a.cswap_dir, "the drill would read the agent's status, "
                                          "consent and heartbeat, ask for its flip, take its lock and read the "
                                          "guard's switch record there, and switch cswap by it")
    if refused:
        print("rc_drill: refusing (nothing done): " + "; ".join(refused), file=sys.stderr)
        return 2
    rc_reconnect.name_dirs(a.guard_dir, a.cswap_dir)
    mode = "live" if a.live else a.mode
    out_dir = Path(a.out_dir).expanduser()
    out_dir.mkdir(parents=True, exist_ok=True)
    rep = Report(out_dir, mode)
    w = World(a, out_dir)
    install_signal_handlers()
    lock = None
    if mode == "live":
        # One live drill at a time: a second one would take the first one's target for the
        # original account and leave the owner there (rc_reconnect.py and guard_switch.py
        # lock the same way).
        lock = rc_watcher.acquire_lock(w.gdir / LOCK_FILE)
        if lock is None:
            rep.stage("0-preflight")
            rep.check("drill_lock", False, f"{w.gdir / LOCK_FILE} is held")
            return rep.finish("could-not-run", "another live drill is running (it holds "
                                                f"{w.gdir / LOCK_FILE}); nothing done")
    try:
        if not preflight(w, rep, mode):
            failed = [c["name"] for c in rep.current["checks"] if not c["ok"]]
            return rep.finish("could-not-run", "preflight: " + ", ".join(failed))
        if not a.skip_tests and not offline_tests(w, rep):
            return rep.finish("fail", "the offline suite fails")
        if a.terminal:
            start_terminal(w, rep, need_watcher=mode != "flip")
        if mode == "flip":
            flip_stage(w, rep)
        elif mode == "live":
            live_stage(w, rep)
        else:
            passive_stage(w, rep)
    except Killed as exc:                 # later signals are ignored (_on_signal): the report is written
        teardown(w, rep)
        back = [c["ok"] for s in rep.data["stages"] for c in s["checks"] if c["name"] == "switched_back"]
        if not back:                      # switch_back notifies when it ran; a stopped drill is never silent
            w.notify(f"Remote Control drill stopped by {exc.name}: no switch had been made")
        code = rep.finish("killed", f"stopped by {exc.name}"
                          + ("; switched back" if back == [True] else
                             "; the switch back FAILED" if back else "; no switch had been made"))
        return 1 if back == [False] else code
    except CouldNotRun as exc:
        teardown(w, rep)
        return rep.finish("could-not-run", str(exc))
    except Exception as exc:  # noqa: BLE001 - the report must still be written
        teardown(w, rep)
        return rep.finish("fail", f"the drill crashed: {exc!r}")
    teardown(w, rep)
    return rep.finish("pass" if rep.passed() else "fail")


if __name__ == "__main__":
    sys.exit(main())
