"""A resume is judged by what is left to do, and every agent of the run by its own model.

A run that stopped BETWEEN two steps has no unfinished agent: every finished step comes back from the resume
cache and runs nothing. The gate still judged such a resume by every model the run had ever used, so one finished
planning step on Fable made a run whose next steps are all on Opus "Fable work", and the resume was refused while
Fable's weekly allowance was used up.

Tests named test_control_* pass before and after the change: they hold what must not loosen.
"""
from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from never_idle_lab import (
    agent_transcript,
    decide,
    output_of,
    payload,
    reap,  # noqa: F401 - fixture
    registry_entry,
    session,
    start_sentinel,
    wait_for,
)
from never_idle_r1_lab import (
    FABLE,
    HOUR,
    OPUS,
    WF_SCRIPT_PINNING_FABLE,
    add_run,
    fake_live_sentinel,
    guard_dir,
    iso,
    new_session,
    rows_at,
    write_jsonl,
)

pytestmark = pytest.mark.usefixtures("reap")

# a research cap of 95 less its margin of 1, the pause line at 93; one agent takes 3.5 points of a weekly window
CAP = {"autonomous_cap": 0.95, "autonomous_cap_margin_points": 1.0, "threshold": 1.0, "hard_ceiling": 1.0,
       "workflow_threshold": 0.93, "weekly_reserve": 0, "weekly_launch_to_line": False}
NO_ROOM_FOR_ONE = 91.5       # below the pause line, but 91.5 + 3.5 passes the cap: refused for headroom
USED_UP = 100.0
PLANNED_ON_FABLE = [{"id": "plan", "model": FABLE, "done": True}, {"id": "build", "model": OPUS, "done": True}]


def guard_with_fable_at(tmp_path: Path, fable: float) -> Path:
    """Account 1 active, five-hour 10 and weekly 60 (room for Opus), Fable's weekly at `fable`; account 2 is full."""
    rows = rows_at((10.0, 60.0), (100.0, 100.0), a1_fable=fable, a2_fable=100.0, fable_reset_in=5 * 24 * HOUR)
    return guard_dir(tmp_path, five=10.0, seven=60.0, rows=rows, cfg_extra=CAP)


def resume(s: dict, run: dict) -> str:
    return payload(s, "Workflow", {"scriptPath": run["script_path"], "resumeFromRunId": run["run_id"]})


def ended(proc, timeout: float) -> bool:
    return bool(wait_for(lambda: proc.poll() is not None, timeout))


class TestTheResumeOfARunThatStoppedBetweenSteps:
    @pytest.mark.parametrize("fable", [NO_ROOM_FOR_ONE, USED_UP])
    def test_its_finished_fable_step_does_not_hold_it_back(self, tmp_path, fable):
        guard = guard_with_fable_at(tmp_path, fable)
        s = new_session(tmp_path)                                   # the parent runs on Opus
        run = add_run(s, "wf_between-01", PLANNED_ON_FABLE, status="completed", script=WF_SCRIPT_PINNING_FABLE)
        fake_live_sentinel(guard, s)
        assert decide(guard, resume(s, run)) is None

    def test_the_sentinel_wakes_the_session_for_it(self, tmp_path):
        guard = guard_with_fable_at(tmp_path, USED_UP)
        s = new_session(tmp_path)
        run = add_run(s, "wf_between-02", PLANNED_ON_FABLE, script=WF_SCRIPT_PINNING_FABLE)
        proc = start_sentinel(guard, s, "--resume", run["run_id"])
        assert ended(proc, 15) and proc.returncode == 0, output_of(proc)

    def test_control_a_parent_on_fable_still_waits(self, tmp_path):
        guard = guard_with_fable_at(tmp_path, USED_UP)
        s = new_session(tmp_path, parent_model=FABLE)
        run = add_run(s, "wf_between-03", PLANNED_ON_FABLE, status="completed", script=WF_SCRIPT_PINNING_FABLE)
        fake_live_sentinel(guard, s)
        assert "Fable weekly at 100%" in decide(guard, resume(s, run)).replace("100.0%", "100%")

    def test_control_an_unfinished_fable_step_still_waits(self, tmp_path):
        """A Fable step refused inside the run has a start and no result: it is what the resume runs next."""
        guard = guard_with_fable_at(tmp_path, USED_UP)
        s = new_session(tmp_path)
        run = add_run(s, "wf_refused-01", PLANNED_ON_FABLE + [{"id": "judge", "model": FABLE}],
                      script=WF_SCRIPT_PINNING_FABLE)
        fake_live_sentinel(guard, s)
        assert decide(guard, resume(s, run)) is not None

    def test_control_an_unfinished_step_of_unknown_model_keeps_the_careful_reading(self, tmp_path):
        guard = guard_with_fable_at(tmp_path, USED_UP)
        s = new_session(tmp_path)
        run = add_run(s, "wf_unknown-01", PLANNED_ON_FABLE + [{"id": "next", "model": OPUS}],
                      script=WF_SCRIPT_PINNING_FABLE)
        write_jsonl(run["run_dir"] / "agent-next.jsonl",            # nothing in it names a model
                    [{"type": "user", "timestamp": iso(time.time() - 60), "message": {"role": "user", "content": "x"}}])
        fake_live_sentinel(guard, s)
        assert decide(guard, resume(s, run)) is not None

    def test_control_a_run_without_a_journal_keeps_the_careful_reading(self, tmp_path):
        """No journal is not "nothing left to do": what the resume runs is unknown."""
        guard = guard_with_fable_at(tmp_path, USED_UP)
        s = new_session(tmp_path)
        run = add_run(s, "wf_nojournal-01", PLANNED_ON_FABLE, script=WF_SCRIPT_PINNING_FABLE)
        (run["run_dir"] / "journal.jsonl").unlink()
        fake_live_sentinel(guard, s)
        assert decide(guard, resume(s, run)) is not None


