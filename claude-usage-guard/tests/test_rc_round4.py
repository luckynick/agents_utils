"""Verification round 4's findings, as regressions (fix round 5).

The test verifier's realism findings (run folder 20261010_rc_reconnect,
verify_tests_r4.md: V4-1 a ~/.claude.json that keeps an old account after a real
switch, V4-2 a stop delivered to the drill's whole process group) and its three
coverage gaps (scratch_verify_tests_r4/test_r4_probes.py, adopted), and the
robustness refuter's probes (scratch_refute_r4/refute_r4_tests.py: R4a, R4c,
R4d, R4e, R4f) with their expectations turned to the fixed behaviour. Same
scratch world as test_rc_round2.py / test_rc_round3.py: HOME, the guard dir and
the cswap dir under tmp_path; cswap, launchctl and osascript are the lab's
recording stubs (the cswap stub takes the current slot from ~/.claude.json, as
the real cswap does, and can pause between its ~/.claude.json and sequence.json
writes); the VS Code window is the fake extension host.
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
from rc_lab import ACCOUNTS, RC_DRILL, RcLab, wait_until, write_json_atomic, write_stub  # noqa: E402
from test_rc_round2 import check, install_agent, installer, window_rc  # noqa: E402


@pytest.fixture
def lab(tmp_path):
    lab = RcLab(tmp_path)
    yield lab
    lab.close()


def drill_cmd(lab, *args: str) -> list:
    return [sys.executable, str(RC_DRILL), "--out-dir", str(lab.root / "drill"), "--home", str(lab.home),
            "--vscode-logs", str(lab.logs), "--cswap-bin", str(lab.cswap_stub), "--launchctl", str(lab.launchctl),
            *lab.named(), "--skip-tests", "--poll", "0.2", "--outcome-timeout", "25", "--hold-seconds", "1",
            "--idle-minutes", "0", "--quiet-minutes", "0", "--extension-quiet-seconds", "0", *args]


def start_drill(lab, *args: str, own_group: bool = False, **env) -> tuple:
    out = lab.root / f"drill_stdout_{len(lab.procs)}.txt"
    f = open(out, "w")
    proc = subprocess.Popen(drill_cmd(lab, *args), stdout=f, stderr=subprocess.STDOUT, text=True,
                            env=lab.env(**env), start_new_session=own_group)
    lab.procs.append(proc)
    return proc, out


def report(lab, name: str = "drill") -> dict:
    return json.loads((lab.root / name / "drill_report.json").read_text())


def checks_of(rep: dict) -> dict:
    return {c["name"]: c["ok"] for s in rep["stages"] for c in s["checks"]}


def details_of(rep: dict) -> dict:
    return {c["name"]: c["detail"] for s in rep["stages"] for c in s["checks"]}


def switch_calls(lab) -> list:
    return [c for c in lab.stub_calls() if c.startswith("switch")]


def seq_account(lab) -> int:
    """cswap's sequence.json."""
    return json.loads((lab.cswap / "sequence.json").read_text())["activeAccountNumber"]


def claude_json_account(lab) -> str:
    """~/.claude.json's oauthAccount.accountUuid (what the CLIs and cswap's own switch follow)."""
    return (json.loads((lab.home / ".claude.json").read_text()).get("oauthAccount") or {}).get("accountUuid") or ""


def half_switched(lab) -> bool:
    return claude_json_account(lab) == ACCOUNTS[2]["uuid"] and seq_account(lab) == 1


def shown(lab) -> str:
    return " ".join(lab.stub_calls("osascript.log"))


def ready_world(lab, *fake_args: str):
    """Both accounts far from their limits, cswap auto quiet for an hour, the owner away,
    the reconnect agent installed (stub launchctl) and running."""
    lab.set_usage(20, 30)
    lab.set_last_auto_switch(3600)
    fake = lab.fake("--channel", "ch1:connected", "--registry-status", "idle", "--registry-idle-hours", "1",
                    *fake_args)
    install_agent(lab)
    lab.daemon()
    return fake


def stale_identity(lab, n: int) -> None:
    """What a long-lived Claude Code process does on this machine (verify_tests_r4 V4-1):
    writes its in-memory oauthAccount back into ~/.claude.json; cswap's sequence.json and
    the login (the CLIs log no account change) stay as they are."""
    cj = lab.home / ".claude.json"
    doc = json.loads(cj.read_text())
    doc["oauthAccount"] = {"accountUuid": ACCOUNTS[n]["uuid"], "organizationUuid": ACCOUNTS[n]["org"],
                           "emailAddress": ACCOUNTS[n]["email"]}
    write_json_atomic(cj, doc)


