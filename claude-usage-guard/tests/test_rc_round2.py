"""Verification round 2's findings, as regressions (fix round 3).

The refuter's probes (run folder 20261010_rc_reconnect, scratch_refute_r2/
refute_r2_tests.py and refute_r2b_tests.py) and the test verifier's real
temp-file suffix probe (scratch_verify_tests_r2/test_real_temp_suffix.py),
with their expectations turned to the fixed behaviour. Same scratch world as
test_rc_reconnect.py: HOME, the guard dir and the cswap dir under tmp_path;
cswap, launchctl, osascript and healthchecks.io are the lab's recording stubs;
the VS Code window is the fake extension host or a window log the test writes
line by line in the real 2.1.282-2.1.296 formats.
"""
from __future__ import annotations

import json
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from rc_lab import INSTALLER, KEY, RC_DRILL, SETTINGS, Healthcheck, RcLab, wait_until  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import rc_signals  # noqa: E402

SID = "0000000a-1111-4222-8333-444444444441"
BIN = "/Users/someone/.vscode/extensions/anthropic.claude-code-2.1.300-darwin-arm64/resources/native-binary/claude"
ACCOUNT_CHANGED = ("signed-in claude.ai account or organization changed on this machine — run /remote-control to "
                   "start a session for the current account, or /login to switch back, then /remote-control")
LOST = "connection to claude.ai lost"
WINDOW1 = "20261011T090000/window1"
# Real temp-file lines (window1 2.1.292 and window2 2.1.282; paths replaced, suffixes as written).
REAL_HEX = ("2026-10-12 13:13:21.525 [info] From claude: 2026-10-12T11:13:21.525Z [DEBUG] Writing to temp file: "
            "/Users/someone/dev/split_mutants.py.tmp.34717.c64a1cc59b08")
REAL_HEX_282 = ("2026-09-28 22:20:42.751 [info] From claude: 2026-09-29T05:20:42.751Z [DEBUG] Writing to temp file: "
                "/Users/someone/.claude.json.tmp.3221.b0e820d80bdb")


@pytest.fixture
def lab(tmp_path):
    lab = RcLab(tmp_path)
    yield lab
    lab.close()


@pytest.fixture
def hc():
    check = Healthcheck()
    yield check
    check.close()


def _prefix() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]


def _utc() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def ext_line(msg: str, level: str = "info") -> str:
    return f"{_prefix()} [{level}] {msg}"


def cli_line(msg: str, level: str = "DEBUG") -> str:
    return f"{_prefix()} [info] From claude: {_utc()} [{level}] {msg}"


