"""Verification round 6's findings, as regressions (fix round 7).

The test verifier's findings (run folder 20261010_rc_reconnect,
verify_tests_r6.md: V6-2 the live drill and cswap's reconciling self-switch,
V6-1 a login change a write-back hides, V6-4 five unpinned seams; probes in
scratch_verify_tests_r6/test_r6_probes.py) and the robustness refuter's
(verify_refute_r6.md: R6a the `blocked` memory against a file-system failure
and the budget, R6b the passive drill against the write-back, R6c the texts of
a switch the CLI does not log; probes in scratch_refute_r6/refute_r6_tests.py),
with their expectations turned to the fixed behaviour. Same scratch world as
test_rc_round5.py: HOME, the guard dir and the cswap dir under tmp_path; cswap,
launchctl, osascript and healthchecks.io are the lab's recording stubs (the
cswap stub now also reconciles a switch to the slot ~/.claude.json shows when
sequence.json is on another one, as claude-swap 0.26.0's switch_to does); the
VS Code window is the fake extension host.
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
from rc_lab import INSTALLER, KEY, SETTINGS, Healthcheck, RcLab, wait_until  # noqa: E402
from rc_fake_vscode import ACCOUNT_CHANGED_DETAIL  # noqa: E402
from test_rc_round2 import check, window_rc  # noqa: E402
from test_rc_round4 import (checks_of, details_of, ready_world, report, seq_account, start_drill,  # noqa: E402
                            switch_calls)
from test_rc_round5 import (login_change_problem, stale_identity, unnamed_agent_cmd, unnamed_drill_cmd,  # noqa: E402
                            written_back)

CUT_OFF = b'{"theme": "dark", "remoteControlAtStartup": true, '      # a settings.json cut off mid-write
TOGGLE = "toggle off and on"                                         # the remedy when Remote Control survived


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


def state(lab) -> dict:
    path = lab.guard / "rc_reconnect_state.json"
    return json.loads(path.read_text()) if path.exists() else {}


def repaired_episodes(lab) -> int:
    return lab.log().count("(trigger: repaired)")


def stage(rep: dict, name: str) -> dict:
    return next(s for s in rep["stages"] if s["name"] == name)


def swap_log(lab) -> str:
    return (lab.cswap / "claude-swap.log").read_text()


# --- V6-2: the live drill and cswap's reconciling self-switch ---------------------------------------------------

def test_the_live_drill_counts_a_reconciled_switch_back_as_its_own(lab):
    """The drill switches 1 -> 2; during the hold the window's CLI writes account 1 back into
    ~/.claude.json; the drill's `cswap switch 1` is then, to cswap, a switch to the slot the
    file shows: reconciled (sequence.json moves back, one log line) and answered
    switched=false / already-active. It is the drill's own switch back, not someone else's:
    the checks for account 1 run, both log lines are the drill's, the verdict is pass."""
    fake = ready_world(lab)
    drill, out = start_drill(lab, "--live", "--hold-seconds", "8")
    wait_until(lambda: "windows_up" in out.read_text(), 90, "the drill's checks after its switch")
    written_back(lab, fake, 1)
    wait_until(lambda: seq_account(lab) == 1, 90, "the drill's switch back")
    fake.control("fail-ch1", ACCOUNT_CHANGED_DETAIL)     # the login moved back to 1: the CLI stops its bridge
    drill.wait(timeout=180)

    rep = report(lab)
    c, d = checks_of(rep), details_of(rep)
    assert switch_calls(lab) == ["switch 2 --json", "switch 1 --json"]
    assert "Switched from account 1 to 1" in swap_log(lab)          # cswap reconciled
    assert c["switched_back"] is True and "someone else" not in d["switched_back"], d["switched_back"]
    assert c["two_switch_lines"] is True, d["two_switch_lines"]
    assert any(x["name"] == "windows_up" and x["ok"] for x in stage(rep, "D-switch-back")["checks"])
    assert rep["verdict"] == "pass" and drill.returncode == 0, out.read_text()