# --- V4-1: ~/.claude.json keeps an old account after a real switch -------------------------------------------

def test_an_agent_started_while_claude_json_shows_an_old_account_acts_on_cswaps_and_catches_up(lab):
    """This machine on 10-13: cswap switched 1 -> 2, the window's bridge was stopped by it, and
    ~/.claude.json carries account 1 again (written back). An agent started now (install
    step 2, a launchd restart, a reboot) takes the account from cswap, re-arms the window
    the switch left down, and treats the disagreement as a note, not a problem: the
    self-test and --check pass (install step 3)."""
    lab.set_sequence_only(2)                                       # cswap: account 2; ~/.claude.json: account 1
    fake = lab.fake("--channel", "ch1:connected", "--history-failed-account")   # stopped by the switch
    lab.daemon("--down-minutes", "0.02")

    lab.wait_log("reconnected (account 2", 30)
    assert "trigger: catch-up" in lab.log()
    assert fake.toggles() == ["ch1 on"]
    wait_until(lambda: window_rc(lab) == ["up"], 15, "the window up")
    time.sleep(1)
    st = lab.status()
    assert st["active_account"] == "2"
    assert st["identity_agrees"] is False
    assert st["problems"] == []
    assert lab.alerts() == []
    assert "~/.claude.json shows another account" in lab.log()
    selftest = lab.run("--self-test", timeout=30)
    assert selftest.returncode == 0, selftest.stdout + selftest.stderr
    assert "does NOT agree" in selftest.stdout
    out = check(lab)
    assert out.returncode == 0, out.stdout + out.stderr


def test_a_running_agent_whose_claude_json_is_written_back_stays_quiet_and_keeps_its_account(lab):
    """The same write-back while the agent runs: a note in the log, no alert, no problem, no
    episode (the CLIs logged no account change)."""
    fake = lab.fake("--channel", "ch1:connected")
    lab.daemon("--confirm-account-seconds", "1")
    lab.set_account(2)
    lab.wait_log("reconnected (account 2", 30)
    fake.control("keep-login")
    wait_until(lambda: not (fake.state / "keep-login").exists(), 10, "the fake to read keep-login")

    stale_identity(lab, 1)
    lab.wait_log("~/.claude.json shows another account", 15)
    time.sleep(2.5)

    st = lab.status()
    assert st["active_account"] == "2" and st["identity_agrees"] is False
    assert st["problems"] == []
    assert lab.alerts() == []
    assert fake.toggles() == ["ch1 on"]


def test_the_flip_drill_preflight_notes_a_disagreeing_claude_json_and_goes_on(lab):
    """The drill's preflight no longer refuses on the disagreement (the agent acts on
    cswap's account): with the one window up, the flip drill ends 'no channel the flip
    could turn on', not 'preflight: identity'. The machine as on 10-13: a real switch
    (the bridge stopped and was re-armed), then the window's CLI wrote the old account back."""
    fake = ready_world(lab)
    lab.set_account(2)
    lab.wait_log("reconnected (account 2", 30)
    fake.control("keep-login")
    wait_until(lambda: not (fake.state / "keep-login").exists(), 10, "the fake to read keep-login")
    stale_identity(lab, 1)
    lab.wait_log("~/.claude.json shows another account", 15)

    drill, out = start_drill(lab, "--mode", "flip")
    drill.wait(timeout=90)

    rep = report(lab)
    assert drill.returncode == 2, out.read_text()
    assert "no channel the flip could turn on" in rep["reason"], rep["reason"]
    assert rep["stages"][0]["result"] == "pass"
    assert any("does not agree" in e for e in rep["stages"][0]["evidence"])


# --- V4-2 / R4a: a stop that reaches the drill's whole process group ---------------------------------------