def append(path: Path, *lines: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:
        for line in lines:
            f.write(line + "\n")


def live_process(lab) -> subprocess.Popen:
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(300)"])
    lab.procs.append(proc)
    return proc


def register(lab, pid: int, cwd: str, name: str = "hand-session", entrypoint: str = "claude-vscode",
             kind: str = "interactive", started_ms: int = 0) -> Path:
    """A registry entry as ~/.claude/sessions/<pid>.json holds it today (procStart and
    pidDomain included)."""
    now_ms = int(time.time() * 1000)
    started = started_ms or now_ms
    path = lab.home / ".claude" / "sessions" / f"{pid}.json"
    path.write_text(json.dumps({"pid": pid, "sessionId": SID, "cwd": cwd, "kind": kind, "entrypoint": entrypoint,
                                "version": "2.1.300", "name": name, "status": "busy", "startedAt": started,
                                "procStart": started, "pidDomain": "local", "updatedAt": now_ms,
                                "statusUpdatedAt": now_ms}))
    return path


def launch_lines(lab, channel: str, pid: int) -> list:
    cwd = str(lab.root / "project1")
    return [ext_line(f"Launching Claude on channel: {channel}"),
            ext_line(f"Spawning Claude with SDK query function - cwd: {cwd}, permission mode: default, "
                     f"version: 2.1.300, {BIN}, resume: {SID}"),
            cli_line(f"Writing to temp file: {lab.home}/.claude.json.tmp.{pid}.a1b2c3d4e5f6")]


def up_window_log(lab, channel: str, pid: int, cse: str) -> Path:
    log = lab.window_log(1)
    append(log, *launch_lines(lab, channel, pid),
           cli_line(f"[remote-bridge] Created session {cse}"),
           cli_line("[bridge:sdk] State change: ready"), cli_line("[bridge:sdk] State change: connected"))
    return log


def stop_lines(log: Path, cse: str) -> None:
    """What the CLI logs ~2 s after a switch, in the wording the agent knows."""
    append(log, ext_line("The signed-in account changed outside this window (another account signed in); "
                         "refreshing every webview"),
           cli_line(f"[remote-bridge] Signed-in account changed under {cse} (owner_changed) — stopping"),
           cli_line(f"[bridge:sdk] State change: failed — {ACCOUNT_CHANGED}"))


def fresh_reconnect_lines(log: Path, cse: str) -> None:
    """What a flip that turned the channel on logs on the other account: a fresh session."""
    append(log, cli_line(f"[remote-bridge] Created session {cse}"), cli_line("[bridge:sdk] State change: ready"),
           cli_line("[bridge:sdk] Reattach was vetoed on owner identity — the transcript record is left in place; "
                    "this bridge is not persisted", "WARN"),
           cli_line("[bridge:sdk] State change: connected"))


def fails_naming(hc, text: str) -> bool:
    return any(text in body for _, _, body in hc.fails())


def window_rc(lab) -> list:
    return [w.get("rc") for w in lab.status().get("windows", [])]


class KeyWatch(threading.Thread):
    """Counts the flip's writes as the owner's disk shows them: the key leaving
    settings.json (write 1) and coming back (write 2)."""

    def __init__(self, path: Path):
        super().__init__(daemon=True)
        self.path = path
        self.removed = 0
        self.restored = 0
        self.present = None
        self.stopping = False
        self.start()

    def run(self) -> None:
        while not self.stopping:
            try:
                present = KEY in json.loads(self.path.read_text())
            except (OSError, ValueError):
                time.sleep(0.005)
                continue
            if self.present is True and not present:
                self.removed += 1
            if self.present is False and present:
                self.restored += 1
            self.present = present
            time.sleep(0.01)

    def wait_removed(self, n: int, timeout: float = 25) -> None:
        wait_until(lambda: self.removed >= n, timeout, f"write 1 of flip {n}")

    def wait_restored(self, n: int, timeout: float = 10) -> None:
        wait_until(lambda: self.restored >= n, timeout, f"write 2 of flip {n}")


def install_agent(lab) -> None:
    out = subprocess.run([sys.executable, str(INSTALLER), "--install", "--no-healthcheck", "--allow-settings-edit",
                          "--plist-dir", str(lab.root / "LaunchAgents"), "--launchctl", str(lab.launchctl),
                          "--guard-dir", str(lab.guard), "--cswap-dir", str(lab.cswap)],
                         capture_output=True, text=True, timeout=60, env=lab.env())
    assert out.returncode == 0, out.stdout + out.stderr


def installer(lab, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, str(INSTALLER), *args, "--plist-dir", str(lab.root / "LaunchAgents"),
                           "--launchctl", str(lab.launchctl), "--guard-dir", str(lab.guard),
                           "--cswap-dir", str(lab.cswap)], capture_output=True, text=True, timeout=60, env=lab.env())


def check(lab) -> subprocess.CompletedProcess:
    lab.mark_agent_running()
    return subprocess.run([sys.executable, str(INSTALLER), "--check", "--launchctl", str(lab.launchctl),
                           "--guard-dir", str(lab.guard), "--cswap-dir", str(lab.cswap)],
                          capture_output=True, text=True, timeout=60, env=lab.env())


# --- verify F1: the CLI's real temp-file names (12 hex characters after the pid) ------------------------

def test_the_cli_pid_is_read_from_a_real_temp_file_line():
    ev = rc_signals.parse_line(REAL_HEX)

    assert (ev.kind, ev.pid) == ("tmp_write", 34717)


def test_the_cli_pid_is_read_from_a_real_2_1_282_temp_file_line():
    ev = rc_signals.parse_line(REAL_HEX_282)

    assert (ev.kind, ev.pid) == ("tmp_write", 3221)


