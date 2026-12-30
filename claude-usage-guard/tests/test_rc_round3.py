"""Verification round 3's findings, as regressions (fix round 4).

The robustness refuter's probes (run folder 20261010_rc_reconnect,
scratch_refute_r3/refute_r3_tests.py: R3a-R3e) with their expectations turned
to the fixed behaviour, the test verifier's coverage gaps (verify_tests_r3.md:
the self-test's unregistered-window branch, the tick's own rate under a
persistent error) and two of the refuter's residuals (a stale flip request, the
consent sentence). Same scratch world as test_rc_round2.py: HOME, the guard dir
and the cswap dir under tmp_path; cswap, launchctl, osascript and
healthchecks.io are the lab's recording stubs; the VS Code window is the fake
extension host or a window log the test writes line by line in the real
formats.
"""
from __future__ import annotations

import json
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from rc_lab import INSTALLER, KEY, RC_DRILL, SETTINGS, RcLab, canonical, wait_until, write_json_atomic  # noqa: E402
from test_rc_round2 import KeyWatch, install_agent, live_process, stop_lines, up_window_log, window_rc  # noqa: E402


@pytest.fixture
def lab(tmp_path):
    lab = RcLab(tmp_path)
    yield lab
    lab.close()


def without_key(doc: dict) -> dict:
    return {k: v for k, v in doc.items() if k != KEY}


def installer(lab, *args: str, env: dict) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, str(INSTALLER), *args], capture_output=True, text=True, timeout=60,
                          env=env)


def named(lab) -> list:
    """The lab's dirs, named as a non-default dir must be."""
    return ["--guard-dir", str(lab.guard), "--cswap-dir", str(lab.cswap)]


def clean_shell(lab) -> dict:
    """A shell with no guard or cswap dir override: the installer's defaults (under the scratch HOME)."""
    env = lab.env()
    env.pop("CLAUDE_USAGE_GUARD_DIR")
    env.pop("CLAUDE_USAGE_GUARD_CSWAP_DIR")
    return env


def drill_cmd(lab, *args: str) -> list:
    return [sys.executable, str(RC_DRILL), "--out-dir", str(lab.root / "drill"), "--home", str(lab.home),
            "--vscode-logs", str(lab.logs), "--cswap-bin", str(lab.cswap_stub), "--launchctl", str(lab.launchctl),
            *lab.named(), "--skip-tests", "--poll", "0.2", "--outcome-timeout", "25", "--hold-seconds", "1",
            "--idle-minutes", "0", "--quiet-minutes", "0", "--extension-quiet-seconds", "0", *args]


def start_drill(lab, *args: str) -> tuple:
    out = lab.root / "drill_stdout.txt"
    f = open(out, "w")
    proc = subprocess.Popen(drill_cmd(lab, *args), stdout=f, stderr=subprocess.STDOUT, text=True, env=lab.env())
    lab.procs.append(proc)
    return proc, out


def report(lab) -> dict:
    return json.loads((lab.root / "drill" / "drill_report.json").read_text())


def checks(lab) -> dict:
    return {c["name"]: c["ok"] for s in report(lab)["stages"] for c in s["checks"]}


def switch_calls(lab) -> list:
    return [c for c in lab.stub_calls() if c.startswith("switch")]


def active_account(lab) -> int:
    return json.loads((lab.cswap / "sequence.json").read_text())["activeAccountNumber"]


def ready_world(lab):
    lab.set_usage(20, 30)
    lab.set_last_auto_switch(3600)
    fake = lab.fake("--channel", "ch1:connected", "--registry-status", "idle", "--registry-idle-hours", "1")
    install_agent(lab)
    lab.daemon()
    return fake


# --- R3b: the live drill stopped between its switch and its switch back -------------------------------------

def test_a_live_drill_stopped_by_sigterm_during_its_hold_switches_back_and_says_so(lab):
    """A stopped background task, an ended session, launchd: SIGTERM between the drill's
    switch and its switch back. The drill switches back at once (no proof wait), writes
    its report with verdict 'killed', and tells the owner on the Mac."""
    ready_world(lab)
    drill, out = start_drill(lab, "--live", "--hold-seconds", "40")
    wait_until(lambda: switch_calls(lab) == ["switch 2 --json"], 90, "the drill's switch")
    lab.wait_log("reconnected (account 2", 40)
    time.sleep(3)
    assert drill.poll() is None, out.read_text()

    drill.send_signal(signal.SIGTERM)
    drill.wait(timeout=30)

    assert drill.returncode == 2, out.read_text()
    assert switch_calls(lab) == ["switch 2 --json", "switch 1 --json"]
    assert active_account(lab) == 1
    assert report(lab)["verdict"] == "killed"
    assert "SIGTERM" in report(lab)["reason"]
    assert checks(lab)["switched_back"] is True
    shown = " ".join(lab.stub_calls("osascript.log"))
    assert "stopped by SIGTERM" in shown
    assert "back on account 1" in shown