def test_the_live_drill_started_while_claude_json_holds_a_written_back_account_counts_its_reconciled_switch(lab):
    """This machine on 10-13: cswap on account 2, ~/.claude.json written back to account 1.
    The drill's original account is 2, its other 1: `cswap switch 1` is reconciled (a real
    switch answered already-active). The drill counts it as made, checks it, and switches
    back; nobody else switched."""
    fake = ready_world(lab)
    lab.set_account(2)
    lab.wait_log("reconnected (account 2", 30)
    written_back(lab, fake, 1)
    lab.wait_log("~/.claude.json shows another account", 15)

    drill, out = start_drill(lab, "--live", "--hold-seconds", "3")
    wait_until(lambda: seq_account(lab) == 1, 90, "the drill's switch")
    fake.control("fail-ch1", ACCOUNT_CHANGED_DETAIL)     # the login moved 2 -> 1
    wait_until(lambda: len(switch_calls(lab)) == 2 and seq_account(lab) == 2, 120, "the drill's switch back")
    fake.control("fail-ch1", ACCOUNT_CHANGED_DETAIL)     # and 1 -> 2
    drill.wait(timeout=180)

    rep = report(lab)
    c, d = checks_of(rep), details_of(rep)
    assert switch_calls(lab) == ["switch 1 --json", "switch 2 --json"]
    assert "Switched from account 1 to 1" in swap_log(lab)
    assert c["switched"] is True and "already-active" in d["switched"], d["switched"]
    assert c["two_switch_lines"] is True, d["two_switch_lines"]
    assert rep["verdict"] == "pass" and drill.returncode == 0, out.read_text()


# --- V6-1: a login change cswap did not make, then the write-back -------------------------------------------------

def test_a_login_change_a_write_back_hides_stays_a_problem_until_cswap_switches(lab, hc):
    """The login moves to account 2 with no cswap switch (a cswap cut short, a /login by hand);
    the window's CLI stops its bridge and then writes its old oauthAccount (account 1) back, so
    ~/.claude.json agrees with cswap again within a second. The two files agreeing is not the
    repair: the problem stays (alert, /fail) until cswap records a switch."""
    fake = lab.fake("--channel", "ch1:connected")
    lab.daemon("--confirm-account-seconds", "2", "--healthcheck-url", hc.url)
    stale_identity(lab, 2)                               # the login moves; the fake follows it: it stops
    wait_until(lambda: "signed-in claude.ai account" in fake.text(), 10, "the window's account-change stop")
    written_back(lab, fake, 1)

    lab.wait_log("account 2 (trigger: witness)", 25)
    lab.wait_log("reconnected (account 2", 30)
    wait_until(lambda: login_change_problem(lab), 15, "the login change as a problem")
    wait_until(lambda: any("no cswap switch" in body for _, _, body in hc.fails()), 20, "the page")
    assert any("no cswap switch" in a for a in lab.alerts())
    assert lab.status()["identity_agrees"] is True       # the write-back made the two files agree
    time.sleep(2)
    assert login_change_problem(lab)                     # agreement alone does not clear it

    lab.set_account(2)                                   # cswap switches: the problem's remedy

    wait_until(lambda: not login_change_problem(lab), 20, "the problem to clear")


def test_a_login_change_whose_stop_the_agent_first_reads_after_the_write_back_is_still_a_login_change(lab):
    """The agent saw ~/.claude.json move to account 2 (cswap on 1); its loop was then held up
    across the window's stop and the write-back. The stop came within the grace of the file
    moving: a login change (relabelled, a problem), though the file agrees again by the time
    the agent reads the stop."""
    fake = lab.fake("--channel", "ch1:connected")
    fake.control("keep-login")                           # the fake's stops come from the test only
    wait_until(lambda: not (fake.state / "keep-login").exists(), 10, "the fake to read keep-login")
    agent = lab.daemon("--confirm-account-seconds", "3")
    stale_identity(lab, 2)
    lab.wait_log("~/.claude.json shows another account", 10)
    os.kill(agent.pid, signal.SIGSTOP)
    try:
        fake.control("fail-ch1", ACCOUNT_CHANGED_DETAIL)
        wait_until(lambda: "State change: failed" in fake.text(), 10, "the window's stop")
        stale_identity(lab, 1)                           # the write-back
    finally:
        os.kill(agent.pid, signal.SIGCONT)

    lab.wait_log("(trigger: witness)", 25)
    witness = [line for line in lab.log().splitlines() if "(trigger: witness)" in line][-1]
    assert "account 2 (trigger: witness)" in witness, witness
    wait_until(lambda: login_change_problem(lab), 15, "the login change as a problem")


# --- V6-4: five seams no test pinned ----------------------------------------------------------------------------

def test_a_stop_just_after_the_agent_starts_on_a_written_back_file_is_a_plain_witness(lab):
    """(a) At the agent's start nobody knows when ~/.claude.json moved, so a stop right after
    it is a plain witness under cswap's account: no relabel, no problem."""
    lab.set_sequence_only(2)                             # cswap on 2; ~/.claude.json on 1 (written back)
    fake = lab.fake("--channel", "ch1:connected")
    lab.daemon("--confirm-account-seconds", "5")
    fake.control("fail-ch1", ACCOUNT_CHANGED_DETAIL)

    lab.wait_log("(trigger: witness)", 25)
    witness = [line for line in lab.log().splitlines() if "(trigger: witness)" in line][-1]
    assert "account 2 (trigger: witness)" in witness, witness
    lab.wait_log("reconnected (account 2", 30)
    time.sleep(1)
    assert not login_change_problem(lab)