def test_a_session_named_only_by_real_temp_file_lines_is_mapped_to_its_window(tmp_path):
    d = tmp_path / "logs" / "20261010T000000" / "window1" / "exthost" / "Anthropic.claude-code"
    d.mkdir(parents=True)
    (d / "Claude VSCode.log").write_text(REAL_HEX + "\n")
    wl = rc_signals.WindowLog(d / "Claude VSCode.log")
    wl.load()
    s = rc_signals.RegSession(pid=34717, session_id="0000000c-1111-4222-8333-444444444443", cwd="/w",
                              kind="interactive", entrypoint="claude-vscode", version="2.1.292", name="tab",
                              status="busy", status_since=None,
                              started=datetime(2026, 10, 10, 12, 22, 35, tzinfo=timezone.utc).timestamp())

    mapped, unmapped = rc_signals.session_index([s], [wl])

    assert {label: [x.pid for x in ss] for label, ss in mapped.items()} == {"20261010T000000/window1": [34717]}
    assert unmapped == []


def test_the_agent_watches_a_window_whose_launch_lines_rotated_out_on_real_temp_file_lines(lab, hc):
    """No launch, spawn or session-id line left; the CLI writes its files (12-hex
    suffixes) and its bridge is connected: a freshly started agent finds the session."""
    proc = live_process(lab)
    log = lab.window_log(1)
    append(log, cli_line(f"Writing to temp file: {lab.home}/.claude.json.tmp.{proc.pid}.c64a1cc59b08"),
           cli_line("[remote-bridge] Created session cse_01HandAaaaBbbbCccc"),
           cli_line("[bridge:sdk] State change: ready"), cli_line("[bridge:sdk] State change: connected"),
           cli_line(f"Writing to temp file: {lab.home}/notes.md.tmp.{proc.pid}.2ed6143c36ac"))
    register(lab, proc.pid, str(lab.root / "p1"), name="real-shape", started_ms=int((time.time() - 60) * 1000))
    lab.daemon("--healthcheck-url", hc.url, "--down-minutes", "0.01")

    wait_until(lambda: lab.status().get("windows") is not None and len(hc.hits) >= 8, 30, "a few ticks")

    st = lab.status()
    assert st["unmapped_sessions"] == []
    assert [(w["window"], w["rc"]) for w in st["windows"]] == [(WINDOW1, "up")]
    assert hc.fails() == []


# --- R2a: a reconnect that failed on the network is retried, bounded, without a switch -----------------

def network_failed_episode(lab, kw: KeyWatch, log: Path) -> None:
    """The switch stops the bridge; both flips' toggles fail on the network."""
    lab.set_account(2)
    append(log, cli_line("[remote-bridge] Signed-in account changed under cse_01NetAaaaBbbbCccc (owner_changed) — "
                         "stopping"),
           cli_line(f"[bridge:sdk] State change: failed — {ACCOUNT_CHANGED}"))
    for attempt in (1, 2):
        kw.wait_removed(attempt)
        kw.wait_restored(attempt)
        append(log, cli_line(f"[bridge:sdk] State change: failed — {LOST}"),
               ext_line(f"Remote Control could not be turned on for channel netchan01 after the "
                        f"remoteControlAtStartup setting changed: Error: {LOST}", "error"))
    lab.wait_log("not-reconnected", 25)


def net_window(lab) -> Path:
    log, cwd = lab.window_log(1), str(lab.root / "project1")
    pid = live_process(lab).pid
    append(log, *launch_lines(lab, "netchan01", pid),
           cli_line("[remote-bridge] Created session cse_01NetAaaaBbbbCccc"),
           cli_line("[bridge:sdk] State change: ready"), cli_line("[bridge:sdk] State change: connected"))
    register(lab, pid, cwd)
    return log


def test_a_reconnect_that_failed_on_the_network_is_retried_after_a_backoff_without_a_switch(lab, hc):
    log = net_window(lab)
    kw = KeyWatch(lab.settings_path)
    lab.daemon("--healthcheck-url", hc.url, "--down-minutes", "0.02", "--settle-seconds", "1",
               "--recovery-minutes", "0.05,0.05,0.05")
    wait_until(lambda: window_rc(lab) == ["up"], 15, "the window up")
    network_failed_episode(lab, kw, log)
    assert any("not come back" in a for a in lab.alerts())

    kw.wait_removed(3, timeout=20)                 # the network is back; no switch
    kw.wait_restored(3)
    fresh_reconnect_lines(log, "cse_01NetDdddEeeeFfff")

    lab.wait_log("reconnected (account 2", 20)
    wait_until(lambda: window_rc(lab) == ["up"], 15, "the window up again")
    assert "trigger: recovery" in lab.log()
    assert json.loads((lab.cswap / "sequence.json").read_text())["activeAccountNumber"] == 2
    assert "Remote Control back in" in lab.log()


