"""rc_drill.py, everything but the real switch: run against the scratch world.

cswap is a stub that does what a switch writes (~/.claude.json, then
sequence.json, a "Switched from account" log line) and records how it was
called; launchctl and osascript are recording stubs; the VS Code window is
the fake extension host; rc_reconnect.py runs for real. The terminal stage
runs a fake Claude session in a private tmux server. The tests read the
drill's machine-readable report (drill_report.json) and what the stubs saw.
"""
from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
import time
import uuid
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from rc_lab import INSTALLER, RC_DRILL, ROOT, RcLab, wait_until  # noqa: E402

FAKE_CLAUDE = Path(__file__).resolve().parent / "rc_fake_claude.py"


@pytest.fixture
def lab(tmp_path):
    lab = RcLab(tmp_path)
    yield lab
    lab.close()


@pytest.fixture
def tmux_socket():
    name = f"rcd-{uuid.uuid4().hex[:10]}"
    yield name
    subprocess.run(["tmux", "-L", name, "kill-server"], capture_output=True, timeout=10)


def drill_cmd(lab, *args: str) -> list:
    return [sys.executable, str(RC_DRILL), "--out-dir", str(lab.root / "drill"), "--home", str(lab.home),
            "--vscode-logs", str(lab.logs), "--cswap-bin", str(lab.cswap_stub), "--launchctl", str(lab.launchctl),
            *lab.named(), "--skip-tests", "--poll", "0.2", "--outcome-timeout", "25", "--hold-seconds", "1",
            "--idle-minutes", "0", "--quiet-minutes", "0", "--extension-quiet-seconds", "0", *args]


def drill(lab, *args: str, timeout: float = 150, **env) -> subprocess.CompletedProcess:
    return subprocess.run(drill_cmd(lab, *args), capture_output=True, text=True, timeout=timeout,
                          env=lab.env(**env))


def report(lab) -> dict:
    return json.loads((lab.root / "drill" / "drill_report.json").read_text())


def checks(lab) -> dict:
    return {c["name"]: c["ok"] for s in report(lab)["stages"] for c in s["checks"]}


def install_agent(lab) -> None:
    out = subprocess.run([sys.executable, str(INSTALLER), "--install", "--no-healthcheck", "--allow-settings-edit",
                          "--plist-dir", str(lab.root / "LaunchAgents"), "--launchctl", str(lab.launchctl),
                          "--guard-dir", str(lab.guard), "--cswap-dir", str(lab.cswap)],
                         capture_output=True, text=True, timeout=60, env=lab.env())
    assert out.returncode == 0, out.stdout + out.stderr


def ready_world(lab, *fake_args: str):
    """Both accounts far from their limits, cswap auto quiet for an hour, the owner
    away, the reconnect agent installed (stub launchctl) and running."""
    lab.set_usage(20, 30)
    lab.set_last_auto_switch(3600)
    fake = lab.fake("--channel", "ch1:connected", "--registry-status", "idle", "--registry-idle-hours", "1",
                    *fake_args)
    install_agent(lab)
    lab.daemon()
    return fake


def switch_calls(lab) -> list:
    return [c for c in lab.stub_calls() if c.startswith("switch")]


# --- preflight ---------------------------------------------------------------------

def test_preflight_names_what_is_missing_and_does_not_switch(lab):
    lab.fake("--channel", "ch1:connected")

    out = drill(lab, "--live")

    assert out.returncode == 2, out.stdout + out.stderr
    assert report(lab)["verdict"] == "could-not-run"
    assert checks(lab)["daemon_loaded"] is False
    assert switch_calls(lab) == []


# --- the live drill: one switch and back -------------------------------------------------

@pytest.mark.parametrize("signals", [(), ("--quiet-bridge",)], ids=["log lines", "session files (2.1.347)"])
def test_the_live_drill_switches_once_each_way_and_passes(lab, signals):
    ready_world(lab, *signals)

    out = drill(lab, "--live")

    text = (lab.root / "drill" / "drill_report.json").read_text()
    assert out.returncode == 0, out.stdout + out.stderr
    assert report(lab)["verdict"] == "pass"
    assert switch_calls(lab) == ["switch 2 --json", "switch 1 --json"]
    assert json.loads((lab.cswap / "sequence.json").read_text())["activeAccountNumber"] == 1
    assert checks(lab)["windows_up"] is True
    assert checks(lab)["two_switch_lines"] is True
    assert "example.com" not in text
    assert len(lab.stub_calls("osascript.log")) == 2
    assert (lab.root / "drill" / "drill.md").exists()


def test_a_window_with_a_second_tab_on_a_broken_login_still_passes(lab):
    """The flip also turns on the other tab, which fails again on /login; the tab the
    switch stopped is back, and that is what the drill checks."""
    ready_world(lab, "--channel", "ch2:error", "--fail-channel", "ch2=/login", "--registry-extra", "1")

    out = drill(lab, "--live")

    assert out.returncode == 0, out.stdout + out.stderr
    assert checks(lab)["windows_up"] is True
    assert checks(lab)["episode"] is True