def test_a_blocked_switch_whose_project_opt_out_stays_is_not_re_armed(lab):
    """(b) A standing project opt-out is a standing cause: no `repaired` episode, one block."""
    project = lab.root / "optout-project"
    optout = project / ".claude" / "settings.local.json"
    optout.parent.mkdir(parents=True)
    optout.write_text(json.dumps({KEY: False}))
    fake = lab.fake("--channel", "ch1:connected", cwd=str(project))
    lab.daemon("--down-minutes", "0.02")
    lab.set_account(2)
    lab.wait_log(": blocked", 25)

    time.sleep(3)

    assert "(trigger: repaired)" not in lab.log()
    assert lab.log().count(": blocked:") == 1
    assert fake.flips() == []


def test_a_switch_that_flips_while_a_block_is_remembered_spends_the_memory(lab):
    """(c) A switch blocked by a cut-off settings.json is remembered; the owner repairs the file
    and cswap switches back before the agent's next tick. That switch's flip re-arms the window,
    so the memory is spent: no `repaired` episode follows."""
    fake = lab.fake("--channel", "ch1:connected")
    good = lab.settings_bytes()
    agent = lab.daemon("--down-minutes", "0.02")
    lab.settings_path.write_bytes(CUT_OFF)
    lab.set_account(2)
    lab.wait_log(": blocked", 25)
    wait_until(lambda: state(lab).get("blocked"), 5, "the block remembered")
    os.kill(agent.pid, signal.SIGSTOP)
    try:
        lab.settings_path.write_bytes(good)
        lab.set_account(1)
    finally:
        os.kill(agent.pid, signal.SIGCONT)

    lab.wait_log("reconnected (account 1", 30)
    time.sleep(2)
    assert "(trigger: repaired)" not in lab.log()
    assert "blocked" not in state(lab)
    assert fake.toggles() == ["ch1 on"]


def test_self_test_refuses_a_guard_dir_merely_inherited_from_the_shell(tmp_path):
    """(d) --self-test in a shell a test or drill left the dir variables in."""
    other = RcLab(tmp_path / "other")
    mine = RcLab(tmp_path / "mine")
    try:
        other.give_consent()
        env = mine.env(CLAUDE_USAGE_GUARD_DIR=str(other.guard), CLAUDE_USAGE_GUARD_CSWAP_DIR=str(other.cswap))

        out = subprocess.run(unnamed_agent_cmd(mine, "--self-test"), capture_output=True, text=True, timeout=60,
                             env=env)

        assert out.returncode == 2, out.stdout + out.stderr
        assert "CLAUDE_USAGE_GUARD_DIR" in out.stderr and "CLAUDE_USAGE_GUARD_CSWAP_DIR" in out.stderr
        assert out.stdout == ""
        assert not (other.guard / "rc_reconnect.log").exists()
    finally:
        mine.close()
        other.close()


def _commands(lab, guard: list) -> dict:
    return {
        "self-test": unnamed_agent_cmd(lab, "--self-test", *guard),
        "flip-once": unnamed_agent_cmd(lab, "--flip-once", "--reason", "leftover-shell", *guard),
        "drill": unnamed_drill_cmd(lab, "--mode", "flip", *guard),
        "installer": [sys.executable, str(INSTALLER), "--check", "--launchctl", str(lab.launchctl), *guard],
    }


@pytest.mark.parametrize("script", ["self-test", "flip-once", "drill", "installer"])
def test_a_cswap_dir_merely_inherited_is_refused_with_the_guard_dir_named(tmp_path, script):
    """(e) The cswap half of the inherited-dir refusal, on its own: the guard dir is named on
    the command line, only CLAUDE_USAGE_GUARD_CSWAP_DIR comes from the shell."""
    other = RcLab(tmp_path / "other")
    mine = RcLab(tmp_path / "mine")
    try:
        env = mine.env(CLAUDE_USAGE_GUARD_CSWAP_DIR=str(other.cswap))
        cmd = _commands(mine, ["--guard-dir", str(mine.guard)])[script]

        out = subprocess.run(cmd, capture_output=True, text=True, timeout=120, env=env)

        assert out.returncode == 2, out.stdout + out.stderr
        assert "CLAUDE_USAGE_GUARD_CSWAP_DIR" in out.stderr
        assert "CLAUDE_USAGE_GUARD_DIR is set" not in out.stderr
        assert mine.stub_calls() == [] and other.stub_calls() == []
    finally:
        mine.close()
        other.close()