@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGHUP, signal.SIGINT])
def test_a_stop_to_the_drills_process_group_between_cswaps_writes_lets_cswap_finish_and_switches_back(lab, signum):
    """A closed terminal (SIGHUP), Ctrl-C (SIGINT) or a group kill (SIGTERM) reach every process
    of the drill's group. cswap runs in its own session, so it finishes its switch; the
    drill then switches back at once and says so."""
    ready_world(lab)
    drill, out = start_drill(lab, "--live", "--hold-seconds", "5", own_group=True, RC_STUB_SLOW="4",
                             RC_STUB_SLOW_ON="1")
    wait_until(lambda: half_switched(lab), 90, "cswap between its ~/.claude.json write and its sequence.json write")

    os.killpg(drill.pid, signum)
    drill.wait(timeout=60)

    assert drill.returncode == 2, out.read_text()
    rep = report(lab)
    assert rep["verdict"] == "killed" and "switched back" in rep["reason"], rep["reason"]
    assert switch_calls(lab) == ["switch 2 --json", "switch 1 --json"]
    log = (lab.cswap / "claude-swap.log").read_text()
    assert log.count("Switched from account 1 to 2") == 1          # the switch under way finished, not cut in half
    assert log.count("Switched from account 2 to 1") == 1
    assert checks_of(rep)["two_switch_lines"] is True               # the drill knows the finished switch was its own
    assert seq_account(lab) == 1 and claude_json_account(lab) == ACCOUNTS[1]["uuid"]
    assert f"stopped by {signal.Signals(signum).name}" in shown(lab)


def test_a_cswap_cut_short_between_its_writes_is_switched_back_and_fails_the_drill(lab):
    """A cswap killed on its own (a tree kill that reaches it) after ~/.claude.json and before
    sequence.json: the machine is half-switched. The drill counts the switch as made (the
    identity moved), switches back (cswap's own repair: it reads the current slot from
    ~/.claude.json) and fails loudly."""
    ready_world(lab)
    drill, out = start_drill(lab, "--live", RC_STUB_SLOW="30", RC_STUB_SLOW_ON="1")
    wait_until(lambda: half_switched(lab), 90, "cswap between its two writes")

    os.kill(int((lab.stubs / "cswap.pid").read_text()), signal.SIGKILL)
    drill.wait(timeout=90)

    assert drill.returncode == 1, out.read_text()
    rep = report(lab)
    assert rep["verdict"] == "fail", rep
    assert "half-switched" in details_of(rep)["switched"]
    assert checks_of(rep)["switched_back"] is True
    assert switch_calls(lab) == ["switch 2 --json", "switch 1 --json"]
    assert seq_account(lab) == 1 and claude_json_account(lab) == ACCOUNTS[1]["uuid"]


def test_a_drill_stopped_before_any_switch_tells_the_owner(lab):
    """The Killed path notifies too: a stopped drill is never silent."""
    lab.fake("--channel", "ch1:connected")
    install_agent(lab)
    lab.daemon()
    drill, out = start_drill(lab, "--wait-hours", "1")
    wait_until(lambda: "D-passive" in out.read_text(), 30, "the passive drill to wait")

    drill.send_signal(signal.SIGHUP)
    drill.wait(timeout=20)

    assert drill.returncode == 2, out.read_text()
    assert "stopped by SIGHUP: no switch had been made" in shown(lab)
    assert switch_calls(lab) == []


# --- R4c: someone else switches back during the drill's hold ------------------------------------------------

def test_a_switch_back_by_someone_else_during_the_hold_is_named_not_alarmed_as_a_failed_switch_back(lab):
    """The live guard, cswap auto or the owner switches back to the original account during
    the hold: the drill's own switch back is 'already-active'. The owner is back on account
    1, so no 'FAILED' alarm; the drill fails on the stranger's switch and names it."""
    ready_world(lab)
    drill, out = start_drill(lab, "--live", "--hold-seconds", "12")
    wait_until(lambda: "windows_up" in out.read_text(), 90, "the drill's checks after its switch")
    assert seq_account(lab) == 2

    stranger = subprocess.run([str(lab.cswap_stub), "switch", "1", "--json"], capture_output=True, text=True,
                              timeout=30, env=lab.env())
    assert json.loads(stranger.stdout)["switched"] is True
    drill.wait(timeout=90)

    assert drill.returncode == 1, out.read_text()
    rep = report(lab)
    c, d = checks_of(rep), details_of(rep)
    assert c["switched_back"] is True
    assert "someone else" in d["switched_back"]
    assert c["two_switch_lines"] is False and "someone else" in d["two_switch_lines"]
    assert "FAILED" not in shown(lab)
    assert "back on account 1" in shown(lab)
    assert seq_account(lab) == 1 and claude_json_account(lab) == ACCOUNTS[1]["uuid"]