def test_allow_switch_is_the_same_opt_in_as_live(lab):
    ready_world(lab)

    out = drill(lab, "--allow-switch")

    assert out.returncode == 0, out.stdout + out.stderr
    assert switch_calls(lab) == ["switch 2 --json", "switch 1 --json"]


def test_a_failing_reconnect_fails_the_drill_and_it_still_switches_back(lab):
    ready_world(lab, "--ignore-flip")

    out = drill(lab, "--live")

    assert out.returncode == 1, out.stdout + out.stderr
    assert report(lab)["verdict"] == "fail"
    assert checks(lab)["windows_up"] is False
    assert switch_calls(lab) == ["switch 2 --json", "switch 1 --json"]
    assert json.loads((lab.cswap / "sequence.json").read_text())["activeAccountNumber"] == 1


def test_a_failed_switch_back_is_reported_loudly(lab):
    ready_world(lab)

    out = drill(lab, "--live", RC_STUB_FAIL_ON="2")

    assert out.returncode == 1, out.stdout + out.stderr
    assert checks(lab)["switched_back"] is False
    assert "still on account 2" in " ".join(lab.stub_calls("osascript.log"))


def test_the_drill_waits_while_an_account_is_near_its_limit(lab):
    ready_world(lab)
    lab.set_usage(85, 30)

    out = drill(lab, "--live", "--wait-hours", "0.0008")

    assert out.returncode == 2, out.stdout + out.stderr
    assert "usage" in report(lab)["reason"]
    assert switch_calls(lab) == []


def test_the_drill_waits_out_cswap_autos_cooldown(lab):
    ready_world(lab)
    lab.set_last_auto_switch(20)

    out = drill(lab, "--live", "--wait-hours", "0.0008")

    assert out.returncode == 2, out.stdout + out.stderr
    assert "cooldown" in report(lab)["reason"]
    assert switch_calls(lab) == []


def test_the_live_drill_waits_while_no_window_has_remote_control_up(lab):
    """A switch proves something only when some window's Remote Control is up before it."""
    lab.set_usage(20, 30)
    lab.set_last_auto_switch(3600)
    lab.fake("--channel", "ch1:error", "--history-failed-login", "--registry-status", "idle",
             "--registry-idle-hours", "1")
    install_agent(lab)
    lab.daemon()

    out = drill(lab, "--live", "--wait-hours", "0.0008")

    assert out.returncode == 2, out.stdout + out.stderr
    assert "rc_up" in report(lab)["reason"]
    assert switch_calls(lab) == []


def test_the_drill_waits_while_the_owner_is_at_the_keyboard(lab):
    lab.set_usage(20, 30)
    lab.set_last_auto_switch(3600)
    lab.fake("--channel", "ch1:connected", "--registry-status", "busy")
    install_agent(lab)
    lab.daemon()

    out = drill(lab, "--live", "--wait-hours", "0.0008", "--idle-minutes", "10")

    assert out.returncode == 2, out.stdout + out.stderr
    assert "idle" in report(lab)["reason"]
    assert switch_calls(lab) == []


# --- passive: the next natural switch ----------------------------------------------------------

def test_the_passive_drill_checks_the_next_natural_switch_and_never_switches(lab):
    ready_world(lab)
    proc = subprocess.Popen(drill_cmd(lab, "--wait-hours", "0.02"), stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True, env=lab.env())
    lab.procs.append(proc)
    time.sleep(2)

    lab.set_account(2)                       # cswap auto switches on its own

    out, err = proc.communicate(timeout=120)
    assert proc.returncode == 0, out + err
    assert report(lab)["mode"] == "passive"
    assert checks(lab)["windows_up"] is True
    assert switch_calls(lab) == []


def test_a_passive_drill_finds_a_window_whose_launch_lines_rotated_out(lab):
    """The drill reads the logs afresh. On 2.1.292+ a busy window's session is named only
    by its CLI's temp-file names once the launch and spawn lines have rotated out."""
    ready_world(lab, "--no-launch-lines", "--webview-session-state")
    proc = subprocess.Popen(drill_cmd(lab, "--wait-hours", "0.02"), stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True, env=lab.env())
    lab.procs.append(proc)
    time.sleep(2)

    lab.set_account(2)

    out, err = proc.communicate(timeout=120)
    assert proc.returncode == 0, out + err
    assert checks(lab)["windows_up"] is True


def test_a_passive_drill_with_no_window_up_at_the_switch_could_not_run(lab):
    lab.fake("--channel", "ch1:error", "--history-failed-login")
    install_agent(lab)
    lab.daemon()
    proc = subprocess.Popen(drill_cmd(lab, "--wait-hours", "0.02"), stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True, env=lab.env())
    lab.procs.append(proc)
    time.sleep(2)

    lab.set_account(2)

    out, err = proc.communicate(timeout=120)
    assert proc.returncode == 2, out + err
    assert "nothing to prove" in report(lab)["reason"]
    assert switch_calls(lab) == []