# --- R6a: the `blocked` memory against a file-system failure and the budget --------------------------------------

def test_a_put_back_that_fails_on_the_file_system_is_retried_with_a_backoff_then_re_armed(lab):
    """The key missing and ~/.claude not writable: the switch's put-back fails. The `repaired`
    re-arm is retried with a growing backoff (a tick, two, three ...), not on every tick; once
    the folder is writable again the window is re-armed."""
    doc = dict(SETTINGS)
    del doc[KEY]
    lab.write_settings(doc)
    fake = lab.fake("--channel", "ch1:connected")
    claude_dir = lab.home / ".claude"
    claude_dir.chmod(0o555)
    try:
        lab.daemon("--down-minutes", "0.02")
        lab.set_account(2)
        lab.wait_log(f": blocked: {KEY} is missing and could not be put back", 25)
        time.sleep(6)                                    # 20 ticks of the lab's 0.3 s
        n = repaired_episodes(lab)
        assert n <= 9, lab.log()                         # a backoff: tick x 1, 2, 3 ...; not one per tick
        assert state(lab).get("blocked"), "the block is still remembered"
        assert fake.flips() == [] and fake.toggles() == []
    finally:
        claude_dir.chmod(0o755)                          # the owner frees the folder

    lab.wait_log("reconnected (account 2", 30)
    assert fake.toggles() == ["ch1 on"]
    assert lab.settings_doc()[KEY] is True


def test_a_flip_that_fails_on_the_file_system_is_remembered_and_re_armed_once_writable(lab):
    """The key true, ~/.claude not writable: the flip's write 1 fails. That switch is
    remembered like any blocked one the owner can fix; once the folder is writable again the
    window is re-armed (trigger 'repaired'), not left down until the next switch."""
    fake = lab.fake("--channel", "ch1:connected")
    claude_dir = lab.home / ".claude"
    claude_dir.chmod(0o555)
    try:
        lab.daemon("--down-minutes", "0.02")
        lab.set_account(2)
        lab.wait_log("cannot write ~/.claude/settings.json", 25)
        wait_until(lambda: state(lab).get("blocked"), 5, "the failed flip remembered")
    finally:
        claude_dir.chmod(0o755)

    lab.wait_log("(trigger: repaired)", 15)
    lab.wait_log("reconnected (account 2", 30)
    assert fake.toggles() == ["ch1 on"]
    assert "blocked" not in state(lab)


def test_a_repair_the_hourly_budget_refuses_is_kept_and_re_armed_once_a_flip_is_allowed(lab):
    """The memory is not spent by an attempt the hourly budget refuses: it stays, and the
    window is re-armed once a flip is allowed again (here: the agent restarted with a larger
    budget, as an hour passing would allow)."""
    fake = lab.fake("--channel", "ch1:connected")
    good = lab.settings_bytes()
    agent = lab.daemon("--down-minutes", "0.02", "--max-episodes-per-hour", "1")
    lab.set_account(2)
    lab.wait_log("reconnected (account 2", 30)       # the budget is spent
    lab.settings_path.write_bytes(CUT_OFF)
    lab.set_account(1)
    lab.wait_log("account 1 (trigger: switch)", 15)
    wait_until(lambda: state(lab).get("blocked", {}).get("cause") == "settings", 25, "the block remembered")
    lab.settings_path.write_bytes(good)                # the owner repairs the file
    lab.wait_log("(trigger: repaired)", 15)
    lab.wait_log("episode budget reached", 15)
    time.sleep(1)
    assert state(lab).get("blocked", {}).get("account") == "1"     # kept, not spent
    agent.send_signal(signal.SIGTERM)
    agent.wait(timeout=15)

    lab.daemon("--down-minutes", "0.02", "--max-episodes-per-hour", "2")

    lab.wait_log("reconnected (account 1", 30)
    assert fake.toggles() == ["ch1 on", "ch1 on"]
    assert "blocked" not in state(lab)