def run_with_one_new_agent(tmp_path: Path, model: str) -> dict:
    """A live run (parent on Opus) whose one agent, on `model`, makes its first tool call: toolu_a0."""
    s = session(tmp_path, agents_started=1, agents_done=0)
    agent_transcript(s["run_dir"] / "agent-a0.jsonl", time.time() - 60, model, ["toolu_a0"])
    return s


class TestInsideTheRunEachAgentIsJudgedByItsOwnModel:
    @pytest.mark.parametrize("fable", [NO_ROOM_FOR_ONE, USED_UP])
    def test_control_an_opus_agent_starts_while_fable_has_no_room(self, tmp_path, fable):
        guard = guard_with_fable_at(tmp_path, fable)
        s = run_with_one_new_agent(tmp_path, OPUS)
        assert decide(guard, payload(s, "Bash", tool_use_id="toolu_a0")) is None

    @pytest.mark.parametrize("fable", [NO_ROOM_FOR_ONE, USED_UP])
    def test_control_a_fable_agent_is_refused_at_its_first_call(self, tmp_path, fable):
        guard = guard_with_fable_at(tmp_path, fable)
        s = run_with_one_new_agent(tmp_path, FABLE)
        reason = decide(guard, payload(s, "Bash", tool_use_id="toolu_a0"))
        assert "You are a NEW agent" in reason and "Fable weekly at" in reason


class TestTheEmptyReadingIsNotAnUnknownModel:
    def test_control_a_quiet_opus_run_between_steps_is_not_ended_by_a_fable_episode(self, tmp_path):
        """run_sentinel.stale_end turns an empty set into "unknown, so every window counts"."""
        guard = guard_dir(tmp_path, 10.0, 30.0, rows=rows_at((10.0, 30.0), (10.0, 30.0)),
                          cfg_extra={"workflow_live_window_seconds": 1, "sentinel_stale_run_seconds": 3})
        now = time.time()
        (guard / "pause_episode.json").write_text(json.dumps({
            "started_at": now - 600, "window": "seven_day_fable", "resets_at": now + 5 * HOUR,
            "windows": {"seven_day_fable": {"started_at": now - 600, "resets_at": now + 5 * HOUR}}}))
        s = new_session(tmp_path)
        proc = start_sentinel(guard, s)
        assert wait_for(lambda: registry_entry(guard, s["session_id"]).get("state") == "watching", 10)
        add_run(s, "wf_quiet-01", [{"id": "build", "model": OPUS, "done": True}], status=None)
        assert not ended(proc, 10), output_of(proc)