def test_the_retries_stop_after_their_bound(lab):
    """Three recovery flips at most (per window and day), then nothing until a switch."""
    log = net_window(lab)
    kw = KeyWatch(lab.settings_path)
    lab.daemon("--down-minutes", "0.02", "--settle-seconds", "1", "--recovery-minutes", "0.02,0.02,0.02")
    wait_until(lambda: window_rc(lab) == ["up"], 15, "the window up")
    network_failed_episode(lab, kw, log)

    for n in (3, 4, 5):
        kw.wait_removed(n, timeout=20)
        kw.wait_restored(n)
        append(log, cli_line(f"[bridge:sdk] State change: failed — {LOST}"))
    time.sleep(5)

    assert kw.removed == 5
    assert lab.log().count("trigger: recovery") == 3


def test_the_outside_check_answering_again_retries_at_once(lab, hc):
    """The agent's own witness that the network is back: a healthcheck ping that
    answers after failing. One recovery flip then, not after the (here 1 h) backoff."""
    log = net_window(lab)
    kw = KeyWatch(lab.settings_path)
    hc.status = 503                                # the network is down: the outside check does not answer
    lab.daemon("--healthcheck-url", hc.url, "--down-minutes", "0.02", "--settle-seconds", "1",
               "--recovery-minutes", "60,60,60")
    wait_until(lambda: window_rc(lab) == ["up"], 15, "the window up")
    network_failed_episode(lab, kw, log)
    time.sleep(2)
    removed_while_down = kw.removed

    hc.status = 200

    kw.wait_removed(3, timeout=20)
    assert removed_while_down == 2
    assert "trigger: recovery" in lab.log()


# --- R2b: a persistent error in the tick ---------------------------------------------------------------

def test_a_persistent_tick_error_is_reported_at_the_tick_rate_and_spares_the_running_episode(lab, hc):
    """A deterministic bug in the tick path (here: rc_agents.json naming a heartbeat file
    by a number) is alerted once and reported to the outside check once per tick, not
    once per poll; the switch that comes meanwhile is still re-armed and proven."""
    (lab.guard / "rc_agents.json").write_text(json.dumps({"rc_watcher_heartbeat": 123}))
    fake = lab.fake("--channel", "ch1:connected")
    lab.daemon("--healthcheck-url", hc.url, "--poll", "0.1", "--tick", "2")
    lab.wait_log("internal error", 15)
    before = len(hc.fails())
    time.sleep(3)
    fails_in_3s = len(hc.fails()) - before

    lab.set_account(2)

    lab.wait_log("reconnected (account 2", 30)
    assert fails_in_3s <= 3                       # a poll-rate agent sent >= 12
    assert fake.toggles() == ["ch1 on"]
    assert len(lab.alerts()) == 1
    assert "internal error" in lab.alerts()[0]


# --- R2c: a switch and back inside the settle, with reworded stop lines ---------------------------------

def test_a_switch_and_back_within_the_settle_with_reworded_stop_lines_is_re_armed(lab):
    """1 -> 2 -> 1 within the settle, the stop lines in a wording the agent cannot
    read: the window the first switch stopped is still expected to stop (the replaced
    episode's expectation carries over): alerted as a format change and re-armed."""
    fake = lab.fake("--channel", "ch1:connected", "--new-stop-wording")
    lab.daemon("--settle-seconds", "3")

    lab.set_account(2)
    wait_until(lambda: "Bridge state -> failed" in fake.text(), 10, "the reworded stop")
    lab.set_account(1)

    lab.wait_log("reconnected (account 1", 25)
    assert fake.toggles() == ["ch1 on"]
    assert "may have changed" in lab.alerts()[0]
    assert window_rc(lab) == ["up"]


# --- R2d / R2h: a reconnect with no reattach decision line ---------------------------------------------

