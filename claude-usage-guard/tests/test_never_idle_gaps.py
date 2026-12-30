"""Gaps found when the never-idle build was verified (2026-10-12). Fix-bug protocol: for each
gap at least one test here failed against the build before its fix, for the right reason;
the others pin the edges of the fix.

1. One predicate (critic must-fix 2). With guard switching off (config) or held after a
   fight with the cswap daemon, the gate lets a resume through on cswap's OWN standby
   (allow-standby-launch: cswap switches by itself), but the sentinel kept "waiting for
   cswap to switch" - the session sat idle while the gate would have let it work.
2. Nothing rides on the arm shape. The arm is allowed in every state, paused included; a
   command substitution inside the script or session-dir path ("$(...)/..") still
   resolved to the right path, so the shell would have run it.
3. A sentinel whose session process is gone (VS Code reload, crashed CLI) is not the
   session's sentinel: a re-arm handed its request to it and exited, the old one then
   stopped as orphaned - and the session had no sentinel; the gate counted it as live.
4. The session's own turn dying on a usage limit (no run in flight, no guard refusal:
   the guard's reading said there was room) is a limit event too: the sentinel wakes the
   session when an account has room again.
5. A completed run was judged the instant its record appeared - before the parent's own
   notification turn had written anything - so most completed runs woke the session twice.
6. A run that failed and then ran again (resumed meanwhile) kept its old "failed" reason,
   so its later clean completion still woke the session for the old failure.
7. The outside check (idle_check.py) took any transcript write after a wake-up as proof the
   session worked - but a wake-up turn that died writes its API-error entry too.
8. The sentinel asked for a switch once per target: when `cswap switch` failed (lock
   contention, a locked keychain) it waited in "switching" for good (design P4 (c): retry).
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from never_idle_lab import (
    NI,
    OPUS,
    PACKAGE,
    SENTINEL,
    agent_transcript,
    append_entries,
    arm_command,
    arm_payload,
    assistant_entry,
    cswap_calls,
    cswap_row,
    decide,
    limit_entry,
    make_fake_cswap,
    make_probe_claude,
    output_of,
    payload,
    quiet_session,
    reap,  # noqa: F401 - fixture
    registry_entry,
    run,
    session,
    start_sentinel,
    wait_for,
    write_config,
    write_cswap,
    write_run_record,
)

pytestmark = pytest.mark.usefixtures("reap", "kill_extra")
HOUR = 3600.0
IDLE_CHECK = PACKAGE / "idle_check.py"
_EXTRA: list = []


@pytest.fixture
def kill_extra():
    yield
    for proc in _EXTRA:
        proc.kill()
        proc.wait(timeout=5)
    _EXTRA.clear()


def extra(argv: list) -> subprocess.Popen:
    proc = subprocess.Popen(argv, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    _EXTRA.append(proc)
    return proc


def snapshot(guard: Path, five: float, account: str = "1") -> None:
    guard.mkdir(parents=True, exist_ok=True)
    (guard / "state.json").write_text(json.dumps({
        "captured_at": time.time(), "source": "probe", "cswap_account": account,
        "windows": {"five_hour": {"used_percentage": five, "resets_at": time.time() + 3 * HOUR},
                    "seven_day": {"used_percentage": 30.0, "resets_at": time.time() + 4 * 24 * HOUR}}}))


def guard_with(tmp_path: Path, five: float, rows: dict | None = None, probe_five: float = 5.0,
               cfg_extra: dict | None = None, settings: dict | None = None) -> Path:
    """A scratch guard dir (account 1 active at `five`), a fake cswap and a fake claude whose
    probe reports `probe_five`."""
    guard = tmp_path / "guard"
    cswap_bin, _ = make_fake_cswap(tmp_path, guard / "cswap")
    probe_bin, _ = make_probe_claude(tmp_path, five=probe_five, seven=30.0)
    write_config(guard, dict(NI, cswap_bin=str(cswap_bin), claude_bin=str(probe_bin), **(cfg_extra or {})))
    snapshot(guard, five)
    if rows is not None:
        write_cswap(guard, "1", rows, settings=settings if settings is not None else {"threshold": 90.0})
    return guard


def ended(proc, timeout: float) -> bool:
    return bool(wait_for(lambda: proc.poll() is not None, timeout))


def watching(guard: Path, s: dict) -> bool:
    return bool(wait_for(lambda: registry_entry(guard, s["session_id"]).get("state") == "watching", 10))


def decisions(guard: Path) -> str:
    p = guard / "never_idle.log"
    return p.read_text() if p.exists() else ""


# --- 1. one predicate, guard switching off or held ------------------------------------------

class TestGateAndSentinelAgreeWithGuardSwitchingOff:
    def _failed_run(self, tmp_path: Path) -> dict:
        s = session(tmp_path, live=False)
        write_run_record(Path(s["session_dir"]), s["run_id"], "failed")
        return s

    def test_sentinel_wakes_the_session_when_the_gate_lets_the_resume_through_on_cswaps_standby(self, tmp_path):
        rows = {"1": cswap_row(85.0, 30.0), "2": cswap_row(10.0, 20.0)}      # read now: fresh
        # The allowed resume is claimed as a run in flight until its run writes (verify round 1, F3); no
        # runtime runs it here, so the claim lapses after 1 s and the sentinel judges the resume itself.
        guard = guard_with(tmp_path, 85.0, rows=rows, probe_five=85.0,
                           cfg_extra={"guard_switch": False, "sentinel_required_for": [], "workflow_claim_seconds": 1})
        s = self._failed_run(tmp_path)
        resume = {"scriptPath": "/x.js", "resumeFromRunId": s["run_id"]}
        assert decide(guard, payload(s, "Workflow", resume)) is None
        assert "decision=allow-standby-launch" in decisions(guard)
        proc = start_sentinel(guard, s, "--resume", s["run_id"])
        assert ended(proc, 15) and proc.returncode == 0
        assert "WAKE UP" in output_of(proc)

    def test_at_the_hard_ceiling_both_wait_for_cswaps_own_switch(self, tmp_path):
        rows = {"1": cswap_row(98.0, 30.0), "2": cswap_row(10.0, 20.0)}
        guard = guard_with(tmp_path, 98.0, rows=rows, probe_five=10.0, cfg_extra={"guard_switch": False})
        s = quiet_session(tmp_path)
        proc = start_sentinel(guard, s, "--paused")
        assert decide(guard, payload(s, "Bash")) is not None
        assert not ended(proc, 3)
        seq = json.loads((guard / "cswap" / "sequence.json").read_text())
        (guard / "cswap" / "sequence.json").write_text(json.dumps(dict(seq, activeAccountNumber=2)))
        assert ended(proc, 15) and proc.returncode == 0
        assert cswap_calls(tmp_path / "fake_cswap_bin" / "cswap_calls.jsonl") == []


# --- 2. nothing rides on the arm shape --------------------------------------------------------

class TestNothingRidesOnTheArmShape:
    def _guard(self, tmp_path: Path) -> Path:
        return guard_with(tmp_path, 96.0)                     # paused: the arm is the one way through

    def test_a_command_substitution_in_the_session_dir_is_refused(self, tmp_path):
        guard = self._guard(tmp_path)
        s = quiet_session(tmp_path)
        sneaky = s["session_dir"] + "/$(touch${IFS}smuggled)/.."
        command = f"# usage-guard-sentinel\npython3 {SENTINEL} --session {s['session_id']} --session-dir {sneaky}"
        assert decide(guard, arm_payload(s, command=command)) is not None

    def test_a_command_substitution_in_the_script_path_is_refused(self, tmp_path):
        guard = self._guard(tmp_path)
        s = quiet_session(tmp_path)
        sneaky = f"{SENTINEL.parent}/`id`/../{SENTINEL.name}"
        command = f"# usage-guard-sentinel\npython3 {sneaky} --session {s['session_id']} --session-dir {s['session_dir']}"
        assert decide(guard, arm_payload(s, command=command)) is not None

    def test_the_plain_arm_still_passes_while_paused(self, tmp_path):
        guard = self._guard(tmp_path)
        s = quiet_session(tmp_path)
        assert decide(guard, arm_payload(s, command=arm_command(s))) is None

    def test_a_session_whose_path_cannot_be_armed_is_told_why_and_the_way_out(self, tmp_path):
        guard = guard_with(tmp_path, 10.0)
        s = quiet_session(tmp_path / "with space")
        reason = decide(guard, payload(s, "Workflow", {"script": "export const meta = {name: 'x'}"})) or ""
        assert "cannot be armed" in reason and '"sentinel_required_for": []' in reason


# --- 3. a sentinel whose session process is gone is not the session's sentinel ------------------

def registry(guard: Path, s: dict, pid: int, session_pid: int) -> None:
    (guard / "sentinels").mkdir(parents=True, exist_ok=True)
    (guard / "sentinels" / f"{s['session_id']}.json").write_text(json.dumps(
        {"pid": pid, "session_id": s["session_id"], "session_dir": s["session_dir"], "state": "watching",
         "heartbeat_at": time.time(), "started_at": time.time() - 60, "session_pid": session_pid}))


class TestSentinelOfAGoneSessionProcess:
    def test_a_rearm_takes_over_instead_of_handing_its_request_to_it(self, tmp_path):
        guard = guard_with(tmp_path, 96.0)
        s = quiet_session(tmp_path)
        old = extra([sys.executable, "-c", "import time; time.sleep(60)", "run_sentinel.py"])
        registry(guard, s, old.pid, session_pid=999999)
        proc = start_sentinel(guard, s, "--paused")
        assert wait_for(lambda: registry_entry(guard, s["session_id"]).get("pid") == proc.pid, 10)
        assert wait_for(lambda: old.poll() is not None, 10)
        assert proc.poll() is None

    def test_the_gate_does_not_count_it_as_the_sessions_sentinel(self, tmp_path):
        guard = guard_with(tmp_path, 10.0)
        s = quiet_session(tmp_path)
        old = extra(["sleep", "60"])
        registry(guard, s, old.pid, session_pid=999999)
        reason = decide(guard, payload(s, "Workflow", {"script": "export const meta = {name: 'x'}"}))
        assert arm_command(s) in (reason or "")


# --- 4. the session's own turn dying on a usage limit -----------------------------------------------

class TestTheSessionsOwnTurnDyingOnALimit:
    def test_it_wakes_the_session_once_an_account_has_room(self, tmp_path):
        guard = guard_with(tmp_path, 96.0)
        s = quiet_session(tmp_path)
        proc = start_sentinel(guard, s)
        assert watching(guard, s)
        append_entries(Path(s["main_transcript"]), limit_entry(time.time() + 0.5, resets_at=time.time() + HOUR))
        assert not ended(proc, 3)                      # no room yet: it waits
        snapshot(guard, 10.0)                          # the window reset
        assert ended(proc, 15) and proc.returncode == 0
        report = output_of(proc)
        assert "turn died" in report and "five-hour" in report

    def test_a_dead_turn_followed_by_a_working_one_does_not_wake(self, tmp_path):
        guard = guard_with(tmp_path, 10.0)
        s = quiet_session(tmp_path)
        proc = start_sentinel(guard, s)
        assert watching(guard, s)
        t = time.time()
        append_entries(Path(s["main_transcript"]), limit_entry(t + 0.2), assistant_entry(OPUS, t + 0.4))
        assert not ended(proc, 4)

    def test_a_run_in_flight_still_holds_the_wake(self, tmp_path):
        guard = guard_with(tmp_path, 10.0)
        s = session(tmp_path)                          # a run in flight, no record
        proc = start_sentinel(guard, s)
        assert watching(guard, s)
        append_entries(Path(s["main_transcript"]), limit_entry(time.time() + 0.5, resets_at=time.time() + HOUR))
        assert not ended(proc, 4)


# --- 5. a completed run: the parent's own notification turn gets time to write ----------------------

class TestACompletedRunGivesTheParentsOwnTurnTime:
    """The run's end also reaches the parent as the Workflow notification; that turn writes its
    first assistant entry only after the model's first block (long thinking: a minute or more).
    Judged the instant the record appears, nearly every completed run looked unseen and woke
    the session a second time."""

    def test_no_wake_while_the_parents_turn_on_the_completion_has_not_written_yet(self, tmp_path):
        guard = guard_with(tmp_path, 10.0)
        s = session(tmp_path, live=False)
        proc = start_sentinel(guard, s)
        assert watching(guard, s)
        write_run_record(Path(s["session_dir"]), s["run_id"], "completed")
        assert not ended(proc, 3)                      # its turn may still be thinking
        append_entries(Path(s["main_transcript"]), assistant_entry(OPUS, time.time() + 0.5))
        assert not ended(proc, 3)                      # and it came: nothing to wake

    def test_no_turn_at_all_wakes_after_the_grace(self, tmp_path):
        guard = guard_with(tmp_path, 10.0, cfg_extra={"sentinel_completed_grace_seconds": 2})
        s = session(tmp_path, live=False)
        proc = start_sentinel(guard, s)
        assert watching(guard, s)
        write_run_record(Path(s["session_dir"]), s["run_id"], "completed")
        assert ended(proc, 15) and proc.returncode == 0
        assert "no usable turn" in output_of(proc)

    def test_a_turn_that_died_on_it_wakes_without_waiting_for_the_grace(self, tmp_path):
        guard = guard_with(tmp_path, 10.0)
        s = session(tmp_path, live=False)
        proc = start_sentinel(guard, s)
        assert watching(guard, s)
        write_run_record(Path(s["session_dir"]), s["run_id"], "completed")
        append_entries(Path(s["main_transcript"]), limit_entry(time.time() + 0.5, resets_at=time.time() + HOUR))
        assert ended(proc, 15) and proc.returncode == 0


# --- 8. a switch that did not land is asked for again -------------------------------------------------

class TestASwitchThatDidNotLandIsAskedForAgain:
    def test_the_sentinel_retries_after_cswap_failed_to_switch(self, tmp_path):
        guard = tmp_path / "guard"
        cswap_bin, calls_log = make_fake_cswap(tmp_path, guard / "cswap", control={"fail": True})
        probe_bin, _ = make_probe_claude(tmp_path, five=5.0, seven=20.0)
        write_config(guard, dict(NI, cswap_bin=str(cswap_bin), claude_bin=str(probe_bin),
                                 guard_switch_retry_seconds=1))
        snapshot(guard, 100.0)
        write_cswap(guard, "1", {"1": cswap_row(100.0, 50.0), "2": cswap_row(5.0, 20.0)}, settings={"threshold": 97.0})
        s = quiet_session(tmp_path)
        proc = start_sentinel(guard, s, "--paused")
        assert wait_for(lambda: cswap_calls(calls_log) == [["switch", "2", "--json"]], 10)    # it failed
        (tmp_path / "fake_cswap_bin" / "fake_cswap_control.json").write_text("{}")             # cswap works again
        assert ended(proc, 20) and proc.returncode == 0
        assert json.loads((guard / "cswap" / "sequence.json").read_text())["activeAccountNumber"] == 2


# --- 7. the outside check judges the wake-up turn by its entries, not the file time ---------------------

def osascript_on_path(tmp_path: Path) -> tuple:
    d = tmp_path / "fake_osascript_bin"
    d.mkdir()
    log = d / "calls.jsonl"
    (d / "osascript").write_text("#!/usr/bin/env python3\nimport json, sys\n"
                                 f"open({str(log)!r}, 'a').write(json.dumps(sys.argv[1:]) + '\\n')\n")
    (d / "osascript").chmod(0o755)
    return {"PATH": f"{d}:{os.environ['PATH']}"}, log


class TestOutsideCheckJudgesTheWakeUpTurnByItsEntries:
    """A dead turn writes an API-error entry, so a transcript newer than the wake-up is no proof
    that the session worked (critic must-fix 4, RC2) - the outside check made that mistake."""

    def _exited(self, tmp_path: Path) -> tuple:
        guard = guard_with(tmp_path, 10.0)
        s = quiet_session(tmp_path)
        exited = time.time() - 20 * 60
        (guard / "sentinels").mkdir(parents=True, exist_ok=True)
        (guard / "sentinels" / f"{s['session_id']}.json").write_text(json.dumps(
            {"pid": 999999, "session_id": s["session_id"], "session_dir": s["session_dir"], "state": "exited",
             "heartbeat_at": exited, "started_at": exited - 600, "exited_at": exited}))
        return guard, s, exited

    def test_a_wake_up_turn_that_died_is_reported(self, tmp_path):
        guard, s, exited = self._exited(tmp_path)
        append_entries(Path(s["main_transcript"]), limit_entry(exited + 30, resets_at=time.time() + HOUR))
        env, log = osascript_on_path(tmp_path)
        proc = run(IDLE_CHECK, "", guard, extra_env=env)
        assert proc.returncode == 1 and len(log.read_text().splitlines()) == 1

    def test_a_wake_up_turn_that_worked_is_quiet(self, tmp_path):
        guard, s, exited = self._exited(tmp_path)
        append_entries(Path(s["main_transcript"]), assistant_entry(OPUS, exited + 30))
        env, log = osascript_on_path(tmp_path)
        assert run(IDLE_CHECK, "", guard, extra_env=env).returncode == 0


# --- 6. a run that runs again drops the reasons tied to its earlier end -------------------------------

class TestARunResumedMeanwhileDropsItsOldReason:
    def test_a_run_that_failed_was_resumed_and_completed_does_not_wake_for_the_old_failure(self, tmp_path):
        guard = guard_with(tmp_path, 96.0)             # no room: the failure alone does not wake yet
        s = session(tmp_path, live=False)
        proc = start_sentinel(guard, s)
        assert watching(guard, s)
        write_run_record(Path(s["session_dir"]), s["run_id"], "failed")
        time.sleep(3)                                  # the sentinel saw the failure and waits for room
        agent_transcript(s["run_dir"] / "agent-r1.jsonl", time.time(), OPUS, ["toolu_r1"])
        time.sleep(3)                                  # resumed (someone typed): the run is live again
        write_run_record(Path(s["session_dir"]), s["run_id"], "completed")
        append_entries(Path(s["main_transcript"]), assistant_entry(OPUS, time.time() + 0.5))
        snapshot(guard, 10.0)                          # room again
        assert not ended(proc, 4)