def test_a_repaired_episode_with_nothing_left_down_spends_the_memory(lab):
    """The memory is kept across a `repaired` attempt that is blocked again, so it must be
    spent by one that ends otherwise: here the window was closed before the repair, the
    `repaired` episode finds nothing to re-arm, writes nothing, and is not started again."""
    fake = lab.fake("--channel", "ch1:connected")
    good = lab.settings_bytes()
    lab.daemon("--down-minutes", "0.02")
    lab.settings_path.write_bytes(CUT_OFF)
    lab.set_account(2)
    lab.wait_log(": blocked", 25)
    fake.control("exit")                                 # the owner closes VS Code
    fake.proc.wait(timeout=15)

    lab.settings_path.write_bytes(good)

    lab.wait_log("(trigger: repaired)", 15)
    lab.wait_log("nothing-to-do", 15)
    time.sleep(3)                                        # ten ticks: no second attempt
    assert repaired_episodes(lab) == 1
    assert "blocked" not in state(lab)
    assert lab.settings_bytes() == good


# --- R6b: the passive drill against this machine's write-back ----------------------------------------------------

def held_passive_drill(lab, write_back: bool) -> tuple:
    """The passive drill, its poll held across cswap's switch 1 -> 2, the window's stop and
    (write_back) the window's CLI writing account 1 back: what a poll that lands 2 s after the
    switch sees."""
    fake = ready_world(lab)
    drill, out = start_drill(lab, "--wait-hours", "0.02", "--poll", "2")
    wait_until(lambda: "D-passive" in out.read_text(), 30, "the passive drill to wait")
    time.sleep(0.5)
    os.kill(drill.pid, signal.SIGSTOP)
    try:
        lab.set_account(2)
        wait_until(lambda: "signed-in claude.ai account" in fake.text(), 10, "the window's stop")
        {True: lambda: written_back(lab, fake, 1), False: lambda: time.sleep(0.5)}[write_back]()
        time.sleep(1)
    finally:
        os.kill(drill.pid, signal.SIGCONT)
    drill.wait(timeout=120)
    return fake, drill, out


def test_the_passive_drill_passes_a_switch_it_first_sees_after_the_write_back(lab):
    """~/.claude.json is evidence in the passive drill, not a check: on this machine the
    window's CLI writes the old account back ~2 s after cswap's switch, before a 2 s poll may
    first look. The switch is dated by cswap's own stamp, so switch_to_stop is cswap's."""
    fake, drill, out = held_passive_drill(lab, write_back=True)

    rep = report(lab)
    c = checks_of(rep)
    assert rep["verdict"] == "pass" and drill.returncode == 0, out.read_text()
    assert "claude_json" not in c
    assert any("~/.claude.json" in e for e in stage(rep, "D-passive")["evidence"])
    assert c["sequence_active"] and c["bridges_stopped"] and c["episode"] and c["windows_up"]
    assert rep["timings"]["switch_to_stop_s_account_2"] >= 0, rep["timings"]


def test_the_passive_drill_with_no_write_back_passes_too(lab):
    fake, drill, out = held_passive_drill(lab, write_back=False)

    rep = report(lab)
    assert rep["verdict"] == "pass" and drill.returncode == 0, out.read_text()
    assert rep["timings"]["switch_to_stop_s_account_2"] >= 0, rep["timings"]


# --- R6c: a switch after which the CLI logs nothing it can read ---------------------------------------------------

def test_a_switch_the_cli_does_not_log_names_both_readings_and_the_toggle_remedy(lab, hc):
    """The switch back to the account the window's CLI wrote back: the CLI logs no stop (here:
    the fake keyed on the file, which does not move). Either its log lines changed or Remote
    Control survived the switch on the other account's login; every text says both, with the
    owner's remedy for the second (the toggle), not only 'update rc_signals.py'."""
    fake = lab.fake("--channel", "ch1:connected")
    lab.daemon("--confirm-account-seconds", "1", "--healthcheck-url", hc.url, "--down-minutes", "0.05")
    lab.set_account(2)
    lab.wait_log("reconnected (account 2", 30)
    written_back(lab, fake, 1)
    lab.wait_log("~/.claude.json shows another account", 15)

    lab.set_account(1)

    lab.wait_log("stopped nothing this agent can read", 25)
    lab.wait_log("not-reconnected", 40)
    wait_until(lambda: window_rc(lab) == ["unknown"], 15, "the window reported unknown")
    wait_until(lambda: any("state unknown" in body for _, _, body in hc.fails()), 20, "the /fail page")
    alerts = lab.alerts()
    assert any("may have changed" in a and "survived the switch" in a and TOGGLE in a for a in alerts), alerts
    assert any("did not come back" in a and "its log cannot be read" in a and TOGGLE in a for a in alerts), alerts
    page = [body for _, _, body in hc.fails() if "state unknown" in body][-1]
    assert "may have changed" in page and TOGGLE in page, page
    out = check(lab)
    assert out.returncode == 1 and TOGGLE in out.stdout, out.stdout + out.stderr