def test_a_drill_stopped_by_sighup_before_any_switch_reports_it_and_switches_nothing(lab):
    """A closed terminal while the passive drill waits: a report naming the signal, no switch."""
    lab.fake("--channel", "ch1:connected")
    install_agent(lab)
    lab.daemon()
    drill, out = start_drill(lab, "--wait-hours", "1")
    wait_until(lambda: "D-passive" in out.read_text(), 30, "the passive drill to wait")

    drill.send_signal(signal.SIGHUP)
    drill.wait(timeout=20)

    assert drill.returncode == 2, out.read_text()
    assert report(lab)["verdict"] == "killed"
    assert "SIGHUP" in report(lab)["reason"]
    assert switch_calls(lab) == []


# --- R3a: consent withdrawn inside the proof window ------------------------------------------------

def test_consent_withdrawn_inside_the_proof_window_stops_the_end_of_proof_write(lab):
    """The flip ran with consent; inside the confirm window the owner withdraws consent and
    takes the key out by hand. Nothing writes it back: not the tick, not the end of the
    proof window."""
    fake = lab.fake("--channel", "ch1:connected")
    lab.daemon("--settle-seconds", "1", "--confirm-seconds", "6")

    lab.set_account(2)
    lab.wait_log("flip 1: verified", 30)
    out = installer(lab, "--revoke-consent", *named(lab), env=lab.env())
    assert "consent withdrawn" in out.stdout, out.stdout + out.stderr
    write_json_atomic(lab.settings_path, without_key(SETTINGS))

    lab.wait_log("reconnected (account 2", 30)
    time.sleep(1)
    assert KEY not in lab.settings_doc()
    assert "end of the proof window: remoteControlAtStartup was missing" not in lab.log()
    assert lab.status()["consent"] is False
    assert fake.toggles() == ["ch1 on"]


# --- R3c: an unregistered window (R2i) whose project turns Remote Control off -------------------------------

def test_an_unregistered_window_whose_project_turns_remote_control_off_is_not_flipped(lab):
    """No registry entry maps the window (R2i); its spawn line names a project whose
    .claude/settings.json sets the key false: a flip would turn Remote Control OFF
    there, so the switch is alerted and nothing is written."""
    cwd = lab.root / "project1"
    (cwd / ".claude").mkdir(parents=True)
    (cwd / ".claude" / "settings.json").write_text('{\n  "remoteControlAtStartup": false\n}\n')
    pid = live_process(lab).pid
    log = up_window_log(lab, "optchan01", pid, "cse_01OptAaaaBbbbCccc")
    before = lab.settings_bytes()
    kw = KeyWatch(lab.settings_path)
    lab.daemon("--settle-seconds", "1", "--down-minutes", "0.01")
    wait_until(lambda: lab.status().get("unregistered_windows"), 15, "the unregistered window in the status")

    lab.set_account(2)
    stop_lines(log, "cse_01OptAaaaBbbbCccc")

    lab.wait_log("turns Remote Control off", 30)
    time.sleep(1)
    assert kw.removed == 0
    assert lab.settings_bytes() == before
    assert "blocked" in lab.log()


# --- R3d: the installer in a shell that still carries a scratch guard dir ------------------------------------

@pytest.mark.parametrize("mode", ["--consent", "--revoke-consent", "--check"])
def test_every_installer_mode_refuses_a_guard_dir_merely_inherited_from_the_shell(lab, mode):
    """The agent's consent lives in the default dir; a mode acting on a dir a test or drill
    left in the shell would report on, or change, the wrong one ('no consent was recorded'
    while the agent keeps writing). Refused, naming the variable; nothing changed."""
    given = installer(lab, "--consent", env=clean_shell(lab))
    real = lab.home / ".claude" / "usage-guard" / "rc_reconnect.consent"
    assert given.returncode == 0 and real.exists(), given.stdout + given.stderr
    scratch_before = sorted(p.name for p in lab.guard.iterdir())

    out = installer(lab, mode, "--launchctl", str(lab.launchctl), env=lab.env())

    assert out.returncode == 2, out.stdout + out.stderr
    assert "CLAUDE_USAGE_GUARD_DIR" in out.stderr
    assert real.exists()
    assert sorted(p.name for p in lab.guard.iterdir()) == scratch_before


def test_revoke_consent_with_the_dir_named_again_acts_on_that_dir(lab):
    lab.give_consent()

    out = installer(lab, "--revoke-consent", *named(lab), env=lab.env())

    assert out.returncode == 0, out.stdout + out.stderr
    assert "consent withdrawn" in out.stdout
    assert not (lab.guard / "rc_reconnect.consent").exists()