def test_a_window_whose_remote_control_never_connected_is_proven_on_its_first_connect(lab):
    """Auto-connect failed at the tab's start (the network); the switch re-arms the
    window and its first connect logs 'Created session', ready, connected and no
    decision line (no record to decide on): proven, one flip, no 'did not come back'."""
    log, cwd = lab.window_log(1), str(lab.root / "project1")
    pid = live_process(lab).pid
    append(log, *launch_lines(lab, "firstchan1", pid),
           cli_line(f"[bridge:sdk] State change: failed — {LOST}"),
           ext_line(f"Remote Control auto-enable failed: Error: {LOST}", "error"))
    register(lab, pid, cwd)
    kw = KeyWatch(lab.settings_path)
    lab.daemon("--down-minutes", "0.02", "--settle-seconds", "1")
    wait_until(lambda: window_rc(lab) == ["down"], 15, "the window down")
    lab.wait_log("ALERT", 15)                    # the monitor's one alert for the down window

    lab.set_account(2)
    kw.wait_removed(1)
    kw.wait_restored(1)
    append(log, cli_line("[remote-bridge] Created session cse_01FirstAaaaBbbbCcc"),
           cli_line("[bridge:sdk] State change: ready"), cli_line("[bridge:sdk] State change: connected"))

    lab.wait_log("reconnected (account 2", 20)
    time.sleep(1)
    assert kw.removed == 1
    assert len(lab.alerts()) == 1
    assert window_rc(lab) == ["up"]


def test_a_reworded_reattach_decision_line_is_told_once_per_version_not_as_did_not_come_back(lab):
    """The reconnect works, the CLI logs no decision line this agent can read: each
    switch is proven (one flip), and the format change is told once, not as a
    failure at every switch."""
    fake = lab.fake("--channel", "ch1:connected", "--no-decision-line")
    lab.daemon()

    lab.set_account(2)
    lab.wait_log("reconnected (account 2", 30)
    lab.set_account(1)
    lab.wait_log("reconnected (account 1", 30)
    time.sleep(1)

    assert len(lab.alerts()) == 1
    assert "decision" in lab.alerts()[0]
    assert "not come back" not in lab.alerts()[0]
    assert fake.flips().count("removed") == 2
    assert window_rc(lab) == ["up"]


# --- R2f: the switch dated by cswap, not by the agent's poll --------------------------------------------

def test_a_bridge_that_connects_between_the_switch_and_the_agents_poll_is_dated_to_the_new_account(lab):
    """A reload whose new bridge connects on the new account right after cswap's switch
    (before the agent's poll): cswap's own lastUpdated dates the switch, so nothing is
    owed, nothing flipped, nothing alerted, and the window is up."""
    log, cwd = lab.window_log(1), str(lab.root / "project1")
    old = live_process(lab)
    append(log, *launch_lines(lab, "reloadchan", old.pid),
           cli_line("[remote-bridge] Created session cse_01ReloadAaaaBbbbCc"),
           cli_line("[bridge:sdk] State change: ready"), cli_line("[bridge:sdk] State change: connected"))
    old_entry = register(lab, old.pid, cwd)
    before = lab.settings_bytes()
    kw = KeyWatch(lab.settings_path)
    lab.daemon("--settle-seconds", "3", "--down-minutes", "0.02", "--poll", "1")
    wait_until(lambda: window_rc(lab) == ["up"], 15, "the window up")

    lab.set_account(2)
    stop_lines(log, "cse_01ReloadAaaaBbbbCc")
    old_entry.unlink()
    old.kill()
    old.wait(timeout=5)
    new = live_process(lab)
    append(log, *launch_lines(lab, "reloadchan2", new.pid))
    fresh_reconnect_lines(log, "cse_01ReloadDdddEeeeFf")
    register(lab, new.pid, cwd, name="reloaded-session")

    lab.wait_log("nothing-to-do", 25)
    time.sleep(1)
    assert kw.removed == 0
    assert lab.settings_bytes() == before
    assert lab.alerts() == []
    assert window_rc(lab) == ["up"]
    assert [s["pid"] for w in lab.status()["windows"] for s in w["sessions"]] == [new.pid]


