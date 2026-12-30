"""More than one run at a time, but limited (owner, 2026-12-28): max_runs_at_a_time.

With one_run_at_a_time on, max_runs_at_a_time (default 1) is how many workflow runs may be in flight
machine-wide, still one per session: with 2, a second chat starts its run next to the first chat's and the
third waits. A Workflow call the gate allowed whose run has not written yet counts as a run, as before. The
runs share the windows, so a new agent's admission under the research cap keeps room for the agents in
flight in every session. The sentinel of a waiting session judges with the same limit. Without the setting
nothing changes (the controls). The gate and the sentinel run as subprocesses on real-shaped payloads.
"""
from __future__ import annotations

import time
from pathlib import Path

import pytest

from never_idle_lab import (
    OPUS,
    agent_transcript,
    decide,
    output_of,
    payload,
    reap,  # noqa: F401 - fixture
    session,
    start_sentinel,
    wait_for,
    write_state,
)
from never_idle_r1_lab import (
    HOUR,
    add_run,
    fake_live_sentinel,
    guard_dir,
    new_session,
    rows_at,
)

pytestmark = pytest.mark.usefixtures("reap")

FRESH_BOTH = rows_at((10.0, 30.0), (10.0, 30.0))
LAUNCH = {"script": "export const meta = {name: 'x'}"}
TWO = {"max_runs_at_a_time": 2}
CAP = {"autonomous_cap": 0.95, "autonomous_cap_margin_points": 1.0, "threshold": 1.0, "hard_ceiling": 1.0,
       "workflow_threshold": 0.93, "weekly_reserve": 0, "weekly_launch_to_line": False}


def decisions(guard: Path) -> str:
    p = guard / "never_idle.log"
    return p.read_text() if p.exists() else ""


def running(s: dict, run_id: str) -> dict:
    """A run with no end record whose one agent is inside a tool call."""
    return add_run(s, run_id, [{"id": "a0", "model": OPUS, "tool_use_ids": [f"toolu_{run_id}"]}], status=None)


def three_sessions(tmp_path: Path, cfg_extra: dict | None) -> tuple:
    """Sessions a, b and c, each with an armed sentinel; no run yet."""
    guard = guard_dir(tmp_path, 10.0, 30.0, rows=FRESH_BOTH, cfg_extra=cfg_extra)
    made = []
    for name in "abc":
        s = new_session(tmp_path / name, session_id=f"sess-{name}")
        fake_live_sentinel(guard, s)
        made.append(s)
    return (guard, *made)


def launch(guard: Path, s: dict, tool_use_id: str) -> str | None:
    return decide(guard, payload(s, "Workflow", LAUNCH, tool_use_id=tool_use_id))


class TestTwoRunsAtATime:
    def test_a_second_session_starts_its_run_next_to_the_first(self, tmp_path):
        guard, a, b, c = three_sessions(tmp_path, TWO)
        running(a, "wf_a")
        assert launch(guard, b, "toolu_b") is None, decisions(guard)

    def test_the_third_session_waits(self, tmp_path):
        guard, a, b, c = three_sessions(tmp_path, TWO)
        running(a, "wf_a")
        running(b, "wf_b")
        reason = launch(guard, c, "toolu_c") or ""
        assert ("at most 2 workflow runs at a time" in reason, "wf_a" in reason or "wf_b" in reason) \
            == (True, True), f"{reason!r}\n{decisions(guard)}"

    def test_a_session_still_runs_one_run_at_a_time(self, tmp_path):
        guard, a, b, c = three_sessions(tmp_path, TWO)
        running(a, "wf_a")
        reason = launch(guard, a, "toolu_a") or ""
        assert "wf_a" in reason, f"{reason!r}\n{decisions(guard)}"

    def test_control_without_the_setting_the_second_session_waits(self, tmp_path):
        guard, a, b, c = three_sessions(tmp_path, None)
        running(a, "wf_a")
        reason = launch(guard, b, "toolu_b") or ""
        assert ("one workflow run at a time" in reason, "wf_a" in reason) == (True, True), \
            f"{reason!r}\n{decisions(guard)}"

    def test_control_a_limit_of_one_is_one_run_at_a_time(self, tmp_path):
        guard, a, b, c = three_sessions(tmp_path, {"max_runs_at_a_time": 1})
        running(a, "wf_a")
        assert "one workflow run at a time" in (launch(guard, b, "toolu_b") or ""), decisions(guard)

    def test_control_it_does_nothing_with_one_run_at_a_time_turned_off(self, tmp_path):
        guard, a, b, c = three_sessions(tmp_path, {"one_run_at_a_time": False, "max_runs_at_a_time": 2})
        running(a, "wf_a")
        running(b, "wf_b")
        assert launch(guard, c, "toolu_c") is None, decisions(guard)