def test_the_drill_waits_out_the_guards_own_switch_cooldown(lab):
    """The live never-idle guard switches with `cswap switch N` and writes no lastSwitchAt:
    its own switch_state.json is what the cooldown gate must read too."""
    ready_world(lab)
    write_json_atomic(lab.guard / "switch_state.json", {"at": time.time() - 20, "last_switched_at": time.time() - 20,
                                                        "result": "switched", "from": "2", "to": "1"})

    drill, out = start_drill(lab, "--live", "--wait-hours", "0.0008")
    drill.wait(timeout=60)

    assert drill.returncode == 2, out.read_text()
    assert "cooldown" in report(lab)["reason"] and "guard" in report(lab)["reason"]
    assert switch_calls(lab) == []


# --- R4d: two live drills at once ---------------------------------------------------------------------------

def test_a_second_live_drill_is_refused_while_one_runs(lab):
    ready_world(lab)
    a, out_a = start_drill(lab, "--live", "--hold-seconds", "8", "--out-dir", str(lab.root / "drill_a"))
    wait_until(lambda: "windows_up" in out_a.read_text(), 90, "drill A's checks after its switch")

    b, out_b = start_drill(lab, "--live", "--hold-seconds", "1", "--out-dir", str(lab.root / "drill_b"))
    b.wait(timeout=60)
    a.wait(timeout=120)

    assert b.returncode == 2, out_b.read_text()
    assert "another live drill" in report(lab, "drill_b")["reason"]
    assert a.returncode == 0 and report(lab, "drill_a")["verdict"] == "pass", out_a.read_text()
    assert switch_calls(lab) == ["switch 2 --json", "switch 1 --json"]
    assert seq_account(lab) == 1 and claude_json_account(lab) == ACCOUNTS[1]["uuid"]


# --- R4e: --uninstall keeps the consent ---------------------------------------------------------------------

def test_uninstall_and_a_later_install_say_that_the_consent_is_still_in_force(lab):
    out = installer(lab, "--install", "--no-healthcheck", "--allow-settings-edit")
    assert out.returncode == 0, out.stdout + out.stderr

    gone = installer(lab, "--uninstall")
    assert gone.returncode == 0 and lab.loaded_agents() == {}, gone.stdout + gone.stderr
    again = installer(lab, "--install", "--no-healthcheck")

    assert (lab.guard / "rc_reconnect.consent").exists()
    assert "consent stays" in gone.stdout and "--revoke-consent" in gone.stdout
    assert again.returncode == 0, again.stdout + again.stderr
    assert "consent in force since" in again.stdout and "--revoke-consent" in again.stdout


# --- R4f: an identity change with no cswap switch -----------------------------------------------------------

def test_an_account_change_the_clis_log_without_a_cswap_switch_is_a_problem_until_they_agree(lab):
    """~/.claude.json moves to account 2 and the CLIs stop their bridges, but cswap still says 1
    (a cswap switch cut short, a /login by hand). The window is re-armed under the account
    the login moved to (not cswap's stale number), and the disagreement is a problem
    (alerted, in the status, not 'confirmed') until a cswap switch makes them agree again."""
    fake = lab.fake("--channel", "ch1:connected")
    lab.daemon("--confirm-account-seconds", "1")
    stale_identity(lab, 2)                                   # here the fake follows it: its bridge stops

    lab.wait_log("account 2 (trigger: witness)", 25)
    lab.wait_log("reconnected (account 2", 30)
    wait_until(lambda: any("no cswap switch" in p for p in lab.status().get("problems", [])), 15,
               "the disagreement as a problem")
    st = lab.status()
    assert st["confirmed"] is False and st["identity_agrees"] is False
    assert any("no cswap switch" in a for a in lab.alerts())
    assert fake.toggles() == ["ch1 on"]

    lab.set_sequence_only(2)                                 # cswap now agrees
    wait_until(lambda: lab.status().get("identity_agrees") is True, 20, "the two to agree")
    wait_until(lambda: not any("no cswap switch" in p for p in lab.status().get("problems", [])), 15,
               "the problem to clear")
    lab.wait_log("nothing-to-do", 20)                        # the bridge already runs on account 2: no flip
    assert fake.toggles() == ["ch1 on"]
    assert not any("may have changed" in a for a in lab.alerts())


# --- verify_tests_r4 coverage gaps (adopted from scratch_verify_tests_r4/test_r4_probes.py) -------------------