def test_a_switch_whose_cswap_stamp_is_older_than_the_switch_still_waits_for_the_stops(lab):
    """A sequence.json whose lastUpdated was not renewed by the switch (30 s old): it
    must never start the settle early - the flip would run before the CLI logged its
    stop, find nothing owed and leave Remote Control down."""
    fake = lab.fake("--channel", "ch1:connected")
    lab.daemon("--settle-seconds", "1")
    seq_path = lab.cswap / "sequence.json"
    stale = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 30))

    cj = lab.home / ".claude.json"
    doc = json.loads(cj.read_text())
    doc["oauthAccount"] = {"accountUuid": "f2222222-aaaa-4aaa-8aaa-222222222222",
                           "organizationUuid": "0a222222-bbbb-4bbb-8bbb-222222222222"}
    cj.write_text(json.dumps(doc))
    seq = json.loads(seq_path.read_text())
    seq["activeAccountNumber"], seq["lastUpdated"] = 2, stale
    seq_path.write_text(json.dumps(seq))

    lab.wait_log("reconnected (account 2", 20)
    assert fake.toggles() == ["ch1 on"]


# --- R2g: the flip drill's verdict when no window the agent re-arms is down ------------------------------

def drill_cmd(lab, *args: str) -> list:
    return [sys.executable, str(RC_DRILL), "--out-dir", str(lab.root / "drill"), "--home", str(lab.home),
            "--vscode-logs", str(lab.logs), "--cswap-bin", str(lab.cswap_stub), "--launchctl", str(lab.launchctl),
            *lab.named(), "--skip-tests", "--poll", "0.2", "--outcome-timeout", "25", "--hold-seconds", "1",
            "--idle-minutes", "0", "--quiet-minutes", "0", "--extension-quiet-seconds", "0", *args]


def test_the_flip_drill_could_not_run_when_its_only_down_window_is_one_the_agent_ignores(lab):
    """Window2 is on a broken /login (ignored by the agent, never re-armed) and does not
    react; the flip reached every CLI and left the up window alone: no channel the flip
    could turn on, so the drill could not run - not a failed flip."""
    up = lab.fake("--channel", "ch1:connected")
    lab.fake("--channel", "w2:error", "--history-failed-login", "--ignore-flip", "--registry-status", "idle",
             "--registry-idle-hours", "1")
    install_agent(lab)
    lab.daemon()
    wait_until(lambda: "ignored" in window_rc(lab), 15, "window2 ignored by the agent")

    out = subprocess.run(drill_cmd(lab, "--mode", "flip"), capture_output=True, text=True, timeout=150,
                         env=lab.env())

    report = json.loads((lab.root / "drill" / "drill_report.json").read_text())
    checks = {c["name"]: c["ok"] for s in report["stages"] for c in s["checks"]}
    assert out.returncode == 2, out.stdout + out.stderr
    assert report["verdict"] == "could-not-run"
    assert "no channel the flip could turn on" in report["reason"]
    assert checks["flip_written"] is True
    assert checks["write1_seen_by_every_cli"] is True
    assert checks["up_windows_untouched"] is True
    assert "down_windows_reacted" not in checks
    assert up.flips() == ["removed", "applied True"]


# --- R2i: a live window log that maps to no registered session ------------------------------------------

def test_a_registry_whose_entrypoint_was_renamed_is_alerted_and_its_window_still_re_armed(lab, hc):
    cwd = str(lab.root / "project1")
    pid = live_process(lab).pid
    log = up_window_log(lab, "regchan01", pid, "cse_01RegAaaaBbbbCccc")
    register(lab, pid, cwd, "renamed-session", entrypoint="claude-vscode-next")
    kw = KeyWatch(lab.settings_path)
    lab.daemon("--healthcheck-url", hc.url, "--down-minutes", "0.01", "--settle-seconds", "1")
    wait_until(lambda: fails_naming(hc, "registry"), 15, "a /fail naming the registry")

    lab.set_account(2)
    stop_lines(log, "cse_01RegAaaaBbbbCccc")
    kw.wait_removed(1)
    kw.wait_restored(1)
    fresh_reconnect_lines(log, "cse_01RegDdddEeeeFfff")

    lab.wait_log("reconnected (account 2", 20)
    assert any("registry" in a for a in lab.alerts())
    assert [w["window"] for w in lab.status()["windows"]] == [WINDOW1]
    assert any("registry" in p for p in lab.status()["problems"])


