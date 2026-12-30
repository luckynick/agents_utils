"""Verification round 5's findings, as regressions (fix round 6).

The robustness refuter's probes (run folder 20261010_rc_reconnect,
scratch_refute_r5/refute_r5_tests.py: R5a, R5b, R5c, R5n) with their
expectations turned to the fixed behaviour, and the test verifier's coverage
gaps and nits (verify_tests_r5.md: V5-1 the confirm grace, V5-2
autoswitch_untouched, N-2 a future-dated request's wording, N-3 the dry-run
install and the consent). Same scratch world as test_rc_round4.py: HOME, the
guard dir and the cswap dir under tmp_path; cswap, launchctl, osascript and
healthchecks.io are the lab's recording stubs; the VS Code window is the fake
extension host.

The fact R5a and R5b build on (this machine, 10-12/13, read-only): a window's
long-lived Claude Code process wrote its old oauthAccount back into
~/.claude.json ~2 s after the cswap switch of 10-12 23:36, with no
account-change line (the CLIs follow the login, not that field), and the file
then disagreed with cswap for hours. It is the only write-back of the 16
switches since 10-03 that persisted (claude-swap.log: every other switch found
the file on the previous switch's target; verify_tests_r6.md V6-3), so it may
be a race; but once it happens, ~/.claude.json disagreeing with cswap is a
standing condition, not an event.
The fake models it with its `keep-login` control and a rewrite of the file.
"""
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from rc_lab import (ACCOUNTS, FAST, RC_DRILL, RC_RECONNECT, Healthcheck, RcLab, wait_until,  # noqa: E402
                    write_json_atomic)
from rc_fake_vscode import ACCOUNT_CHANGED_DETAIL  # noqa: E402
from test_rc_round2 import check, installer, window_rc  # noqa: E402
from test_rc_round4 import checks_of, details_of, ready_world, report, start_drill  # noqa: E402


@pytest.fixture
def lab(tmp_path):
    lab = RcLab(tmp_path)
    yield lab
    lab.close()


@pytest.fixture
def hc():
    check_ = Healthcheck()
    yield check_
    check_.close()


def stale_identity(lab, n: int) -> None:
    cj = lab.home / ".claude.json"
    doc = json.loads(cj.read_text())
    doc["oauthAccount"] = {"accountUuid": ACCOUNTS[n]["uuid"], "organizationUuid": ACCOUNTS[n]["org"],
                           "emailAddress": ACCOUNTS[n]["email"]}
    write_json_atomic(cj, doc)


def written_back(lab, fake, n: int) -> None:
    """The write-back as the window sees it: another process's old copy, no account change logged."""
    fake.control("keep-login")
    wait_until(lambda: not (fake.state / "keep-login").exists(), 10, "the fake to read keep-login")
    stale_identity(lab, n)


def problems(lab) -> list:
    return lab.status().get("problems", [])


def login_change_problem(lab) -> bool:
    return any("no cswap switch" in p for p in problems(lab))


def unnamed_agent_cmd(lab, *extra: str) -> list:
    """rc_reconnect.py's command line with no --guard-dir / --cswap-dir: the dirs come only
    from whatever the shell carries."""
    return [sys.executable, str(RC_RECONNECT), "--home", str(lab.home), "--vscode-logs", str(lab.logs),
            "--managed-settings", str(lab.root / "managed-settings.json"), *FAST, *extra]


def unnamed_drill_cmd(lab, *args: str) -> list:
    return [sys.executable, str(RC_DRILL), "--out-dir", str(lab.root / "drill"), "--home", str(lab.home),
            "--vscode-logs", str(lab.logs), "--cswap-bin", str(lab.cswap_stub), "--launchctl", str(lab.launchctl),
            "--skip-tests", "--poll", "0.2", "--outcome-timeout", "25", "--hold-seconds", "1",
            "--idle-minutes", "0", "--quiet-minutes", "0", "--extension-quiet-seconds", "0", *args]


# --- R5a: a stop while ~/.claude.json holds a written-back account ---------------------------------------------