def test_a_passive_drill_that_sees_no_switch_could_not_run(lab):
    ready_world(lab)

    out = drill(lab, "--wait-hours", "0.0008")

    assert out.returncode == 2, out.stdout + out.stderr
    assert report(lab)["verdict"] == "could-not-run"
    assert switch_calls(lab) == []


# --- the flip alone, no switch -------------------------------------------------------------------

@pytest.mark.parametrize("signals, timed", [((), ["window1", "window2"]), (("--quiet-bridge",), [])],
                         ids=["log lines", "session files (2.1.347)"])
def test_the_flip_drill_proves_the_flip_reaches_the_extension_without_a_switch(lab, signals, timed):
    lab.fake("--channel", "ch1:connected", *signals)
    off = lab.fake("--channel", "ch2:disconnected", *signals)
    install_agent(lab)
    lab.daemon()
    before = lab.settings_bytes()

    out = drill(lab, "--mode", "flip")

    assert out.returncode == 0, out.stdout + out.stderr
    assert checks(lab)["down_windows_reacted"] is True
    assert checks(lab)["up_windows_untouched"] is True
    assert off.toggles() == ["ch2 on"]
    assert lab.settings_bytes() == before
    assert switch_calls(lab) == []
    assert sorted(report(lab)["timings"]) == [f"write1_seen_by_cli_s_20261011T090000/{w}" for w in timed]


def test_the_flip_drill_fails_when_the_extension_no_longer_reacts_to_the_flip(lab):
    lab.fake("--channel", "ch1:connected")
    lab.fake("--channel", "ch2:disconnected", "--ignore-flip")
    install_agent(lab)
    lab.daemon()

    out = drill(lab, "--mode", "flip")

    assert out.returncode == 1, out.stdout + out.stderr
    assert report(lab)["verdict"] == "fail"
    assert checks(lab)["down_windows_reacted"] is False


def test_a_transport_refresh_in_an_up_window_during_the_flip_drill_is_not_the_flips_doing(lab):
    """A connected bridge refreshes its transport every few hours (a bare 'connected',
    no reattach decision); one landing in the flip drill's window is not a reconnect
    the flip caused."""
    lab.fake("--channel", "ch1:connected", "--refresh-after-flip", "0.2")
    off = lab.fake("--channel", "ch2:disconnected")
    install_agent(lab)
    lab.daemon()

    out = drill(lab, "--mode", "flip")

    assert out.returncode == 0, out.stdout + out.stderr
    assert checks(lab)["up_windows_untouched"] is True
    assert off.toggles() == ["ch2 on"]


# --- the throwaway terminal session ----------------------------------------------------------------

def fake_claude_bin(lab, launcher: Path, state: Path) -> Path:
    """Stands in for `claude`: ignores Claude Code's flags and runs the fake session
    (rc_fake_claude.py) through the launcher, so tmux shows a version number."""
    state.mkdir(parents=True, exist_ok=True)
    script = lab.stubs / "claude"
    inner = [str(launcher), sys.executable, str(FAKE_CLAUDE), "--state-dir", str(state), "--rc", "active",
             "--account-file", str(lab.cswap / "sequence.json"), "--max-seconds", "120"]
    script.write_text("#!/bin/sh\nexec " + shlex.join(inner) + "\n")
    script.chmod(0o755)
    return script


def test_the_terminal_stage_replaces_a_leftover_throwaway_session(lab, tmux_socket, claude_launcher):
    lab.fake("--channel", "ch1:connected")
    lab.fake("--channel", "ch2:disconnected")         # the flip stage needs a window to show it reaches
    install_agent(lab)
    lab.daemon()
    claude = fake_claude_bin(lab, claude_launcher, lab.root / "fake-claude")
    subprocess.run(["tmux", "-L", tmux_socket, "-f", "/dev/null", "new-session", "-d", "-s", "rc-drill",
                    "sleep 300"], check=True, timeout=10)

    out = drill(lab, "--mode", "flip", "--terminal", "--tmux-socket", tmux_socket, "--claude-bin", str(claude),
                "--terminal-cwd", str(lab.root))

    sessions = subprocess.run(["tmux", "-L", tmux_socket, "list-sessions", "-F", "#{session_name}"],
                              capture_output=True, text=True, timeout=10)
    assert out.returncode == 0, out.stdout + out.stderr
    assert checks(lab)["leftover_killed"] is True
    assert checks(lab)["terminal_connected"] is True
    assert "rc-drill" not in sessions.stdout


def test_the_live_drill_sees_the_terminal_watcher_reconnect_the_throwaway_session(lab, tmux_socket,
                                                                                  claude_launcher):
    ready_world(lab)
    state = lab.root / "fake-claude"
    claude = fake_claude_bin(lab, claude_launcher, state)

    out = drill(lab, "--live", "--terminal", "--tmux-socket", tmux_socket, "--claude-bin", str(claude),
                "--terminal-cwd", str(lab.root), "--watcher-poll", "0.3")

    assert out.returncode == 0, out.stdout + out.stderr
    assert checks(lab)["terminal_reconnected"] is True
    assert (state / "submitted.log").read_text().splitlines()[:2] == ["/remote-control", "/remote-control"]