def test_a_registry_whose_kind_was_renamed_fails_the_check(lab, hc):
    cwd = str(lab.root / "project1")
    pid = live_process(lab).pid
    up_window_log(lab, "regchan02", pid, "cse_01RegDdddEeeeFfff")
    register(lab, pid, cwd, "renamed-kind-session", kind="ide")
    lab.daemon("--healthcheck-url", hc.url, "--down-minutes", "0.01")
    wait_until(lambda: fails_naming(hc, "registry"), 15, "a /fail naming the registry")

    out = check(lab)

    assert out.returncode == 1, out.stdout + out.stderr
    assert "registry" in out.stdout
    assert "check: ok" not in out.stdout


def test_with_no_registry_at_all_a_live_window_whose_bridge_the_switch_stopped_is_re_armed(lab, hc):
    pid = live_process(lab).pid
    log = up_window_log(lab, "regchan03", pid, "cse_01RegGgggHhhhIiii")
    kw = KeyWatch(lab.settings_path)
    lab.daemon("--healthcheck-url", hc.url, "--down-minutes", "0.01", "--settle-seconds", "1")

    lab.set_account(2)
    stop_lines(log, "cse_01RegGgggHhhhIiii")
    kw.wait_removed(1)
    kw.wait_restored(1)
    fresh_reconnect_lines(log, "cse_01RegJjjjKkkkLlll")

    lab.wait_log("reconnected (account 2", 20)
    wait_until(lambda: fails_naming(hc, "registry"), 15, "a /fail naming the registry")
    assert any("registry" in a for a in lab.alerts())


def test_a_window_log_whose_cli_is_gone_is_not_an_orphan(lab, hc):
    """A closed window: its CLI's pid is dead. Nothing to alert."""
    proc = live_process(lab)
    up_window_log(lab, "regchan04", proc.pid, "cse_01RegMmmmNnnnOooo")
    proc.kill()
    proc.wait(timeout=5)
    lab.daemon("--healthcheck-url", hc.url, "--down-minutes", "0.01")

    wait_until(lambda: len(hc.oks()) >= 4, 15, "a few success pings")

    assert hc.fails() == []
    assert lab.alerts() == []
    assert lab.status()["windows"] == []


# --- R2j: a stale registry entry whose pid was reused ---------------------------------------------------

def test_a_stale_registry_entry_whose_pid_was_reused_is_not_a_live_session(lab, hc):
    proc = live_process(lab)
    three_days_ago_ms = int((time.time() - 3 * 86400) * 1000)
    register(lab, proc.pid, str(lab.root / "gone-project"), "ghost-session", started_ms=three_days_ago_ms)
    lab.daemon("--healthcheck-url", hc.url, "--down-minutes", "0.01")

    wait_until(lambda: len(hc.oks()) >= 4, 15, "a few success pings")

    assert lab.status()["unmapped_sessions"] == []
    assert not fails_naming(hc, "ghost-session")
    assert lab.alerts() == []


# --- verify F2 / F3: the installer ---------------------------------------------------------------------

def test_dry_run_is_refused_with_consent_and_records_nothing(lab):
    out = installer(lab, "--consent", "--dry-run")

    assert out.returncode == 2, out.stdout + out.stderr
    assert "--dry-run" in out.stderr
    assert not (lab.guard / "rc_reconnect.consent").exists()


def test_dry_run_is_refused_with_uninstall_and_removes_nothing(lab):
    installed = installer(lab, "--install", "--no-healthcheck")
    assert installed.returncode == 0, installed.stdout + installed.stderr

    out = installer(lab, "--uninstall", "--dry-run")

    assert out.returncode == 2, out.stdout + out.stderr
    assert (lab.root / "LaunchAgents" / "com.claude-usage-guard.rc-reconnect.plist").exists()
    assert list(lab.loaded_agents()) == ["com.claude-usage-guard.rc-reconnect"]


def test_check_fails_when_its_self_test_finds_a_problem(lab):
    """Everything the status says is fine; the self-test finds the key turned off."""
    lab.write_settings(dict(SETTINGS, **{KEY: False}))
    lab.fake("--channel", "ch1:connected")
    install_agent(lab)
    lab.daemon()
    wait_until(lambda: window_rc(lab) == ["up"], 15, "the window up")

    out = check(lab)

    assert out.returncode == 1, out.stdout + out.stderr
    assert "self-test found problems" in out.stdout
    assert "remoteControlAtStartup false" in out.stdout