def test_a_stop_long_after_claude_json_was_written_back_is_a_plain_witness_under_cswaps_account(lab, hc):
    """cswap switched 1 -> 2 and the window was re-armed; then the window's own CLI wrote account 1
    back into ~/.claude.json (a note, no login change). A later account-change stop (an early
    bind stopped again, a late line) is not 'a login change cswap did not make': the
    disagreement began long before it. It is a witness under cswap's account: re-armed, no
    relabel, no identity problem, no page, --check clean, and the account history untouched
    (the next switch 2 -> 1 still expects the window, up on account 2, to log a stop)."""
    fake = lab.fake("--channel", "ch1:connected")
    lab.daemon("--confirm-account-seconds", "1", "--healthcheck-url", hc.url, "--down-minutes", "0.02")
    lab.set_account(2)
    lab.wait_log("reconnected (account 2", 30)
    written_back(lab, fake, 1)
    lab.wait_log("~/.claude.json shows another account", 15)
    time.sleep(3)                                    # the disagreement is older than --confirm-account-seconds

    fake.control("fail-ch1", ACCOUNT_CHANGED_DETAIL)

    lab.wait_log("(trigger: witness)", 25)
    witness = [line for line in lab.log().splitlines() if "(trigger: witness)" in line][-1]
    assert "account 2 (trigger: witness)" in witness, witness
    wait_until(lambda: lab.log().count("reconnected (account 2") >= 2, 30, "the witness episode's reconnect")
    time.sleep(2.5)                                  # a login-change problem would be raised by now
    assert not login_change_problem(lab)
    assert not any("no cswap switch" in a for a in lab.alerts())
    assert not any("no cswap switch" in body for _, _, body in hc.fails())
    st = lab.status()
    assert st["active_account"] == "2" and st["last_episode"]["account"] == "2"
    assert fake.toggles() == ["ch1 on", "ch1 on"]
    out = check(lab)
    assert "no cswap switch" not in out.stdout, out.stdout

    lab.set_account(1)                               # the fake keeps its login (keep-login): it logs no stop
    lab.wait_log("account 1 (trigger: switch)", 15)
    lab.wait_log("stopped nothing this agent can read", 25)


# --- R5b: a switch first seen after the write-back --------------------------------------------------------------

def test_a_switch_first_seen_after_the_write_back_still_expects_the_windows_stop(lab):
    """The agent's loop was busy (a notification, a flip) across the switch and the write-back
    that follows it ~3 s later: it first sees cswap on account 2 with ~/.claude.json back on
    account 1 and takes the switch after the grace. The window was up on account 1, so it is
    still expected to log a stop: a reworded stop line is caught ('may have changed') and the
    window re-armed, not reported up while its Remote Control is down."""
    fake = lab.fake("--channel", "ch1:connected", "--new-stop-wording")
    agent = lab.daemon("--confirm-account-seconds", "1", "--down-minutes", "0.02")
    os.kill(agent.pid, signal.SIGSTOP)
    try:
        lab.set_account(2)
        wait_until(lambda: "Bridge state -> failed" in fake.text(), 10, "the reworded stop line")
        written_back(lab, fake, 1)
    finally:
        os.kill(agent.pid, signal.SIGCONT)

    lab.wait_log("taken from cswap's sequence.json", 15)
    lab.wait_log("may have changed", 25)
    wait_until(lambda: fake.toggles() == ["ch1 on"], 20, "the extension to turn the channel on")
    assert "nothing-to-do" not in lab.log()


# --- R5c: a blocked switch, the cause then removed by the owner ---------------------------------------------------

def assert_re_armed_once_repaired(lab, fake, good: bytes) -> None:
    lab.wait_log("(trigger: repaired)", 15)
    lab.wait_log("reconnected (account 2", 30)
    assert fake.toggles() == ["ch1 on"]
    wait_until(lambda: window_rc(lab) == ["up"], 15, "the window up")
    assert lab.settings_bytes() == good


def test_a_switch_blocked_by_a_corrupt_settings_json_is_re_armed_once_the_owner_fixes_it(lab):
    """A switch that ends `blocked` on something the owner can fix is remembered; when the
    tick finds the cause gone (the owner fixed it, as the alert asked), the windows it left
    down are re-armed once (trigger 'repaired'), not left down until the next switch."""
    fake = lab.fake("--channel", "ch1:connected")
    good = lab.settings_bytes()
    lab.daemon("--down-minutes", "0.02")
    lab.settings_path.write_bytes(b'{"theme": "dark", "remoteControlAtStartup": true, ')   # cut off mid-write
    lab.set_account(2)
    lab.wait_log("blocked", 25)
    assert fake.toggles() == []

    lab.settings_path.write_bytes(good)              # the owner repairs the file

    assert_re_armed_once_repaired(lab, fake, good)


def test_a_switch_blocked_by_a_project_opt_out_is_re_armed_once_the_owner_removes_it(lab):
    project = lab.root / "optout-project"
    optout = project / ".claude" / "settings.local.json"
    optout.parent.mkdir(parents=True)
    optout.write_text(json.dumps({"remoteControlAtStartup": False}))
    fake = lab.fake("--channel", "ch1:connected", cwd=str(project))
    good = lab.settings_bytes()
    lab.daemon("--down-minutes", "0.02")
    lab.set_account(2)
    lab.wait_log("blocked", 25)
    assert fake.toggles() == []

    optout.unlink()                                  # the owner removes the project's opt-out

    assert_re_armed_once_repaired(lab, fake, good)


def test_a_blocked_switch_whose_cause_stays_is_not_re_armed(lab):
    """While the cause stands nothing is written (the episode budget and the alert stay as they were)."""
    fake = lab.fake("--channel", "ch1:connected")
    lab.daemon("--down-minutes", "0.02")
    lab.settings_path.write_bytes(b'{"theme": "dark", "remoteControlAtStartup": true, ')
    lab.set_account(2)
    lab.wait_log("blocked", 25)
    time.sleep(3)
    assert "(trigger: repaired)" not in lab.log()
    assert fake.flips() == [] and fake.toggles() == []


