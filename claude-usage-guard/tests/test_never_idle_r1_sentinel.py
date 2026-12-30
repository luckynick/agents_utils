"""run_sentinel.py after verification round 1 (run folder
run records 20261011_never_idle : verify_tests_r1.md F1, verify_refute_r1.md F2/F4).

Fix-bug protocol: every test here, except those marked "control", failed against the build
of 2026-10-12 04:37 for the reason its class names.

* Each wanted run is judged on its own, on its unfinished work (tests F1 b, c): the sentinel
  needed room for the union of every wanted run's models, and a run's models were every pin
  of its script - so at 07:11 on 2026-10-11 wf39's Opus build waited 2 h 41 min for Fable room.
* A scarce weekly between the launch floor and the pause line (tests F1 a): with no account
  that has more, it is room for one batch - the sentinel wakes the session (switching to that
  account first when it is not active).
* A death on a model's weekly allowance outweighs an older cswap reading (refute F2): with
  `cswap auto` down the sentinel woke the session into the Fable wall its run had just died on.
* A room refusal and the session's next call (refute F4): a call the gate let through after
  the refusal means the session works again - no wake for the old refusal. The refused turn's
  own reply (assistant entries without a new call) is not that: the refuter's test modelled it
  so, and that session must still be woken (the control below).
"""
from __future__ import annotations

import re
import time
from pathlib import Path

import pytest

from never_idle_lab import (
    NO_RESERVE,
    cswap_calls,
    decide,
    output_of,
    payload,
    reap,  # noqa: F401 - fixture
    registry_entry,
    run,
    start_sentinel,
    wait_for,
    write_run_record,
)
from never_idle_r1_lab import (
    FABLE,
    HOUR,
    OPUS,
    WF_SCRIPT_PINNING_FABLE,
    add_run,
    append_entries,
    assistant_entry,
    cswap_row,
    guard_dir,
    new_session,
    rows_at,
    snapshot,
    write_cswap,
)
from test_never_idle_r1_gate import fable_allowance_death, no_fable_room, stale_fable_rows

pytestmark = pytest.mark.usefixtures("reap")


def ended(proc, timeout: float) -> bool:
    return bool(wait_for(lambda: proc.poll() is not None, timeout))


def watching(guard: Path, s: dict) -> bool:
    return bool(wait_for(lambda: registry_entry(guard, s["session_id"]).get("state") == "watching", 10))


def switch_calls(tmp_path: Path) -> list:
    return cswap_calls(tmp_path / "fake_cswap_bin" / "cswap_calls.jsonl")


def died(model: str, n: int = 1, real_turn: bool = True) -> list:
    return [{"id": f"{model[7]}{i}", "model": model, "died": "usage_limit_reached", "real_turn": real_turn}
            for i in range(n)]


# --- tests F1 (b, c): each run on its own, on its unfinished work -----------------------------------

class TestEachRunIsJudgedOnItsOwn:
    def test_it_wakes_for_the_opus_run_while_the_fable_run_waits(self, tmp_path):
        guard = no_fable_room(tmp_path)
        s = new_session(tmp_path)
        add_run(s, "wf_r1-0001", died(OPUS))
        add_run(s, "wf_r2-0002", died(FABLE))
        proc = start_sentinel(guard, s, "--resume", "wf_r1-0001", "--resume", "wf_r2-0002")
        assert ended(proc, 15) and proc.returncode == 0
        out = output_of(proc)
        assert 'resumeFromRunId: "wf_r1-0001"' in out and 'resumeFromRunId: "wf_r2-0002"' not in out
        assert "--resume wf_r2-0002" in out          # the next sentinel is armed to wait for the Fable run

    def test_a_script_that_pins_fable_does_not_hold_back_its_opus_work(self, tmp_path):
        guard = no_fable_room(tmp_path)
        s = new_session(tmp_path)
        run = add_run(s, "wf_build-01", [{"id": "c0", "model": FABLE, "done": True}] + died(OPUS),
                      script=WF_SCRIPT_PINNING_FABLE)
        proc = start_sentinel(guard, s, "--resume", run["run_id"])
        assert ended(proc, 15) and proc.returncode == 0

    def test_an_agent_that_died_before_its_first_turn_is_judged_by_its_model(self, tmp_path):
        guard = no_fable_room(tmp_path)
        s = new_session(tmp_path)
        run = add_run(s, "wf_gen-01", died(FABLE, real_turn=False))
        proc = start_sentinel(guard, s, "--resume", run["run_id"])
        assert not ended(proc, 5), output_of(proc)


# --- tests F1 (a): a scarce weekly between the launch floor and the pause line --------------------

