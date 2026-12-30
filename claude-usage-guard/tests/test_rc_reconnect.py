"""rc_reconnect.py against a fake VS Code extension host, as real processes.

The fake (rc_fake_vscode.py) watches the scratch settings.json and .claude.json
the way the extension does and writes the window log in the real formats.
A cswap switch is what cswap writes: ~/.claude.json's oauthAccount, then
sequence.json. The tests read only what the owner's machine would show:
settings.json's bytes, the fake's record of what the extension saw and did
(flips.log, toggles.log), rc_reconnect.log and rc_status.json, and the pings
a healthchecks.io check received.
"""
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from rc_lab import (ACCOUNTS, KEY, SETTINGS, Healthcheck, RcLab, canonical, wait_until,  # noqa: E402
                    write_json_atomic)

SID = "0000000a-1111-4222-8333-444444444441"
BIN = "/Users/someone/.vscode/extensions/anthropic.claude-code-2.1.300-darwin-arm64/resources/native-binary/claude"
ACCOUNT_CHANGED = ("signed-in claude.ai account or organization changed on this machine — run /remote-control to "
                   "start a session for the current account, or /login to switch back, then /remote-control")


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


def without_key(doc: dict) -> dict:
    return {k: v for k, v in doc.items() if k != KEY}


def scan_guard_dir(lab) -> str:
    return "\n".join(p.read_text(errors="replace") for p in sorted(lab.guard.rglob("*")) if p.is_file())


# A window log written line by line by the test (a CLI the fake does not model), in
# the real formats: the extension's local-time prefix, the CLI's UTC stamp.
def ext_line(msg: str) -> str:
    return f"{datetime.now().strftime('%Y-%m-%d %H:%M:%S.%f')[:-3]} [info] {msg}"


def cli_line(msg: str) -> str:
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
    return f"{datetime.now().strftime('%Y-%m-%d %H:%M:%S.%f')[:-3]} [info] From claude: {stamp} [DEBUG] {msg}"