# --- R5n: a guard dir merely inherited from the shell ------------------------------------------------------------

def test_flip_once_refuses_a_guard_dir_merely_inherited_from_the_shell(tmp_path):
    """--flip-once in a shell a test or drill left CLAUDE_USAGE_GUARD_DIR /
    CLAUDE_USAGE_GUARD_CSWAP_DIR in would take its consent, cswap view and log from that dir
    and flip --home (the real home by default). Refused (exit 2, naming the variable), as the
    installer refuses it; nothing written anywhere."""
    other = RcLab(tmp_path / "other")                # the lab the shell still points at: it holds a consent
    mine = RcLab(tmp_path / "mine")
    try:
        other.give_consent()
        fake = mine.fake("--channel", "ch1:disconnected")
        before = mine.settings_bytes()
        env = mine.env()
        env["CLAUDE_USAGE_GUARD_DIR"] = str(other.guard)
        env["CLAUDE_USAGE_GUARD_CSWAP_DIR"] = str(other.cswap)

        out = subprocess.run(unnamed_agent_cmd(mine, "--flip-once", "--reason", "leftover-shell"),
                             capture_output=True, text=True, timeout=120, env=env)

        assert out.returncode == 2, out.stdout + out.stderr
        assert "CLAUDE_USAGE_GUARD_DIR" in out.stderr
        time.sleep(1)
        assert fake.flips() == [] and fake.toggles() == []
        assert mine.settings_bytes() == before
        assert not (other.guard / "rc_reconnect.log").exists()
    finally:
        mine.close()
        other.close()


def test_the_drill_refuses_a_guard_dir_merely_inherited_from_the_shell(lab):
    """The drill acts on the guard dir too (its flip request, its lock, the guard's switch
    state): one merely inherited from the shell is refused before anything is done."""
    fake = ready_world(lab)

    out = subprocess.run(unnamed_drill_cmd(lab, "--mode", "flip"), capture_output=True, text=True, timeout=120,
                         env=lab.env())

    assert out.returncode == 2, out.stdout + out.stderr
    assert "CLAUDE_USAGE_GUARD_DIR" in out.stderr
    assert not (lab.root / "drill" / "drill_report.json").exists()
    assert fake.flips() == []


# --- V5-1: the confirm grace -------------------------------------------------------------------------------------

def test_a_switch_claude_json_does_not_show_is_taken_only_after_the_grace(lab):
    """cswap's sequence.json moved and ~/.claude.json did not: the switch is taken after
    --confirm-account-seconds, not at the first poll."""
    lab.fake("--channel", "ch1:connected")
    lab.daemon("--confirm-account-seconds", "3")

    lab.set_sequence_only(2)
    lab.wait_log("account switched 1 -> 2", 5)
    time.sleep(1)

    assert "switch to account 2" not in lab.log()
    lab.wait_log("switch to account 2 taken from cswap's sequence.json", 6)


# --- V5-2: autoswitch_untouched ------------------------------------------------------------------------------------

def guard_records_a_switch(lab) -> None:
    """What the never-idle guard writes after its `cswap switch N` (no lastSwitchAt in cswap's state)."""
    now = time.time()
    write_json_atomic(lab.guard / "switch_state.json", {"at": now, "last_switched_at": now,
                                                        "result": "switched", "from": "1", "to": "2"})


def cswap_auto_records_a_switch(lab) -> None:
    lab.set_last_auto_switch(0)


@pytest.mark.parametrize("record", [guard_records_a_switch, cswap_auto_records_a_switch])
def test_a_switch_recorded_by_the_guard_or_cswap_auto_during_the_hold_fails_autoswitch_untouched(lab, record):
    """The never-idle guard (its switch_state.json last_switched_at) or cswap auto (its
    autoswitch_state lastSwitchAt) recording a switch during the drill fails
    autoswitch_untouched."""
    ready_world(lab)
    drill, out = start_drill(lab, "--live", "--hold-seconds", "6")
    wait_until(lambda: "windows_up" in out.read_text(), 90, "the drill's checks after its switch")

    record(lab)
    drill.wait(timeout=90)

    rep = report(lab)
    assert checks_of(rep)["autoswitch_untouched"] is False, details_of(rep)["autoswitch_untouched"]
    assert drill.returncode == 1, out.read_text()


# --- N-3: the dry-run install and a consent in force --------------------------------------------------------------

def test_the_dry_run_install_says_a_consent_is_in_force(lab):
    lab.give_consent()

    out = installer(lab, "--install", "--dry-run", "--no-healthcheck")

    assert out.returncode == 0, out.stdout + out.stderr
    assert "consent in force since" in out.stdout
    assert lab.loaded_agents() == {}