def at_0711(tmp_path: Path, active: str) -> Path:
    """2026-10-11 07:11: account 1 five_hour 100% (resets in 2.6 h), weekly 74%, Fable 74%; account 2
    five_hour 0%, weekly 59%, Fable weekly 87% (38 h to its reset). The probe reports the active
    account; the old snapshot is account 1's."""
    rows = rows_at((100.0, 74.0), (0.0, 59.0), a1_fable=74.0, a2_fable=87.0, a1_five_reset_in=2.6 * HOUR)
    guard = guard_dir(tmp_path, five=0.0, seven=59.0, rows=rows, active=active, probe_five=0.0,
                      last_switch_at=time.time() - 60 if active == "2" else None, cfg_extra=NO_RESERVE)
    snapshot(guard, 100.0, 74.0, account="1")
    return guard


class TestWeeklyBetweenTheFloorAndTheLine:
    def test_at_07_11_both_runs_can_resume_on_the_account_cswap_switched_to(self, tmp_path):
        guard = at_0711(tmp_path, active="2")
        s = new_session(tmp_path)
        add_run(s, "wf_build-39", died(OPUS))
        add_run(s, "wf_gen-40", died(FABLE, 3))
        proc = start_sentinel(guard, s, "--resume", "wf_build-39", "--resume", "wf_gen-40")
        assert ended(proc, 15) and proc.returncode == 0
        out = output_of(proc)
        assert 'resumeFromRunId: "wf_build-39"' in out and 'resumeFromRunId: "wf_gen-40"' in out

    def test_it_switches_to_the_account_with_room_below_the_line_when_none_has_more(self, tmp_path):
        guard = at_0711(tmp_path, active="1")
        s = new_session(tmp_path)
        run = add_run(s, "wf_gen-40", died(FABLE, 3))
        proc = start_sentinel(guard, s, "--resume", run["run_id"])
        assert ended(proc, 20) and proc.returncode == 0
        assert ["switch", "2", "--json"] in switch_calls(tmp_path)


# --- refute F2: a death on a model's weekly allowance outweighs an older reading ------------------

class TestADeathOnAModelAllowance:
    def test_no_wake_on_a_two_hour_old_fable_reading_after_a_fable_death(self, tmp_path):
        guard = guard_dir(tmp_path, five=10.0, rows=stale_fable_rows(2 * HOUR), probe_five=10.0)
        s = new_session(tmp_path)
        proc = start_sentinel(guard, s)
        assert watching(guard, s)
        fable_allowance_death(s, time.time() - 5)         # the run ends after the sentinel started
        assert not ended(proc, 8), output_of(proc)

    def test_a_rearmed_sentinel_does_not_wake_into_the_same_wall_either(self, tmp_path):
        """The refuter's re-arm loop: the mark is a file, so the next sentinel reads it too."""
        guard = guard_dir(tmp_path, five=10.0, rows=stale_fable_rows(2 * HOUR), probe_five=10.0)
        s = new_session(tmp_path)
        first = start_sentinel(guard, s)
        assert watching(guard, s)
        run = fable_allowance_death(s, time.time() - 5)
        assert not ended(first, 3), output_of(first)
        first.terminate()                                   # the session re-arms (as after any wake-up)
        assert ended(first, 10)
        second = start_sentinel(guard, s, "--resume", run["run_id"])
        assert not ended(second, 6), output_of(second)

    def test_a_reading_fetched_after_the_death_wakes_it(self, tmp_path):
        guard = guard_dir(tmp_path, five=10.0, rows=stale_fable_rows(2 * HOUR), probe_five=10.0)
        s = new_session(tmp_path)
        proc = start_sentinel(guard, s)
        assert watching(guard, s)
        fable_allowance_death(s, time.time() - 5)
        assert not ended(proc, 4), output_of(proc)
        write_cswap(guard, "1", rows_at((10.0, 30.0), (10.0, 30.0), a1_fable=40.0, a2_fable=60.0, age=0.5),
                    settings={"threshold": 97.0})           # cswap auto polls again: Fable 40% on account 1
        assert ended(proc, 15) and proc.returncode == 0


# --- refute F4: a room refusal and the session's next call ----------------------------------------------

def refused_parent(tmp_path: Path, cfg_extra: dict | None = None) -> tuple:
    rows = {"1": cswap_row(96.0, 30.0), "2": cswap_row(100.0, 40.0, five_reset_in=HOUR)}
    guard = guard_dir(tmp_path, five=96.0, rows=rows, cfg_extra=cfg_extra)
    s = new_session(tmp_path)
    proc = start_sentinel(guard, s)
    assert watching(guard, s)
    assert decide(guard, payload(s, "Bash")) is not None            # refused for room
    time.sleep(1.5)                                                  # the sentinel took the refusal in
    return guard, s, proc