def append(path: Path, *lines: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:
        f.write("".join(line + "\n" for line in lines))


def launched_window(lab, *cli_lines: str) -> Path:
    """Window 1 launched a Claude tab for a live, registered session (resumed: its
    spawn line names the session), then its CLI logged `cli_lines`."""
    log, cwd = lab.window_log(1), str(lab.root / "project1")
    append(log, ext_line("Launching Claude on channel: handchan01"),
           ext_line(f"Spawning Claude with SDK query function - cwd: {cwd}, permission mode: default, "
                    f"version: 2.1.300, {BIN}, resume: {SID}"),
           *[cli_line(m) for m in cli_lines])
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(300)"])
    lab.procs.append(proc)
    now_ms = int(time.time() * 1000)
    (lab.home / ".claude" / "sessions" / f"{proc.pid}.json").write_text(json.dumps({
        "pid": proc.pid, "sessionId": SID, "cwd": cwd, "kind": "interactive", "entrypoint": "claude-vscode",
        "version": "2.1.300", "name": "hand-session", "status": "busy", "startedAt": now_ms, "updatedAt": now_ms,
        "statusUpdatedAt": now_ms}))
    return log


def fails_naming(hc, text: str) -> bool:
    return any(text in body for _, _, body in hc.fails())


def remove_the_key_and_wait_until_it_is_back(lab) -> None:
    write_json_atomic(lab.settings_path, without_key(SETTINGS))
    wait_until(lambda: KEY in lab.settings_doc(), 10, "the key to be put back")


# --- the switch, the flip, the proof ---------------------------------------------

def test_a_switch_brings_remote_control_back_by_a_settings_flip(lab):
    before = lab.settings_bytes()
    fake = lab.fake("--channel", "ch1:connected")
    lab.daemon()

    lab.set_account(2)

    lab.wait_log("reconnected (account 2", 20)
    assert fake.flips() == ["removed", "applied True"]
    assert fake.toggles() == ["ch1 on"]
    assert lab.settings_bytes() == before
    assert "proven (vetoed, by the flip)" in lab.log()
    assert lab.status()["last_episode"]["outcome"] == "reconnected"
    assert [w["rc"] for w in lab.status()["windows"]] == ["up"]
    assert lab.alerts() == []


def test_the_status_names_the_episode_as_soon_as_its_outcome_line_is_logged(lab):
    """Whoever reads rc_status.json on seeing the outcome line (the drill, --flip-once)
    finds that episode there: the status is written before the line."""
    lab.fake("--channel", "ch1:connected")
    lab.daemon()

    lab.set_account(2)

    status = wait_until(lambda: "reconnected (account 2" in lab.log() and lab.status(), 20, "the outcome line",
                        step=0.0005)
    assert status["last_episode"] is not None
    assert (status["last_episode"]["account"], status["last_episode"]["outcome"]) == ("2", "reconnected")


def test_the_clis_own_sight_of_the_flip_is_logged_as_delivery_evidence(lab):
    lab.fake("--channel", "ch1:connected")
    lab.daemon()

    lab.set_account(2)

    lab.wait_log("reconnected (account 2", 20)
    assert "saw settings.json change" in lab.log()
    assert list(lab.status()["last_episode"]["settings_seen_s"]) == ["20261011T090000/window1"]


def test_the_default_flip_gap_outlasts_an_extension_that_reads_the_file_late(lab):
    """The removal must still be in the file when the extension reads it (its watcher
    delivered ~0.8 s after a write on 10-10); here it reads 2 s late, as on a loaded Mac."""
    fake = lab.fake("--channel", "ch1:connected", "--debounce", "2")
    lab.daemon("--confirm-seconds", "4", drop=("--flip-gap",))

    lab.set_account(2)

    lab.wait_log("reconnected (account 2", 30)
    assert fake.toggles() == ["ch1 on"]
    assert "attempt 2" not in lab.log()


def test_a_window_whose_launch_lines_rotated_out_is_found_by_its_clis_pid(lab):
    """2.1.292+ name no session in the webview's session state, and a busy window's
    launch and spawn lines rotate out within a day: an agent that starts fresh still
    finds the session through the CLI's temp-file names, watches it and re-arms it."""
    fake = lab.fake("--channel", "ch1:connected", "--no-launch-lines", "--webview-session-state", resume=False)
    lab.daemon()
    wait_until(lab.status, 15, "the first status")
    found = lab.status()

    lab.set_account(2)

    lab.wait_log("reconnected (account 2", 20)
    assert found["unmapped_sessions"] == []
    assert [(w["window"], w["rc"]) for w in found["windows"]] == [("20261011T090000/window1", "up")]
    assert fake.toggles() == ["ch1 on"]


def test_a_live_vscode_session_whose_window_log_cannot_be_found_fails_the_healthcheck(lab, hc):
    """Its Remote Control cannot be watched or proven: the outside check names it. A
    switch still flips for it (the flip reaches every window; only the proof is missing)."""
    fake = lab.fake("--channel", "ch1:connected", "--no-launch-lines", "--no-tmp-lines",
                    "--registry-cwd", str(lab.root / "elsewhere"), resume=False)
    lab.daemon("--healthcheck-url", hc.url, "--down-minutes", "0.01")

    lab.set_account(2)

    lab.wait_log("cannot be proven", 20)
    wait_until(lambda: fails_naming(hc, "fake-session"), 15, "a /fail naming the session")
    assert fake.toggles() == ["ch1 on"]
    assert [s["name"] for s in lab.status()["unmapped_sessions"]] == ["fake-session"]


def test_a_switch_whose_stop_lines_the_agent_cannot_read_is_alerted_and_still_re_armed(lab):
    """A CLI update rewords the lines that say the switch stopped Remote Control. The
    window was up before the switch and logged no stop the agent can read: one alert
    (the log lines may have changed), and the window is re-armed anyway."""
    fake = lab.fake("--channel", "ch1:connected", "--new-stop-wording")
    lab.daemon()

    lab.set_account(2)

    lab.wait_log("reconnected (account 2", 20)
    assert fake.toggles() == ["ch1 on"]
    assert len(lab.alerts()) == 1
    assert "may have changed" in lab.alerts()[0]
    assert [w["rc"] for w in lab.status()["windows"]] == ["up"]


def test_a_window_that_logs_nothing_readable_after_a_switch_fails_the_healthcheck(lab, hc):
    """Up before the switch; after it, only lines in a wording the agent does not know,
    and no reconnect it can read: never reported up on its old line, and the outside
    check names the window."""
    log = launched_window(lab, "[remote-bridge] Created session cse_01HandAaaaBbbbCccc",
                          "[bridge:sdk] State change: ready", "[bridge:sdk] State change: connected")
    lab.daemon("--healthcheck-url", hc.url, "--down-minutes", "0.01")
    wait_until(lambda: [w.get("rc") for w in lab.status().get("windows", [])] == ["up"], 15, "the window up")

    lab.set_account(2)
    append(log, ext_line("The signed-in account changed outside this window (another account signed in); "
                         "refreshing every webview"),
           cli_line("[remote-bridge] Account changed under cse_01HandAaaaBbbbCccc; stopping the bridge"),
           cli_line(f"[bridge:sdk] Bridge state -> failed: {ACCOUNT_CHANGED}"))

    wait_until(lambda: fails_naming(hc, "window1"), 30, "a /fail naming the window")
    assert [w["rc"] for w in lab.status()["windows"]] == ["unknown"]
    assert "may have changed" in lab.alerts()[0]


def test_a_window_whose_cli_logs_no_line_the_agent_can_read_fails_the_healthcheck(lab, hc):
    """With remoteControlAtStartup on, a launched tab always logs how Remote Control
    started; none of it readable means the CLI's wording changed."""
    launched_window(lab, "[bridge:sdk] Bridge state -> connected")
    lab.daemon("--healthcheck-url", hc.url, "--down-minutes", "0.01")

    wait_until(lambda: fails_naming(hc, "window1"), 15, "a /fail naming the window")

    assert [w["rc"] for w in lab.status()["windows"]] == ["unknown"]
    assert len(lab.alerts()) == 1


def test_a_bridge_that_failed_on_its_own_before_the_switch_is_re_armed_by_the_switch(lab):
    """The network dropped the bridge before the switch, so the switch stops nothing; the
    flip at the switch still turns that channel on (one alert, from the monitor)."""
    fake = lab.fake("--channel", "ch1:connected")
    lab.daemon("--down-minutes", "0.01")
    fake.control("drop-ch1", "connection to claude.ai lost")
    lab.wait_log("ALERT", 15)

    lab.set_account(2)

    lab.wait_log("reconnected (account 2", 20)
    assert fake.toggles() == ["ch1 on"]
    assert len(lab.alerts()) == 1
    assert "Remote Control back in" in lab.log()
    assert [w["rc"] for w in lab.status()["windows"]] == ["up"]


def test_back_on_the_owning_account_the_same_session_is_reattached(lab):
    fake = lab.fake("--channel", f"ch1:connected:{ACCOUNTS[2]['uuid']}")
    lab.daemon()

    lab.set_account(2)

    lab.wait_log("reconnected (account 2", 20)
    assert "proven (restored, by the flip)" in lab.log()
    assert fake.toggles() == ["ch1 on"]


def test_a_bridge_stopped_again_after_the_first_flip_gets_a_second_flip(lab):
    """A bridge built on the old login is stopped once the CLI notices the new one."""
    fake = lab.fake("--channel", "ch1:connected", "--rebind-old")
    lab.daemon()

    lab.set_account(2)

    lab.wait_log("reconnected (account 2", 25)
    assert fake.flips().count("removed") == 2
    assert "attempt 2" in lab.log()
    assert lab.alerts() == []


def test_the_extensions_error_is_alerted_with_its_text_after_two_flips(lab):
    fake = lab.fake("--channel", "ch1:connected", "--fail-with", "boom-from-the-cli")
    lab.daemon()

    lab.set_account(2)

    lab.wait_log("ALERT", 25)
    time.sleep(1.5)
    assert fake.flips().count("removed") == 2
    assert len(lab.alerts()) == 1
    assert "boom-from-the-cli" in lab.alerts()[0]
    assert lab.status()["last_episode"]["outcome"] == "not-reconnected"


def test_an_extension_that_ignores_the_flip_is_alerted_and_never_flipped_a_third_time(lab):
    fake = lab.fake("--channel", "ch1:connected", "--ignore-flip")
    lab.daemon()

    lab.set_account(2)

    lab.wait_log("ALERT", 25)
    time.sleep(2.5)
    assert fake.flips().count("removed") == 2
    assert len(lab.alerts()) == 1
    assert "account 2" in lab.alerts()[0]


def test_connected_without_a_reattach_decision_line_is_alerted_as_a_log_format_change(lab):
    lab.fake("--channel", "ch1:connected", "--no-decision-line")
    lab.daemon()

    lab.set_account(2)

    lab.wait_log("ALERT", 25)
    assert "decision" in lab.alerts()[0]


def test_the_flip_waits_for_the_failed_line_before_writing(lab):
    """The extension marks a channel disconnected only on the bridge's failed event;
    a flip before it would skip the channel."""
    fake = lab.fake("--channel", "ch1:connected", "--failed-delay", "1.2")
    lab.daemon("--settle-seconds", "0.2", "--failed-wait", "3")

    lab.set_account(2)

    lab.wait_log("reconnected (account 2", 20)
    assert fake.flips().count("removed") == 1
    assert fake.toggles() == ["ch1 on"]


def test_two_switches_within_the_settle_time_flip_once_for_the_newest_account(lab):
    fake = lab.fake("--channel", "ch1:connected")
    lab.daemon("--settle-seconds", "2")

    lab.set_account(2)
    time.sleep(0.5)
    lab.set_account(1)

    lab.wait_log("reconnected (account 1", 20)
    assert fake.flips().count("removed") == 1
    assert "reconnected (account 2" not in lab.log()
    assert "proven (restored, by the flip)" in lab.log()


def test_a_switch_during_the_proof_starts_over_for_the_newer_account(lab):
    fake = lab.fake("--channel", "ch1:connected")
    lab.daemon("--confirm-seconds", "4")

    lab.set_account(2)
    wait_until(lambda: "applied True" in fake.flips(), 15, "the first flip to reach the extension")
    lab.set_account(1)

    lab.wait_log("reconnected (account 1", 25)
    assert fake.flips().count("removed") == 2
    assert "replaced by a newer switch" in lab.log()
    assert lab.status()["last_episode"]["account"] == "1"


def test_another_tabs_failure_in_the_same_window_does_not_fail_the_proof(lab):
    """A window with two Claude tabs: the one whose Remote Control the switch stopped
    comes back; the other (a broken login) fails again when the flip turns it on.
    The log does not say which tab a line is from, so in a window with several live
    sessions only the account change stopping a bridge again counts against it."""
    fake = lab.fake("--channel", "ch1:connected", "--channel", "ch2:error", "--fail-channel", "ch2=/login",
                    "--registry-extra", "1")
    lab.daemon()

    lab.set_account(2)

    lab.wait_log("reconnected (account 2", 20)
    assert fake.flips().count("removed") == 1
    assert fake.toggles() == ["ch1 on", "ch2 on"]
    assert lab.alerts() == []


def test_in_a_window_with_several_tabs_the_monitor_follows_the_tab_the_switch_stopped(lab):
    """After the reconnect the other tab fails again for its own reason; the window is
    up (the tab the switch stopped is back), so there is nothing to alert on."""
    lab.fake("--channel", "ch1:connected", "--channel", "ch2:error",
             "--fail-channel", "ch2=Remote Control is not enabled for this organization", "--registry-extra", "1")
    lab.daemon("--down-minutes", "0.01")

    lab.set_account(2)

    lab.wait_log("reconnected (account 2", 20)
    time.sleep(1.5)
    assert [w["rc"] for w in lab.status()["windows"]] == ["up"]
    assert lab.alerts() == []


def test_a_window_idle_for_over_a_day_is_re_armed_but_never_alerted(lab):
    """Nobody used the window for a day: it still gets both flips (the owner may come
    back to it from the phone), but a failure there is logged, never alerted."""
    fake = lab.fake("--channel", "ch1:connected", "--ignore-flip", "--registry-status", "idle",
                    "--registry-idle-hours", "30")
    lab.daemon("--down-minutes", "0.01")

    lab.set_account(2)

    lab.wait_log("idle window", 25)
    time.sleep(1)
    assert fake.flips().count("removed") == 2
    assert lab.alerts() == []
    assert [w["rc"] for w in lab.status()["windows"]] == ["ignored"]


def test_a_lone_tab_that_fails_right_after_reconnecting_gets_a_second_flip(lab):
    """With one session in the window every failure line is that session's own."""
    fake = lab.fake("--channel", "ch1:connected", "--drop-after-connect", "connection to claude.ai lost")
    lab.daemon()

    lab.set_account(2)

    lab.wait_log("reconnected (account 2", 25)
    assert fake.flips().count("removed") == 2
    assert fake.toggles() == ["ch1 on", "ch1 on"]
    assert lab.alerts() == []


def test_a_second_sign_of_the_same_switch_does_not_start_a_second_episode(lab):
    """The window's own owner_changed / failed lines arrive after the cswap edge;
    for the account the running episode already serves they change nothing.
    (Two Claude tabs are two CLI processes, each in the session registry.)"""
    fake = lab.fake("--channel", "ch1:connected", "--channel", "ch2:connected", "--failed-delay", "0.6",
                    "--registry-extra", "1")
    lab.daemon("--settle-seconds", "1")

    lab.set_account(2)

    lab.wait_log("reconnected (account 2, channels 2/2", 20)
    assert fake.flips().count("removed") == 1
    assert lab.log().count(": account 2 (trigger") == 1


def test_a_tab_the_owner_turned_back_on_by_hand_does_not_hide_another_tab_still_down(lab):
    """Two Claude tabs in one window, both stopped by the switch; the owner clicks one
    back on before the agent acts. The other is still down, so the agent still flips,
    and the proof counts both."""
    fake = lab.fake("--channel", "ch1:connected", "--channel", "ch2:connected", "--registry-extra", "1")
    lab.daemon("--settle-seconds", "3")

    lab.set_account(2)
    wait_until(lambda: fake.text().count("State change: failed") == 2, 10, "both bridges stopped")
    fake.control("click-on-ch1")

    lab.wait_log("reconnected (account 2, channels 2/2", 25)
    assert fake.toggles() == ["ch2 on"]
    assert fake.flips().count("removed") == 1
    assert lab.alerts() == []


def test_a_window_closed_while_its_reconnect_was_awaited_is_not_alerted(lab):
    """Two windows stopped by the switch; one is closed right after the flip, before its
    tab reconnects: only the open one can come back, and nothing is alerted."""
    lab.fake("--channel", "ch1:connected")
    closing = lab.fake("--channel", "ch2:connected", "--connect-delay", "5")
    lab.daemon()

    lab.set_account(2)
    wait_until(lambda: "applied True" in closing.flips(), 20, "the flip to reach the second window")
    closing.proc.terminate()
    closing.proc.wait(timeout=10)

    lab.wait_log("reconnected (account 2, channels 1/1", 25)
    assert closing.flips().count("removed") == 1
    assert lab.alerts() == []


def test_a_window_the_switch_stopped_that_now_needs_login_stays_a_problem_until_fixed(lab, hc):
    """Up before the switch, then the flip fails on /login. Unlike a window that has
    sat on /login for days, this is the switch's doing: one alert, and the outside
    check fails until the owner runs /login there."""
    lab.fake("--channel", "ch1:connected", "--fail-with", "/login")
    lab.daemon("--healthcheck-url", hc.url, "--down-minutes", "0.01")

    lab.set_account(2)

    lab.wait_log("ALERT", 25)
    wait_until(lambda: any("window1" in body for _, _, body in hc.fails()), 15, "a /fail ping naming the window")
    time.sleep(1)
    assert len(lab.alerts()) == 1
    assert "/login" in lab.alerts()[0]
    assert [w["rc"] for w in lab.status()["windows"]] == ["down"]


def test_a_tab_closed_after_the_switch_is_not_waited_for(lab):
    """Two tabs stopped by the switch, one closed since: only the live one can come back."""
    fake = lab.fake("--channel", "ch1:connected", "--channel", "ch2:connected", "--registry-extra", "1")
    lab.daemon("--settle-seconds", "3")

    lab.set_account(2)
    wait_until(lambda: fake.text().count("State change: failed") == 2, 10, "both bridges stopped")
    fake.control("close-tab-ch2")

    lab.wait_log("reconnected (account 2, channels 1/1", 25)
    assert fake.toggles() == ["ch1 on"]
    assert lab.alerts() == []


# --- when the daemon must not write --------------------------------------------------

def test_no_write_when_the_owner_turned_the_setting_off(lab):
    lab.write_settings(dict(SETTINGS, **{KEY: False}))
    before = lab.settings_bytes()
    fake = lab.fake("--channel", "ch1:connected")
    lab.daemon()

    lab.set_account(2)

    lab.wait_log("ALERT", 15)
    assert lab.settings_bytes() == before
    assert fake.flips() == []
    assert "turned off" in lab.alerts()[0]


def test_no_write_without_the_owners_consent(lab):
    before = lab.settings_bytes()
    fake = lab.fake("--channel", "ch1:connected")
    lab.daemon(consent=False)

    lab.set_account(2)

    lab.wait_log("no consent", 15)
    assert lab.settings_bytes() == before
    assert fake.flips() == []


def test_no_write_when_settings_json_is_not_valid_json(lab):
    lab.settings_path.write_text('{"model": "opus",')
    before = lab.settings_bytes()
    lab.fake("--channel", "ch1:connected")
    lab.daemon()

    lab.set_account(2)

    lab.wait_log("ALERT", 15)
    assert lab.settings_bytes() == before
    assert "not valid JSON" in lab.alerts()[0]


def test_no_write_when_settings_json_is_not_in_claude_codes_own_format(lab):
    lab.settings_path.write_text(json.dumps(SETTINGS, indent=4) + "\n")
    before = lab.settings_bytes()
    fake = lab.fake("--channel", "ch1:connected")
    lab.daemon()

    lab.set_account(2)

    lab.wait_log("ALERT", 15)
    assert lab.settings_bytes() == before
    assert fake.flips() == []
    assert "format" in lab.alerts()[0]


def test_a_missing_key_in_a_file_not_in_claude_codes_format_is_alerted_and_not_rewritten(lab):
    """Putting the key back must not reformat a file someone wrote by hand."""
    lab.settings_path.write_text(json.dumps(without_key(SETTINGS), indent=4) + "\n")
    before = lab.settings_bytes()
    lab.daemon()

    lab.wait_log("ALERT", 15)

    assert lab.settings_bytes() == before
    assert "format" in lab.alerts()[0]


def test_no_write_when_a_project_turns_remote_control_off(lab):
    project = lab.root / "optout-project"
    (project / ".claude").mkdir(parents=True)
    (project / ".claude" / "settings.local.json").write_text(json.dumps({KEY: False}))
    before = lab.settings_bytes()
    fake = lab.fake("--channel", "ch1:connected", cwd=str(project))
    lab.daemon()

    lab.set_account(2)

    lab.wait_log("ALERT", 15)
    assert lab.settings_bytes() == before
    assert fake.flips() == []
    assert str(project) in lab.alerts()[0]


def test_dry_run_reports_the_flip_and_never_writes(lab):
    before = lab.settings_bytes()
    fake = lab.fake("--channel", "ch1:connected")
    lab.daemon("--dry-run")

    lab.set_account(2)

    lab.wait_log("DRY-RUN", 15)
    assert lab.settings_bytes() == before
    assert fake.flips() == []


def test_a_switch_claude_json_does_not_show_is_acted_on_after_the_grace_and_only_noted(lab):
    """~/.claude.json is a cross-check, not a gate (verify_tests_r4 V4-1: on this machine a
    running Claude Code wrote an old oauthAccount back after a real switch): once the grace
    passes the switch is cswap's, the episode runs, and the disagreement is a log note. The
    CLIs follow the login, not that field (verify_tests_r5 O-1, verify_refute_r5 R5b), so a
    window up on the old account is still expected to log a stop: here it logs none it can
    read, which is alerted once ('may have changed') and re-armed anyway."""
    fake = lab.fake("--channel", "ch1:connected")
    lab.daemon("--confirm-account-seconds", "1")

    lab.set_sequence_only(2)

    lab.wait_log("account 2 (trigger: switch)", 15)
    assert "~/.claude.json shows another account" in lab.log()
    lab.wait_log("stopped nothing this agent can read", 15)
    wait_until(lambda: fake.flips()[:2] == ["removed", "applied True"], 15, "the flip")
    assert not any("no cswap switch" in a for a in lab.alerts())


def test_the_episode_budget_caps_the_flips_per_hour(lab):
    fake = lab.fake("--channel", "ch1:connected")
    lab.daemon("--max-episodes-per-hour", "2")

    lab.set_account(2)
    lab.wait_log("reconnected (account 2", 20)
    lab.set_account(1)
    lab.wait_log("reconnected (account 1", 20)
    lab.set_account(2)

    lab.wait_log("ALERT", 20)
    time.sleep(1.5)
    assert fake.flips().count("removed") == 2
    assert "budget" in lab.alerts()[0]


def test_no_vscode_session_means_nothing_to_do_and_no_alert(lab):
    before = lab.settings_bytes()
    lab.daemon()

    lab.set_account(2)

    lab.wait_log("no VS Code session", 15)
    assert lab.settings_bytes() == before
    assert lab.alerts() == []


# --- crash safety and the settings key -------------------------------------------------

def test_a_copy_of_settings_written_back_during_the_flip_is_repaired(lab):
    """A Claude Code process that read settings.json while the key was removed
    writes its copy back after write 2 (and after the first verify)."""
    fake = lab.fake("--channel", "ch1:connected", "--race-writer", "1.1")
    lab.daemon()

    lab.set_account(2)

    lab.wait_log("reconnected (account 2", 20)
    wait_until(lambda: (fake.state / "race.log").exists(), 10, "the racing writer to write")
    wait_until(lambda: lab.settings_doc().get(KEY) is True, 10, "the key to be back")
    doc = lab.settings_doc()
    assert doc["raceWriterStamp"] == 1
    assert list(doc).index(KEY) == list(SETTINGS).index(KEY)
    assert lab.alerts() == []


def test_a_flip_cut_off_between_its_two_writes_is_finished_on_the_next_start(lab):
    lab.fake("--channel", "ch1:connected")
    first = lab.daemon("--flip-gap", "8")

    lab.set_account(2)
    wait_until(lambda: KEY not in lab.settings_doc(), 15, "write 1 (the key removed)")
    first.send_signal(signal.SIGKILL)
    first.wait(timeout=5)
    cut_off = lab.settings_doc()
    lab.daemon()

    lab.wait_log("interrupted flip", 15)
    lab.wait_log("reconnected (account 2", 20)       # then it re-arms the window the cut-off flip left down
    assert KEY not in cut_off
    assert lab.settings_doc() == SETTINGS
    assert list(lab.settings_doc()).index(KEY) == list(SETTINGS).index(KEY)
    assert lab.alerts() == []


def test_a_missing_key_is_put_back_without_an_alert(lab):
    lab.write_settings(without_key(SETTINGS))
    lab.daemon()

    lab.wait_log("put it back", 15)
    assert lab.settings_doc()[KEY] is True
    assert lab.alerts() == []


def test_without_consent_a_missing_key_is_only_reported(lab):
    lab.write_settings(without_key(SETTINGS))
    before = lab.settings_bytes()
    lab.daemon(consent=False)

    wait_until(lambda: lab.status().get("settings_key") == "absent", 15, "the status to report the key")
    assert lab.settings_bytes() == before


def test_without_consent_a_missing_key_fails_the_healthcheck(lab, hc):
    """New sessions would start without Remote Control and nothing may put the key
    back: a problem for the outside channel, not a silent state."""
    lab.write_settings(without_key(SETTINGS))
    before = lab.settings_bytes()
    lab.daemon("--healthcheck-url", hc.url, consent=False)

    wait_until(lambda: hc.fails(), 15, "a /fail ping")

    assert KEY in hc.fails()[0][2]
    assert "consent" in hc.fails()[0][2]
    assert lab.settings_bytes() == before


def test_the_owners_choice_to_turn_the_setting_off_is_told_once(lab, hc):
    """An explicit false is the owner's decision: one alert, no reminders, and no
    failing healthcheck for it."""
    lab.write_settings(dict(SETTINGS, **{KEY: False}))
    lab.fake("--channel", "ch1:connected")
    lab.daemon("--healthcheck-url", hc.url, "--reminder-hours", "0.0002")

    lab.set_account(2)

    lab.wait_log("blocked", 15)
    time.sleep(2)
    assert len(lab.alerts()) == 1
    assert "turned off" in lab.alerts()[0]
    assert hc.fails() == []


def test_a_cut_off_flip_whose_file_was_then_rewritten_by_hand_keeps_its_journal(lab):
    """The key cannot be put back without reformatting the file: alert, change
    nothing, and keep the journal so a later start still knows the key is ours."""
    lab.fake("--channel", "ch1:connected")
    first = lab.daemon("--flip-gap", "8")
    lab.set_account(2)
    wait_until(lambda: KEY not in lab.settings_doc(), 15, "write 1 (the key removed)")
    first.send_signal(signal.SIGKILL)
    first.wait(timeout=5)
    lab.settings_path.write_text(json.dumps(lab.settings_doc(), indent=4) + "\n")
    before = lab.settings_bytes()

    lab.daemon()

    lab.wait_log("ALERT", 15)
    time.sleep(1)
    assert lab.settings_bytes() == before
    assert (lab.guard / "rc_flip.inprogress").exists()
    assert lab.status()["journal"] is True
    assert "format" in lab.alerts()[0]


def test_a_symlinked_settings_json_stays_a_symlink(lab):
    """settings.json kept elsewhere (dotfiles) and linked in: the flip rewrites the
    file the link points to and leaves the link in place."""
    real = lab.root / "dotfiles" / "claude-settings.json"
    real.parent.mkdir()
    real.write_bytes(lab.settings_bytes())
    before = real.read_bytes()
    lab.settings_path.unlink()
    lab.settings_path.symlink_to(real)
    fake = lab.fake("--channel", "ch1:connected")
    lab.daemon()

    lab.set_account(2)

    lab.wait_log("reconnected (account 2", 20)
    assert lab.settings_path.is_symlink()
    assert real.read_bytes() == before
    assert fake.toggles() == ["ch1 on"]


def test_the_backup_of_settings_json_is_private_to_the_owner(lab):
    lab.fake("--channel", "ch1:connected")
    lab.daemon()

    lab.set_account(2)

    lab.wait_log("reconnected (account 2", 20)
    backups = [p for p in lab.guard.iterdir() if "settings" in p.name and "backup" in p.name]
    assert [oct(p.stat().st_mode & 0o777) for p in backups] == ["0o600"]
    assert not list(lab.settings_path.parent.glob("settings.json.*"))


# --- start, catch-up, monitoring ------------------------------------------------------------

def test_a_window_an_earlier_switch_left_down_is_restored_at_start(lab):
    fake = lab.fake("--channel", "ch1:disconnected", "--history-failed-account")
    lab.daemon()

    lab.wait_log("reconnected (account 1", 20)
    assert fake.toggles() == ["ch1 on"]
    assert "trigger: catch-up" in lab.log()


def test_a_window_failed_on_login_and_idle_for_days_is_ignored(lab):
    fake = lab.fake("--channel", "w2:error", "--history-failed-login", "--registry-status", "idle",
                    "--registry-idle-hours", "300")
    lab.daemon("--down-minutes", "0.01")

    wait_until(lambda: [w.get("rc") for w in lab.status().get("windows", [])] == ["ignored"], 15,
               "the window to be reported as ignored")
    lab.set_account(2)
    lab.wait_log("nothing to re-arm", 15)
    time.sleep(1)
    assert fake.flips() == []
    assert lab.alerts() == []


def test_a_window_down_for_longer_than_down_minutes_alerts_once_and_says_when_it_is_back(lab):
    fake = lab.fake("--channel", "ch1:connected")
    lab.daemon("--down-minutes", "0.02")

    fake.control("drop-ch1")
    lab.wait_log("ALERT", 15)
    time.sleep(2)
    alerts_while_down = len(lab.alerts())
    fake.control("click-on-ch1")

    lab.wait_log("Remote Control back", 15)
    assert alerts_while_down == 1
    assert len(lab.alerts()) == 1
    assert "connection to claude.ai lost" in lab.alerts()[0]


def test_remote_control_the_owner_turned_off_is_reported_never_alerted_nor_flipped(lab, hc):
    """The owner's own click on the toggle (off) is a choice: reported as off, no alert,
    no failing healthcheck, and a switch has nothing to re-arm."""
    fake = lab.fake("--channel", "ch1:connected")
    lab.daemon("--down-minutes", "0.01", "--healthcheck-url", hc.url)

    fake.control("click-off-ch1")
    wait_until(lambda: [w.get("rc") for w in lab.status().get("windows", [])] == ["off"], 15,
               "the window to be reported off")
    lab.set_account(2)

    lab.wait_log("nothing to re-arm", 15)
    time.sleep(1)
    assert fake.flips() == []
    assert lab.alerts() == []
    assert hc.fails() == []


def test_a_down_window_is_alerted_again_when_its_reason_changes(lab):
    fake = lab.fake("--channel", "ch1:connected")
    lab.daemon("--down-minutes", "0.02")

    fake.control("drop-ch1")
    lab.wait_log("ALERT", 15)
    fake.control("fail-ch1", "Remote Control server rejected the request (HTTP 404)")

    wait_until(lambda: len(lab.alerts()) >= 2, 15, "a second alert naming the new reason")
    time.sleep(1.5)
    assert len(lab.alerts()) == 2
    assert "HTTP 404" in lab.alerts()[1]


def test_a_window_the_failed_episode_alerted_on_gets_no_second_alert_from_the_monitor(lab):
    lab.fake("--channel", "ch1:connected", "--ignore-flip")
    lab.daemon("--down-minutes", "0.01")

    lab.set_account(2)

    lab.wait_log("ALERT", 25)
    time.sleep(2)
    assert len(lab.alerts()) == 1


def test_the_healthcheck_is_pinged_every_tick_and_fails_while_remote_control_is_down(lab, hc):
    fake = lab.fake("--channel", "ch1:connected")
    lab.daemon("--healthcheck-url", hc.url, "--down-minutes", "0.02")

    wait_until(lambda: len(hc.oks()) >= 2, 15, "two success pings")
    fake.control("drop-ch1")
    wait_until(lambda: hc.fails(), 15, "a /fail ping")
    fails_seen = len(hc.oks())
    fake.control("click-on-ch1")
    wait_until(lambda: len(hc.oks()) > fails_seen, 15, "a success ping after the recovery")

    assert "window1" in hc.fails()[0][2]
    assert hc.fails()[0][0] == "POST"


def test_a_terminal_watcher_that_stopped_beating_fails_the_healthcheck(lab, hc):
    """Installed with --with-terminal, rc_watcher's heartbeat is this agent's to watch."""
    beat = lab.guard / "rc_watcher.heartbeat"
    beat.write_text("0\n")
    hour_ago = time.time() - 3600
    os.utime(beat, (hour_ago, hour_ago))
    (lab.guard / "rc_agents.json").write_text(json.dumps({"rc_watcher_heartbeat": str(beat)}))
    lab.daemon("--healthcheck-url", hc.url)

    wait_until(lambda: hc.fails(), 15, "a /fail ping")

    assert "rc_watcher" in hc.fails()[0][2]
    assert "rc_watcher" in lab.alerts()[0]


def test_an_outside_check_that_does_not_answer_is_alerted_here_and_reported(lab):
    """A wrong ping URL, or no route to healthchecks.io: the channel that should page is
    itself dead, so the owner is told on the Mac and the status carries the problem
    (the check's URL is never written: it is what lets anyone ping it)."""
    lab.daemon("--healthcheck-url", "http://127.0.0.1:9/ping/dead-check-id")

    lab.wait_log("ALERT", 15)

    assert "healthchecks.io" in lab.alerts()[0]
    assert any("healthchecks.io" in p for p in lab.status()["problems"])
    assert "dead-check-id" not in scan_guard_dir(lab)


def test_a_tool_that_keeps_removing_the_key_is_alerted_after_three_put_backs_in_an_hour(lab):
    """Each removal is put back without an alert, but a writer that keeps removing it
    and the agent would rewrite the owner's file every 30 s, unseen."""
    lab.daemon()
    remove_the_key_and_wait_until_it_is_back(lab)
    remove_the_key_and_wait_until_it_is_back(lab)
    alerts_after_two = list(lab.alerts())

    remove_the_key_and_wait_until_it_is_back(lab)

    lab.wait_log("ALERT", 10)
    assert alerts_after_two == []
    assert "keeps removing" in lab.alerts()[0]


def test_the_healthcheck_fails_while_settings_json_cannot_be_repaired(lab, hc):
    lab.write_settings(without_key(SETTINGS))
    lab.settings_path.parent.chmod(0o500)
    try:
        lab.daemon("--healthcheck-url", hc.url)
        wait_until(lambda: hc.fails(), 15, "a /fail ping")
    finally:
        lab.settings_path.parent.chmod(0o755)

    assert KEY in hc.fails()[0][2]


def test_the_status_says_which_account_and_never_carries_secrets(lab):
    fake = lab.fake("--channel", "ch1:connected")
    fake.control("prompt")
    fake.control("permission-line")
    lab.daemon()

    lab.set_account(2)

    lab.wait_log("reconnected (account 2", 20)
    everything = scan_guard_dir(lab)
    assert lab.status()["active_account"] == "2"
    assert lab.status()["settings_key"] == "true"
    assert "SECRET" not in everything
    assert "example.com" not in everything
    assert ACCOUNTS[2]["uuid"] not in everything
    assert ACCOUNTS[2]["org"] not in everything


def test_the_local_time_on_log_lines_is_never_used_for_the_proof(lab):
    """The extension's line prefix is local time at writing; after a time-zone
    change it can be hours off. Only the CLI's UTC stamp and file order count."""
    lab.fake("--channel", "ch1:connected", "--prefix-offset-hours", "-9")
    lab.daemon()

    lab.set_account(2)

    lab.wait_log("reconnected (account 2", 20)
    assert lab.alerts() == []


def test_the_heartbeat_moves_and_a_second_instance_exits_2(lab):
    lab.daemon()
    beat = lab.guard / "rc_reconnect.heartbeat"
    wait_until(beat.exists, 10, "the heartbeat file")
    first = beat.stat().st_mtime
    wait_until(lambda: beat.stat().st_mtime > first, 10, "the heartbeat to move")

    second = lab.run(timeout=20)

    assert second.returncode == 2
    assert "rc_reconnect.lock" in second.stderr


def test_refuses_to_start_without_a_readable_cswap_account(lab):
    (lab.cswap / "sequence.json").unlink()

    out = lab.run(timeout=20)

    assert out.returncode == 2
    assert "cswap" in out.stderr


# --- one-shot modes ---------------------------------------------------------------------------

def test_flip_once_asks_the_running_daemon_and_reports_what_the_extension_did(lab):
    """No switch: a channel the owner switched off by hand is turned on again by
    the flip (the consent sentence says so); the file ends as it started."""
    before = lab.settings_bytes()
    fake = lab.fake("--channel", "ch1:disconnected")
    lab.daemon()

    out = lab.run("--flip-once", "--reason", "drill", timeout=40)

    assert out.returncode == 0, out.stdout + out.stderr
    assert fake.toggles() == ["ch1 on"]
    assert lab.settings_bytes() == before
    assert lab.status()["last_episode"]["trigger"] == "request: drill"


def test_flip_once_without_a_running_daemon_does_the_flip_itself(lab):
    before = lab.settings_bytes()
    fake = lab.fake("--channel", "ch1:disconnected")
    lab.give_consent()

    out = lab.run("--flip-once", "--reason", "drill", timeout=40)

    assert out.returncode == 0, out.stdout + out.stderr
    assert fake.toggles() == ["ch1 on"]
    assert lab.settings_bytes() == before


def test_self_test_says_what_a_flip_would_do_and_writes_nothing(lab):
    lab.fake("--channel", "ch1:connected")
    lab.give_consent()
    before = lab.settings_bytes()
    guard_before = sorted(p.name for p in lab.guard.iterdir())

    out = lab.run("--self-test", timeout=30)

    assert out.returncode == 0, out.stdout + out.stderr
    assert "window1" in out.stdout
    assert "a flip now would" in out.stdout
    assert lab.settings_bytes() == before
    assert sorted(p.name for p in lab.guard.iterdir()) == guard_before