# --- R3e: consent given after a switch the agent could not act on ---------------------------------------------

def test_consent_given_after_a_no_consent_switch_re_arms_the_window_that_switch_left_down(lab):
    """Observe-only mode: a switch ends 'no-consent' and the window stays down. The owner's
    consent arrives: the agent re-arms that window once (trigger 'consent') and proves it."""
    fake = lab.fake("--channel", "ch1:connected")
    lab.daemon("--settle-seconds", "1", "--down-minutes", "0.02", consent=False)
    lab.set_account(2)
    lab.wait_log("no-consent", 25)
    assert fake.toggles() == []

    lab.give_consent()

    lab.wait_log("reconnected (account 2", 30)
    assert "trigger: consent" in lab.log()
    assert fake.toggles() == ["ch1 on"]
    wait_until(lambda: window_rc(lab) == ["up"], 15, "the window up")


def test_consent_given_with_nothing_left_down_writes_nothing(lab):
    fake = lab.fake("--channel", "ch1:connected")
    before = lab.settings_bytes()
    lab.daemon(consent=False)
    wait_until(lambda: window_rc(lab) == ["up"], 15, "the window up")

    lab.give_consent()
    wait_until(lambda: lab.status().get("consent") is True, 10, "the status to show consent")
    time.sleep(3)

    assert fake.flips() == []
    assert lab.settings_bytes() == before


# --- verify_tests_r3 gap 1: --self-test and an unregistered window ---------------------------------------------

def test_self_test_names_an_unregistered_window_and_fails(lab):
    pid = live_process(lab).pid
    up_window_log(lab, "selfchan1", pid, "cse_01SelfAaaaBbbbCccc")   # no registry entry at all

    out = lab.run("--self-test", timeout=30)

    assert out.returncode == 1, out.stdout + out.stderr
    assert "registry" in out.stdout


# --- verify_tests_r3 gap 2: a tick that raises still runs at the tick rate ------------------------------------

class KeyRemover(threading.Thread):
    """A tool that keeps taking the key out of settings.json (every 0.15 s)."""

    def __init__(self, path: Path):
        super().__init__(daemon=True)
        self.path = path
        self.stopping = False
        self.start()

    def run(self) -> None:
        data = canonical(without_key(SETTINGS))
        while not self.stopping:
            tmp = self.path.with_name(".settings.remover")
            tmp.write_bytes(data)
            tmp.replace(self.path)
            time.sleep(0.15)


def test_a_tick_that_raises_every_time_still_runs_only_at_the_tick_rate(lab):
    """A deterministic bug late in the tick (rc_agents.json naming a heartbeat file by a
    number) must not turn the tick into a poll-rate loop: its earlier steps (here the
    key's put-back, a write to the owner's file) still happen once per --tick."""
    (lab.guard / "rc_agents.json").write_text(json.dumps({"rc_watcher_heartbeat": 123}))
    lab.daemon("--poll", "0.1", "--tick", "2")
    lab.wait_log("internal error", 15)
    before = lab.log().count("check: remoteControlAtStartup was missing")

    remover = KeyRemover(lab.settings_path)
    time.sleep(3)
    remover.stopping = True
    remover.join(timeout=5)

    put_backs = lab.log().count("check: remoteControlAtStartup was missing") - before
    assert 1 <= put_backs <= 3                     # a poll-rate tick puts it back ~20 times


# --- residuals of verify_refute_r3 --------------------------------------------------------------------------

def test_a_flip_request_older_than_its_requester_waits_is_not_flipped(lab):
    """A drill or --flip-once asked while the agent was down, and gave up long ago: the
    agent that starts later drops the request instead of flipping unasked."""
    fake = lab.fake("--channel", "ch1:disconnected")
    write_json_atomic(lab.guard / "rc_flip.request", {"id": "0a1b2c3d", "reason": "drill",
                                                       "requested_at": time.time() - 3600})
    lab.daemon()

    time.sleep(4)
    assert fake.flips() == []
    assert not (lab.guard / "rc_flip.request").exists()
    assert "too old" in lab.log()


def test_the_consent_sentence_covers_every_write_the_agent_makes(lab):
    """The owner's yes is asked on what the agent does: after a switch, the bounded retries
    after a failed reconnect, the flips asked for by --flip-once and the drill, the window
    a switch left down while there was no consent, and the put-back of a missing key."""
    lab.give_consent()

    text = (lab.guard / "rc_reconnect.consent").read_text()

    assert "after every cswap account switch" in text
    assert "after a failed reconnect" in text
    assert "--flip-once" in text and "drill" in text
    assert "when this consent is given" in text
    assert "whenever it goes missing" in text
