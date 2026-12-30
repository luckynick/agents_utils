"""The never-idle gate after verification round 1 (run folder
run records 20261011_never_idle : verify_tests_r1.md, verify_refute_r1.md).

Fix-bug protocol: every test here, except those marked "control", failed against the build
of 2026-10-12 04:37 for the reason its class names.

* Checks that bind in every state (refute F1, tests F4): over the line with a switch target -
  or at the boundary pause - the gate returned before the sentinel requirement, one run at a
  time, the run freeze and the batch cap, which it checked only below the line.
* The batch cap and agents started in the same millisecond (tests F2): only strictly earlier
  starters were counted, so a phase started at once ran 6 agents under a cap of 4.
* One run at a time for back-to-back Workflow calls (tests F3): a run was seen only once it had
  written something, so the second of two calls in one message passed.
* A resume is judged on the run's unfinished work (tests F1 b): every model a script pins
  anywhere made the run "Fable work", and an agent that died before its first turn had no model.
* A scarce weekly between the launch floor and the pause line (tests F1 a): when no account has
  more room, a Workflow call may use it up to the line (one batch; the line still binds call by
  call) - the 87% band left non-Fable and Fable work idle for 2 h 41 min in the 2026-10-11 replay.
* A death on a model's weekly allowance outweighs an older cswap reading of it (refute F2).
* The parent's model: a /model change without a turn, and a last turn further back than the tail.
* Pause episodes per window: an Opus call below the line ended the episode a Fable agent's call
  had started, so a Fable agent started after the Fable line passed as "already running".
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest

from never_idle_lab import (
    NO_RESERVE,
    arm_command,
    cswap_calls,
    decide,
    payload,
    reap,  # noqa: F401 - fixture
    wait_for,
)
from never_idle_r1_lab import (
    FABLE,
    HOUR,
    OPUS,
    WF_SCRIPT_PINNING_FABLE,
    add_run,
    agent_entries,
    append_entries,
    cswap_row,
    fake_live_sentinel,
    guard_dir,
    model_attachment,
    new_session,
    rows_at,
    tool_result,
    write_jsonl,
)
from test_never_idle_gate import fan_out_session

pytestmark = pytest.mark.usefixtures("reap")
WF = {"script": "export const meta = {name: 'x'}"}
FRESH_TARGET = {"1": cswap_row(91.0, 30.0), "2": cswap_row(5.0, 20.0)}


def decisions(guard: Path) -> str:
    p = guard / "never_idle.log"
    return p.read_text() if p.exists() else ""


def episode(guard: Path, started_at: float, window: str = "five_hour") -> None:
    (guard / "pause_episode.json").write_text(json.dumps(
        {"started_at": started_at, "window": window, "resets_at": time.time() + 3 * HOUR}))


def resume(s: dict, run_id: str, tool_use_id: str | None = None) -> str:
    return payload(s, "Workflow", {"scriptPath": "/x.js", "resumeFromRunId": run_id}, tool_use_id=tool_use_id)


# --- refute F1 / tests F4: the Workflow and run checks bind in every state ----------------------

class TestChecksThatBindInEveryState:
    def test_workflow_without_a_sentinel_is_refused_with_a_switch_target(self, tmp_path):
        guard = guard_dir(tmp_path, five=91.0, rows=FRESH_TARGET)      # plain line 90: over; account 2 has room
        s = new_session(tmp_path)
        assert arm_command(s) in (decide(guard, payload(s, "Workflow", WF)) or ""), decisions(guard)

    def test_workflow_without_a_sentinel_is_refused_with_cswaps_own_standby(self, tmp_path):
        guard = guard_dir(tmp_path, five=91.0, rows=FRESH_TARGET, cfg_extra={"guard_switch": False})
        s = new_session(tmp_path)
        assert arm_command(s) in (decide(guard, payload(s, "Workflow", WF)) or ""), decisions(guard)

    def test_one_run_at_a_time_holds_with_a_switch_target(self, tmp_path):
        guard = guard_dir(tmp_path, five=91.0, rows=FRESH_TARGET)
        other = new_session(tmp_path / "o", session_id="sess-other")
        add_run(other, "wf_busy", [{"id": "b0", "model": OPUS, "started_ago": 30}], status=None)   # in flight
        fake_live_sentinel(guard, other)
        s = new_session(tmp_path)
        fake_live_sentinel(guard, s)
        assert "wf_busy" in (decide(guard, payload(s, "Workflow", WF)) or ""), decisions(guard)

    def test_agent_started_after_a_limit_death_is_refused_with_a_switch_target(self, tmp_path):
        guard = guard_dir(tmp_path, five=91.0, rows=FRESH_TARGET)      # run in flight: line 88
        s = fan_out_session(tmp_path, 3, died=0)                        # a0 died at base+50; a1 started base+100
        reason = decide(guard, payload(s, "Bash", tool_use_id="toolu_a1")) or ""
        assert "NEW agent" in reason and "limit" in reason, decisions(guard)

    def test_agent_beyond_the_batch_cap_is_refused_with_a_switch_target(self, tmp_path):
        guard = guard_dir(tmp_path, five=91.0, rows=FRESH_TARGET, cfg_extra={"max_agents_in_flight": 4})
        s = fan_out_session(tmp_path, 6)
        assert "NEW agent" in (decide(guard, payload(s, "Bash", tool_use_id="toolu_a4")) or ""), decisions(guard)

    def test_agent_beyond_the_batch_cap_is_refused_at_the_boundary_pause(self, tmp_path):
        guard = guard_dir(tmp_path, five=89.0, cfg_extra={"max_agents_in_flight": 4})   # no cswap: no target
        s = fan_out_session(tmp_path, 6)
        episode(guard, time.time() - 5)                                 # the line came after all six started
        assert "NEW agent" in (decide(guard, payload(s, "Bash", tool_use_id="toolu_a4")) or ""), decisions(guard)

    def test_agent_started_after_a_limit_death_is_refused_at_the_boundary_pause(self, tmp_path):
        guard = guard_dir(tmp_path, five=89.0)
        s = fan_out_session(tmp_path, 3, died=0)
        episode(guard, time.time() - 5)
        reason = decide(guard, payload(s, "Bash", tool_use_id="toolu_a1")) or ""
        assert "NEW agent" in reason and "limit" in reason, decisions(guard)

    def test_control_an_agent_within_the_cap_that_started_before_the_line_finishes(self, tmp_path):
        guard = guard_dir(tmp_path, five=89.0, cfg_extra={"max_agents_in_flight": 4})
        s = fan_out_session(tmp_path, 6)
        episode(guard, time.time() - 5)
        assert decide(guard, payload(s, "Bash", tool_use_id="toolu_a3")) is None


# --- tests F2: agents started in the same millisecond ------------------------------------------

def tied_session(tmp_path: Path) -> dict:
    """A live run of six agents: a0 at t0, a1 one second later, a2..a5 in the same millisecond
    (2026-10-11 05:51:14.026: three of wf40's generators), journal in launch order."""
    s = new_session(tmp_path)
    t0 = time.time() - 120
    starts = [t0, t0 + 1.0] + [t0 + 2.0] * 4
    add_run(s, "wf_tie-001", [{"id": f"a{i}", "model": OPUS, "started_ago": time.time() - t,
                                "tool_use_ids": [f"toolu_a{i}"]} for i, t in enumerate(starts)], status=None)
    for i, t in enumerate(starts):                       # exactly the same timestamp, to the millisecond
        path = Path(s["session_dir"]) / "subagents" / "workflows" / "wf_tie-001" / f"agent-a{i}.jsonl"
        write_jsonl(path, agent_entries(t, OPUS, [f"toolu_a{i}"]))
    return s


class TestBatchCapWithTiedStarts:
    def test_four_agents_started_in_the_same_millisecond_do_not_all_pass(self, tmp_path):
        guard = guard_dir(tmp_path, cfg_extra={"max_agents_in_flight": 4})
        s = tied_session(tmp_path)
        allowed = [decide(guard, payload(s, "Bash", tool_use_id=f"toolu_a{i}")) is None for i in range(6)]
        assert allowed == [True, True, True, True, False, False], decisions(guard)


# --- tests F3: one run at a time does not depend on the first run writing first -------------------

class TestOneRunForBackToBackCalls:
    def _two_failed_runs(self, tmp_path: Path, cfg_extra: dict | None = None) -> tuple:
        guard = guard_dir(tmp_path, cfg_extra=cfg_extra)
        s = new_session(tmp_path)
        for rid in ("wf_r1-0001", "wf_r2-0002"):
            add_run(s, rid, [{"id": f"x{rid[-1]}", "model": OPUS, "died": "usage_limit_reached",
                              "started_ago": 4 * HOUR}])
        fake_live_sentinel(guard, s)
        return guard, s

    def test_a_second_call_before_the_first_run_has_written_is_refused(self, tmp_path):
        guard, s = self._two_failed_runs(tmp_path)
        first = decide(guard, resume(s, "wf_r1-0001", "toolu_wf1"))
        second = decide(guard, resume(s, "wf_r2-0002", "toolu_wf2")) or ""
        assert (first, "wf_r1-0001" in second and "one workflow run at a time" in second) == (None, True)

    def test_control_a_call_that_failed_to_launch_does_not_block_the_retry(self, tmp_path):
        guard, s = self._two_failed_runs(tmp_path)
        assert decide(guard, resume(s, "wf_r1-0001", "toolu_wf1")) is None
        append_entries(Path(s["main_transcript"]), tool_result(
            "toolu_wf1", time.time(), True, "<tool_use_error>Invalid workflow script: parse error</tool_use_error>"))
        assert decide(guard, resume(s, "wf_r1-0001", "toolu_wf1b")) is None

    def test_control_the_hold_lapses_when_no_run_shows_up(self, tmp_path):
        guard, s = self._two_failed_runs(tmp_path, cfg_extra={"workflow_claim_seconds": 1.5})
        assert decide(guard, resume(s, "wf_r1-0001", "toolu_wf1")) is None
        time.sleep(2.0)
        assert decide(guard, resume(s, "wf_r2-0002", "toolu_wf2")) is None

    def test_control_once_the_first_run_has_written_its_activity_blocks(self, tmp_path):
        guard, s = self._two_failed_runs(tmp_path)
        assert decide(guard, resume(s, "wf_r1-0001", "toolu_wf1")) is None
        rdir = Path(s["session_dir"]) / "subagents" / "workflows" / "wf_r1-0001"
        write_jsonl(rdir / "agent-n1.jsonl", agent_entries(time.time(), OPUS))   # the resumed run's first agent
        later = time.time() + 5.0                       # written after the old record (beyond its 2 s tolerance)
        os.utime(rdir / "agent-n1.jsonl", (later, later))
        assert "wf_r1-0001" in (decide(guard, resume(s, "wf_r2-0002", "toolu_wf2")) or "")


# --- tests F1 (b): a resume is judged on the run's unfinished work ---------------------------------

def no_fable_room(tmp_path: Path) -> Path:
    """Account 1 active with five-hour and weekly room but its Fable weekly used up (40 h to
    its reset); account 2 exhausted."""
    rows = rows_at((10.0, 30.0), (100.0, 40.0), a1_fable=100.0, a2_fable=100.0, fable_reset_in=40 * HOUR,
                   a2_five_reset_in=2 * HOUR)
    return guard_dir(tmp_path, five=10.0, rows=rows)


class TestAResumeIsJudgedOnItsUnfinishedWork:
    def test_opus_work_of_a_script_that_pins_fable_resumes_without_fable_room(self, tmp_path):
        guard = no_fable_room(tmp_path)
        s = new_session(tmp_path)
        run = add_run(s, "wf_build-01", [{"id": "c0", "model": FABLE, "done": True},
                                          {"id": "b0", "model": OPUS, "died": "usage_limit_reached", "real_turn": False}],
                      script=WF_SCRIPT_PINNING_FABLE)
        fake_live_sentinel(guard, s)
        assert decide(guard, resume(s, run["run_id"])) is None, decisions(guard)

    def test_an_agent_that_died_before_its_first_turn_counts_by_its_model(self, tmp_path):
        guard = no_fable_room(tmp_path)
        s = new_session(tmp_path)
        run = add_run(s, "wf_gen-01", [{"id": "g0", "model": FABLE, "died": "usage_limit_reached", "real_turn": False}])
        fake_live_sentinel(guard, s)
        assert decide(guard, resume(s, run["run_id"])) is not None

    def test_control_fable_work_waits_for_fable_room(self, tmp_path):
        guard = no_fable_room(tmp_path)
        s = new_session(tmp_path)
        run = add_run(s, "wf_gen-02", [{"id": "g0", "model": FABLE, "died": "usage_limit_reached"}])
        fake_live_sentinel(guard, s)
        assert decide(guard, resume(s, run["run_id"])) is not None


# --- tests F1 (a): a scarce weekly between the launch floor and the pause line -------------------

def replay_0711(tmp_path: Path, a2: tuple = (100.0, 40.0), a2_fable: float = 74.0, cfg_extra: dict | None = None) -> Path:
    """Account 1 active: five_hour 0, weekly 59, Fable weekly 87 (38 h to its reset) - account 2 of
    2026-10-11 07:11 - and the other account as given (default: exhausted)."""
    rows = rows_at((0.0, 59.0), a2, a1_fable=87.0, a2_fable=a2_fable, a2_five_reset_in=2.6 * HOUR)
    return guard_dir(tmp_path, five=0.0, seven=59.0, rows=rows, cfg_extra=dict(NO_RESERVE, **(cfg_extra or {})))


def fable_run(s: dict, run_id: str = "wf_gen-40") -> dict:
    return add_run(s, run_id, [{"id": f"g{i}", "model": FABLE, "died": "usage_limit_reached"} for i in range(3)])


class TestWeeklyBetweenTheFloorAndTheLine:
    def test_fable_resume_at_87_percent_passes_when_no_account_has_more(self, tmp_path):
        guard = replay_0711(tmp_path)
        s = new_session(tmp_path)
        run = fable_run(s)
        fake_live_sentinel(guard, s)
        assert decide(guard, resume(s, run["run_id"])) is None, decisions(guard)

    def test_control_an_account_with_more_room_is_switched_to_instead(self, tmp_path):
        guard = replay_0711(tmp_path, a2=(5.0, 20.0), a2_fable=10.0)
        s = new_session(tmp_path)
        run = fable_run(s)
        fake_live_sentinel(guard, s)
        assert decide(guard, resume(s, run["run_id"])) is None
        assert wait_for(lambda: ["switch", "2", "--json"] in cswap_calls(tmp_path / "fake_cswap_bin" / "cswap_calls.jsonl"), 10)

    def test_control_the_five_hour_floor_still_refuses(self, tmp_path):
        guard = guard_dir(tmp_path, five=85.0, rows=rows_at((85.0, 30.0), (100.0, 40.0)))
        s = new_session(tmp_path)
        run = add_run(s, "wf_b-01", [{"id": "b0", "model": OPUS, "died": "usage_limit_reached"}])
        fake_live_sentinel(guard, s)
        assert "headroom" in (decide(guard, resume(s, run["run_id"])) or "")

    def test_control_it_can_be_turned_off(self, tmp_path):
        guard = replay_0711(tmp_path, cfg_extra={"weekly_launch_to_line": False})
        s = new_session(tmp_path)
        run = fable_run(s)
        fake_live_sentinel(guard, s)
        assert "headroom" in (decide(guard, resume(s, run["run_id"])) or "")


# --- refute F2: a death on a model's weekly allowance outweighs an older reading ---------------------

def stale_fable_rows(age: float) -> dict:
    return rows_at((10.0, 30.0), (10.0, 30.0), a1_fable=60.0, a2_fable=60.0, age=age)


def fable_allowance_death(s: dict, died_at: float) -> dict:
    return add_run(s, "wf_gen-77", [{"id": "g0", "model": FABLE, "org": "org-1", "died": "model_requires_usage_credits",
                                     "died_at": died_at}])


class TestADeathOnAModelAllowanceOutweighsAnOlderReading:
    def test_fable_resume_is_refused_on_a_two_hour_old_reading_after_a_fable_death(self, tmp_path):
        guard = guard_dir(tmp_path, five=10.0, rows=stale_fable_rows(2 * HOUR))
        s = new_session(tmp_path)
        run = fable_allowance_death(s, time.time() - 5)
        fake_live_sentinel(guard, s)
        assert decide(guard, resume(s, run["run_id"])) is not None, decisions(guard)

    def test_a_second_death_within_the_hour_outweighs_even_a_fresh_reading(self, tmp_path):
        """refute F2: "so even a fresh-but-lagging reading cannot wake into the same wall twice"."""
        s = new_session(tmp_path)
        run = add_run(s, "wf_gen-78", [{"id": "g0", "model": FABLE, "org": "org-1", "died": "model_requires_usage_credits",
                                         "died_at": time.time() - 700},
                                        {"id": "g1", "model": FABLE, "org": "org-1", "died": "model_requires_usage_credits",
                                         "died_at": time.time() - 60}])
        guard = guard_dir(tmp_path, five=10.0, rows=stale_fable_rows(1.0))     # read after both deaths: Fable 60%
        fake_live_sentinel(guard, s)
        assert decide(guard, resume(s, run["run_id"])) is not None, decisions(guard)

    def test_control_a_reading_fetched_after_the_death_decides(self, tmp_path):
        s = new_session(tmp_path)
        run = fable_allowance_death(s, time.time() - 60)
        guard = guard_dir(tmp_path, five=10.0, rows=stale_fable_rows(1.0))
        fake_live_sentinel(guard, s)
        assert decide(guard, resume(s, run["run_id"])) is None, decisions(guard)


# --- the parent's model ------------------------------------------------------------------------------

class TestTheParentsModel:
    def test_a_model_change_without_a_turn_counts(self, tmp_path):
        guard = no_fable_room(tmp_path)
        s = new_session(tmp_path, parent_model=FABLE)
        append_entries(Path(s["main_transcript"]), model_attachment(OPUS, time.time() - 5))   # /model opus
        fake_live_sentinel(guard, s)
        assert decide(guard, payload(s, "Workflow", WF)) is None, decisions(guard)

    def test_a_last_turn_further_back_than_the_tail_is_found(self, tmp_path):
        guard = no_fable_room(tmp_path)
        s = new_session(tmp_path, parent_model=OPUS)
        filler = [tool_result(f"toolu_f{i}", time.time() - 30, False, "x" * 4000) for i in range(80)]  # ~330 KB
        append_entries(Path(s["main_transcript"]), *filler)
        fake_live_sentinel(guard, s)
        assert decide(guard, payload(s, "Workflow", WF)) is None, decisions(guard)


# --- pause episodes per window -------------------------------------------------------------------------

class TestPauseEpisodesPerWindow:
    def test_a_fable_agent_started_after_the_fable_line_is_refused_although_an_opus_call_came_between(self, tmp_path):
        rows = rows_at((10.0, 30.0), (100.0, 40.0), a1_fable=89.0, a2_fable=10.0, a2_five_reset_in=2 * HOUR)
        guard = guard_dir(tmp_path, five=10.0, rows=rows)           # Fable weekly over the 88 line, five-hour 10
        s = new_session(tmp_path)
        run = add_run(s, "wf_mix-01", [{"id": "o0", "model": OPUS, "started_ago": 600, "tool_use_ids": ["toolu_o0"]},
                                        {"id": "f1", "model": FABLE, "started_ago": 500, "tool_use_ids": ["toolu_f1"]}],
                      status=None)
        assert decide(guard, payload(s, "Bash", tool_use_id="toolu_f1")) is None     # running before the line
        time.sleep(1.1)
        assert decide(guard, payload(s, "Bash", tool_use_id="toolu_o0")) is None     # Opus: below its line
        write_jsonl(run["run_dir"] / "agent-f2.jsonl", agent_entries(time.time(), FABLE, ["toolu_f2"]))
        with open(run["run_dir"] / "journal.jsonl", "a") as f:
            f.write(json.dumps({"type": "started", "key": "v2:f2", "agentId": "f2", "label": "f2", "phase": "P"}) + "\n")
        time.sleep(1.1)
        assert "NEW agent" in (decide(guard, payload(s, "Bash", tool_use_id="toolu_f2")) or ""), decisions(guard)