class TestACallThatHasNotStartedItsRunYetCounts:
    def test_the_third_session_waits_for_a_run_and_a_call_just_allowed(self, tmp_path):
        guard, a, b, c = three_sessions(tmp_path, TWO)
        running(a, "wf_a")
        first = launch(guard, b, "toolu_b")
        reason = launch(guard, c, "toolu_c") or ""
        assert (first, "at most 2 workflow runs at a time" in reason) == (None, True), \
            f"{reason!r}\n{decisions(guard)}"

    def test_two_sessions_launch_together_and_the_third_waits(self, tmp_path):
        guard, a, b, c = three_sessions(tmp_path, TWO)
        first, second = launch(guard, a, "toolu_a"), launch(guard, b, "toolu_b")
        reason = launch(guard, c, "toolu_c") or ""
        assert (first, second, "at most 2 workflow runs at a time" in reason) == (None, None, True), \
            f"{reason!r}\n{decisions(guard)}"

    def test_two_calls_of_one_session_in_one_message_do_not_both_start(self, tmp_path):
        guard, a, b, c = three_sessions(tmp_path, TWO)
        first = launch(guard, b, "toolu_b1")
        reason = launch(guard, b, "toolu_b2") or ""
        assert (first, "sess-b" in reason and "has not shown activity yet" in reason) == (None, True), \
            f"{reason!r}\n{decisions(guard)}"

    def test_control_without_the_setting_the_second_session_waits_for_the_call_just_allowed(self, tmp_path):
        guard, a, b, c = three_sessions(tmp_path, None)
        first = launch(guard, a, "toolu_a")
        reason = launch(guard, b, "toolu_b") or ""
        assert (first, "one workflow run at a time" in reason) == (None, True), f"{reason!r}\n{decisions(guard)}"


def cap_guard(tmp_path: Path, seven: float, cfg_extra: dict | None = None) -> Path:
    """One account at 10 % of five hours and `seven` % of the week, under the research cap (94 %)."""
    guard = guard_dir(tmp_path, 10.0, seven, cfg_extra=dict(CAP, **(cfg_extra or {})))
    write_state(guard, {"five_hour": {"used_percentage": 10.0, "resets_at": time.time() + 3 * HOUR},
                        "seven_day": {"used_percentage": seven, "resets_at": time.time() + 4 * 24 * HOUR}})
    return guard


def new_agent(tmp_path: Path) -> tuple:
    """A session whose live run has one agent on its first tool call, and that call's payload."""
    s = session(tmp_path, agents_started=1, agents_done=0)
    agent_transcript(s["run_dir"] / "agent-a0.jsonl", time.time() - 60, OPUS, ["toolu_a0"])
    return s, payload(s, "Bash", {"command": "ls"}, tool_use_id="toolu_a0")


def other_session_with_an_agent(tmp_path: Path, guard: Path) -> dict:
    a = new_session(tmp_path / "a", session_id="sess-a")
    fake_live_sentinel(guard, a)
    running(a, "wf_a")
    return a


class TestAnAgentsAdmissionKeepsRoomForTheOtherRunsAgents:
    def test_an_agent_does_not_start_when_the_other_runs_agent_takes_the_room(self, tmp_path):
        guard = cap_guard(tmp_path, seven=88.0, cfg_extra=TWO)                      # 88 + 2 x 3.5 > 94
        other_session_with_an_agent(tmp_path, guard)
        s, call = new_agent(tmp_path)
        reason = decide(guard, call) or ""
        assert "no account keeps room for 2 agent(s) under the research cap" in reason, \
            f"{reason!r}\n{decisions(guard)}"

    def test_control_it_starts_when_both_fit(self, tmp_path):
        guard = cap_guard(tmp_path, seven=80.0, cfg_extra=TWO)                      # 80 + 2 x 3.5 <= 94
        other_session_with_an_agent(tmp_path, guard)
        s, call = new_agent(tmp_path)
        assert decide(guard, call) is None, decisions(guard)

    def test_control_without_the_setting_only_its_own_run_counts(self, tmp_path):
        guard = cap_guard(tmp_path, seven=88.0)                                     # 88 + 3.5 <= 94
        other_session_with_an_agent(tmp_path, guard)
        s, call = new_agent(tmp_path)
        assert decide(guard, call) is None, decisions(guard)


def ended(proc, timeout: float) -> bool:
    return bool(wait_for(lambda: proc.poll() is not None, timeout))


def watching(guard: Path, s: dict) -> bool:
    import json

    def state():
        p = guard / "sentinels" / f"{s['session_id']}.json"
        return json.loads(p.read_text()).get("state") == "watching" if p.exists() else False
    return bool(wait_for(state, 10))


def sentinel_wakes_next_to_another_run(tmp_path: Path, cfg_extra: dict) -> tuple:
    """Session a's run is inside a long tool call; session b's run died on a limit and there is room."""
    guard = guard_dir(tmp_path, 10.0, 30.0, rows=FRESH_BOTH, cfg_extra=dict({"workflow_live_window_seconds": 2},
                                                                              **cfg_extra))
    a = new_session(tmp_path / "a", session_id="sess-a")
    b = new_session(tmp_path / "b", session_id="sess-b")
    fake_live_sentinel(guard, a)
    running(a, "wf_a")
    time.sleep(2.5)
    proc = start_sentinel(guard, b)
    assert watching(guard, b)
    add_run(b, "wf_r", [{"id": "a0", "model": OPUS, "died": "usage_limit_reached"}], status="failed")
    return guard, proc


class TestTheSentinelJudgesWithTheSameLimit:
    def test_it_wakes_its_session_to_resume_next_to_one_other_run(self, tmp_path):
        guard, proc = sentinel_wakes_next_to_another_run(tmp_path, TWO)
        assert ended(proc, 20), output_of(proc)

    def test_control_without_the_setting_it_keeps_waiting(self, tmp_path):
        guard, proc = sentinel_wakes_next_to_another_run(tmp_path, {})
        assert not ended(proc, 10), "woke sess-b next to sess-a's run:\n" + output_of(proc)