class TestARoomRefusalAndTheSessionsNextCall:
    def test_a_call_the_gate_let_through_after_the_refusal_cancels_the_wake(self, tmp_path):
        guard, s, proc = refused_parent(tmp_path, cfg_extra={"sentinel_pickup_seconds": 5})
        write_cswap(guard, "2", {"1": cswap_row(96.0, 30.0), "2": cswap_row(4.0, 20.0)}, settings={"threshold": 97.0},
                    last_switch_at=time.time())                     # cswap moved to account 2
        assert decide(guard, payload(s, "Bash")) is None             # the session works again
        assert not ended(proc, 8), output_of(proc)

    def test_control_the_refused_turns_own_reply_still_wakes_it(self, tmp_path):
        guard, s, proc = refused_parent(tmp_path)
        t = time.time()
        append_entries(Path(s["main_transcript"]), assistant_entry(OPUS, t, "paused"), assistant_entry(OPUS, t + 0.1))
        snapshot(guard, 10.0)                                        # room again on account 1
        assert ended(proc, 15) and proc.returncode == 0

    def test_control_a_workflow_agents_refusal_does_not_wake_the_parent_without_room_for_that_work(self, tmp_path):
        guard = no_fable_room(tmp_path)
        s = new_session(tmp_path)
        proc = start_sentinel(guard, s)
        assert watching(guard, s)
        run = add_run(s, "wf_gen-05", [{"id": "f0", "model": FABLE, "tool_use_ids": ["toolu_f0"], "started_ago": 60}],
                      status=None)
        assert decide(guard, payload(s, "Bash", tool_use_id="toolu_f0")) is not None    # Fable allowance used up
        time.sleep(1.5)
        write_run_record(Path(s["session_dir"]), run["run_id"], "failed")
        assert not ended(proc, 5), output_of(proc)


# --- the turn that arms a sentinel with --resume acts on it first ---------------------------------------
# Found by the drill (round-1 rework): the report's NEXT step 1 arms the next sentinel with --resume for
# every run still to resume, and the same turn then resumes one of them. A sentinel judging that want at
# once woke the session before the resume, a wasted turn and probe (the drill's scenarios 7, 11, 12 failed:
# the re-armed sentinel exited before it registered as watching).

def resume_payload(s: dict, run_id: str, tool_use_id: str) -> str:
    return payload(s, "Workflow", {"scriptPath": "/x.js", "resumeFromRunId": run_id}, tool_use_id=tool_use_id)


class TestTheTurnThatArmsActsFirst:
    def test_a_sentinel_armed_with_resume_does_not_wake_before_its_turn_resumes(self, tmp_path):
        guard = guard_dir(tmp_path, cfg_extra={"sentinel_arm_hold_seconds": 6})
        s = new_session(tmp_path)
        run = add_run(s, "wf_r-01", died(OPUS))
        proc = start_sentinel(guard, s, "--resume", run["run_id"])
        assert not ended(proc, 4), output_of(proc)

    def test_the_resume_that_turn_makes_is_then_watched(self, tmp_path):
        guard = guard_dir(tmp_path, cfg_extra={"sentinel_arm_hold_seconds": 2})
        s = new_session(tmp_path)
        run = add_run(s, "wf_r-01", died(OPUS))
        proc = start_sentinel(guard, s, "--resume", run["run_id"])
        assert watching(guard, s)
        assert decide(guard, resume_payload(s, run["run_id"], "toolu_resume")) is None
        assert not ended(proc, 5), output_of(proc)

    def test_control_when_that_turn_never_resumes_it_wakes_after_the_hold(self, tmp_path):
        guard = guard_dir(tmp_path, cfg_extra={"sentinel_arm_hold_seconds": 2})
        s = new_session(tmp_path)
        run = add_run(s, "wf_r-01", died(OPUS))
        proc = start_sentinel(guard, s, "--resume", run["run_id"])
        assert ended(proc, 15) and proc.returncode == 0


# --- the batch of each run follows its own work -------------------------------------------------------
# Found by re-running the verifier's replay on the rework: at 07:12 the report's `room.py --batch` gave 1
# for wf39's Opus build, capped by account 2's Fable weekly at 87% - an allowance Opus work never draws on.

class TestEachRunsBatchFollowsItsOwnWork:
    def test_the_report_gives_the_opus_run_a_batch_the_fable_weekly_does_not_cap(self, tmp_path):
        guard = at_0711(tmp_path, active="2")
        s = new_session(tmp_path)
        add_run(s, "wf_build-39", died(OPUS))
        add_run(s, "wf_gen-40", died(FABLE, 3))
        proc = start_sentinel(guard, s, "--resume", "wf_build-39", "--resume", "wf_gen-40")
        assert ended(proc, 15) and proc.returncode == 0
        m = re.search(r"python3 (\S+room\.py) (--batch --models \S+) +\(agents per batch for run wf_build-39", output_of(proc))
        batch = run(Path(m.group(1)), "", guard, *m.group(2).split()).stdout.splitlines()[0]
        assert batch == "3"