WRAP = r'''
import os, sys, time
from pathlib import Path
stub = Path(os.environ["RC_STUB_DIR"])
args = sys.argv[1:]
if args[:1] == ["switch"]:
    counter = stub / "wrap.count"
    n = int(counter.read_text()) + 1 if counter.exists() else 1
    counter.write_text(str(n))
    if str(n) in os.environ.get("RC_SLOW_ON", "").split(","):
        open(stub / "wrap.log", "a").write(f"sleeping {n}\n")
        time.sleep(4)
os.execv(sys.executable, [sys.executable, os.environ["RC_REAL_CSWAP"], *args])
'''


def slow_drill(lab, *args: str, slow_on: str) -> tuple:
    """The drill with a cswap that is slow (4 s) before the switch call named by slow_on."""
    wrapper = write_stub(lab.stubs / "cswap_slow", WRAP)
    cmd = drill_cmd(lab, *args)
    cmd[cmd.index("--cswap-bin") + 1] = str(wrapper)
    out = lab.root / "drill_stdout.txt"
    proc = subprocess.Popen(cmd, stdout=open(out, "w"), stderr=subprocess.STDOUT, text=True,
                            env=lab.env(RC_REAL_CSWAP=str(lab.cswap_stub), RC_SLOW_ON=slow_on))
    lab.procs.append(proc)
    return proc, out


def wrap_log(lab) -> str:
    p = lab.stubs / "wrap.log"
    return p.read_text() if p.exists() else ""


@pytest.mark.parametrize("slow_on", ["1", "2"])
def test_sigterm_to_the_drill_during_a_cswap_switch_lets_it_finish_then_the_drill_is_back(lab, slow_on):
    """slow_on 1: SIGTERM during the drill's switch; 2: during its switch back. Either way the
    cswap call under way finishes and the drill ends back on account 1."""
    ready_world(lab)
    drill, out = slow_drill(lab, "--live", "--hold-seconds", "40", slow_on=slow_on)
    wait_until(lambda: f"sleeping {slow_on}" in wrap_log(lab), 120, "the drill's slow cswap call")

    drill.send_signal(signal.SIGTERM)
    drill.wait(timeout=60)

    assert drill.returncode == 2, out.read_text()
    assert switch_calls(lab) == ["switch 2 --json", "switch 1 --json"]
    assert seq_account(lab) == 1
    assert report(lab)["verdict"] == "killed"
    assert checks_of(report(lab))["switched_back"] is True


def test_consent_given_while_the_agent_was_down_re_arms_at_its_next_start(lab):
    fake = lab.fake("--channel", "ch1:connected")
    first = lab.daemon("--settle-seconds", "1", "--down-minutes", "0.02", consent=False)
    lab.set_account(2)
    lab.wait_log("no-consent", 25)
    time.sleep(1)
    first.send_signal(signal.SIGTERM)
    first.wait(timeout=15)
    assert fake.toggles() == []

    lab.give_consent()
    lab.daemon("--settle-seconds", "1", "--down-minutes", "0.02")

    lab.wait_log("reconnected (account 2", 30)
    assert "trigger: consent" in lab.log()
    assert fake.toggles() == ["ch1 on"]


def test_consent_after_the_owner_clicked_the_window_back_writes_nothing(lab):
    fake = lab.fake("--channel", "ch1:connected")
    lab.daemon("--settle-seconds", "1", "--down-minutes", "0.02", consent=False)
    lab.set_account(2)
    lab.wait_log("no-consent", 25)
    fake.control("click-on-ch1")
    wait_until(lambda: window_rc(lab) == ["up"], 20, "the owner's click to bring the window up")
    before = lab.settings_bytes()

    lab.give_consent()
    lab.wait_log("trigger: consent", 15)
    lab.wait_log("nothing-to-do", 15)
    time.sleep(2)

    assert fake.flips() == []
    assert lab.settings_bytes() == before


def test_a_flip_request_dated_in_the_future_is_not_flipped(lab):
    fake = lab.fake("--channel", "ch1:disconnected")
    write_json_atomic(lab.guard / "rc_flip.request", {"id": "0a1b2c3e", "reason": "drill",
                                                       "requested_at": time.time() + 3600})
    lab.daemon()

    time.sleep(4)
    assert fake.flips() == []
    assert "dated in the future" in lab.log()          # verify_tests_r5 N-2: not "too old"
