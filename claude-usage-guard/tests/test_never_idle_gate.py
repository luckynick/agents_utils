"""The gate with never_idle on (scratch gate.py until the swap, then the package's).

Each test feeds a real-shaped PreToolUse payload to the gate as a subprocess, with a
scratch guard dir, cswap's state files in their real shape and fake `cswap`/`claude`
executables (the only boundaries mocked), and checks the decision and the files the
gate leaves behind (registry, denial markers, switch state, the fake CLIs' call logs).
"""
from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path

import pytest

from never_idle_lab import (
    NO_RESERVE,
    DESCRIPTION,
    FABLE,
    NI,
    OPUS,
    SENTINEL,
    TID,
    agent_transcript,
    arm_command,
    arm_payload,
    cswap_calls,
    cswap_row,
    decide,
    limit_entry,
    make_fake_cswap,
    make_probe_claude,
    payload,
    quiet_session,
    reap,  # noqa: F401 - fixture
    registry_entry,
    session,
    start_sentinel,
    wait_for,
    write_config,
    write_cswap,
    write_run_record,
    write_state,
)

pytestmark = pytest.mark.usefixtures("reap")
HOUR = 3600.0


def ni_guard(tmp_path: Path, five: float = 10.0, seven: float = 30.0, seven_reset_in: float = 3 * 24 * HOUR,
             cfg_extra: dict | None = None, rows: dict | None = None, active: str = "1",
             settings: dict | None = None) -> Path:
    guard = tmp_path / "guard"
    cswap_bin, _ = make_fake_cswap(tmp_path, guard / "cswap")
    probe_bin, _ = make_probe_claude(tmp_path)
    write_config(guard, dict(NI, cswap_bin=str(cswap_bin), claude_bin=str(probe_bin), **(cfg_extra or {})))
    write_state(guard, {"five_hour": {"used_percentage": five, "resets_at": time.time() + 3 * HOUR},
                        "seven_day": {"used_percentage": seven, "resets_at": time.time() + seven_reset_in}})
    if rows is not None:
        write_cswap(guard, active, rows, settings=settings if settings is not None else {"threshold": 97.0})
    return guard


def calls_of(tmp_path: Path) -> list:
    return cswap_calls(tmp_path / "fake_cswap_bin" / "cswap_calls.jsonl")


def decisions(guard: Path) -> str:
    p = guard / "never_idle.log"
    return p.read_text() if p.exists() else ""


def live_sentinel(guard: Path, s: dict, *args: str):
    proc = start_sentinel(guard, s, *args)
    assert wait_for(lambda: registry_entry(guard, s["session_id"]).get("state") == "watching", 10)
    return proc


def sleeper() -> subprocess.Popen:
    proc = subprocess.Popen(["sleep", "60"])
    return proc


# --- the sentinel's arm shape ----------------------------------------------------

class TestArmingTheSentinel:
    def test_exact_shape_for_this_session_is_allowed(self, tmp_path):
        guard = ni_guard(tmp_path)
        s = quiet_session(tmp_path)
        assert decide(guard, arm_payload(s)) is None

    def test_it_is_allowed_while_paused(self, tmp_path):
        guard = ni_guard(tmp_path, five=96.0)
        s = quiet_session(tmp_path)
        assert decide(guard, payload(s, "Bash")) is not None
        assert decide(guard, arm_payload(s, "--paused")) is None

    def test_another_sessions_id_is_refused(self, tmp_path):
        guard = ni_guard(tmp_path)
        s = quiet_session(tmp_path)
        other = dict(s, session_id="sess-other")
        reason = decide(guard, arm_payload(s, command=arm_command(other)))
        assert "--session sess-q" in reason

    def test_foreground_sentinel_is_refused(self, tmp_path):
        guard = ni_guard(tmp_path)
        s = quiet_session(tmp_path)
        assert "run_in_background" in decide(guard, arm_payload(s, background=False))

    def test_refusal_names_the_keys_the_call_carried(self, tmp_path):
        guard = ni_guard(tmp_path)
        s = quiet_session(tmp_path)
        reason = decide(guard, payload(s, "Bash", {"command": arm_command(s), "description": DESCRIPTION}))
        assert "carried: command, description" in reason

    def test_a_payload_without_those_fields_can_be_accepted_by_config(self, tmp_path):
        guard = ni_guard(tmp_path, cfg_extra={"sentinel_require_background": False,
                                              "sentinel_require_description": False})
        s = quiet_session(tmp_path)
        assert decide(guard, payload(s, "Bash", {"command": arm_command(s)})) is None

    def test_other_description_is_refused_with_the_exact_one(self, tmp_path):
        guard = ni_guard(tmp_path)
        s = quiet_session(tmp_path)
        assert DESCRIPTION in decide(guard, arm_payload(s, description="watch my runs"))

    def test_a_script_other_than_the_guards_is_refused(self, tmp_path):
        guard = ni_guard(tmp_path)
        s = quiet_session(tmp_path)
        cmd = arm_command(s).replace(str(SENTINEL), str(tmp_path / "run_sentinel.py"))
        assert str(SENTINEL) in decide(guard, arm_payload(s, command=cmd))

    def test_anything_appended_is_refused(self, tmp_path):
        guard = ni_guard(tmp_path, five=96.0)
        s = quiet_session(tmp_path)
        assert decide(guard, arm_payload(s, command=arm_command(s) + "; ls")) is not None

    def test_resume_of_a_run_this_session_does_not_have_is_refused(self, tmp_path):
        guard = ni_guard(tmp_path)
        s = session(tmp_path)
        assert "wf_nope" in decide(guard, arm_payload(s, "--resume", "wf_nope"))

    def test_resume_of_one_of_its_runs_is_allowed(self, tmp_path):
        guard = ni_guard(tmp_path)
        s = session(tmp_path, live=False)
        write_run_record(Path(s["session_dir"]), s["run_id"], "failed")
        assert decide(guard, arm_payload(s, "--resume", s["run_id"])) is None


# --- a Workflow call needs a live sentinel -----------------------------------------

class TestWorkflowNeedsALiveSentinel:
    WF = {"script": "export const meta = {name: 'x'}"}

    def test_refused_without_one_and_told_the_exact_arm_call(self, tmp_path):
        guard = ni_guard(tmp_path)
        s = quiet_session(tmp_path)
        reason = decide(guard, payload(s, "Workflow", self.WF))
        assert arm_command(s) in reason and "run_in_background: true" in reason and DESCRIPTION in reason

    def test_allowed_with_a_live_one(self, tmp_path):
        guard = ni_guard(tmp_path)
        s = quiet_session(tmp_path)
        live_sentinel(guard, s)
        assert decide(guard, payload(s, "Workflow", self.WF)) is None

    def test_a_dead_one_does_not_count(self, tmp_path):
        guard = ni_guard(tmp_path)
        s = quiet_session(tmp_path)
        (guard / "sentinels").mkdir()
        (guard / "sentinels" / "sess-q.json").write_text(json.dumps(
            {"pid": 999999, "session_id": "sess-q", "state": "watching", "heartbeat_at": time.time()}))
        assert decide(guard, payload(s, "Workflow", self.WF)) is not None

    def test_a_hung_one_does_not_count(self, tmp_path):
        guard = ni_guard(tmp_path)
        s = quiet_session(tmp_path)
        proc = sleeper()
        (guard / "sentinels").mkdir()
        (guard / "sentinels" / "sess-q.json").write_text(json.dumps(
            {"pid": proc.pid, "session_id": "sess-q", "state": "watching", "heartbeat_at": time.time() - 900}))
        reason = decide(guard, payload(s, "Workflow", self.WF))
        proc.kill()
        assert arm_command(s) in reason

    def test_not_required_when_never_idle_is_off(self, tmp_path):
        guard = ni_guard(tmp_path, cfg_extra={"never_idle": False})
        s = quiet_session(tmp_path)
        assert decide(guard, payload(s, "Workflow", self.WF)) is None


# --- one workflow run at a time, machine-wide ---------------------------------------

class TestOneRunAtATime:
    WF = {"script": "export const meta = {name: 'x'}"}

    def test_launch_refused_while_another_sessions_run_is_in_flight(self, tmp_path):
        guard = ni_guard(tmp_path)
        other = session(tmp_path / "o", session_id="sess-other", run_id="wf_busy")
        proc = sleeper()
        (guard / "sentinels").mkdir()
        (guard / "sentinels" / "sess-other.json").write_text(json.dumps(
            {"pid": proc.pid, "session_id": "sess-other", "session_dir": other["session_dir"], "state": "watching",
             "heartbeat_at": time.time()}))
        s = quiet_session(tmp_path)
        live_sentinel(guard, s)
        reason = decide(guard, payload(s, "Workflow", self.WF))
        proc.kill()
        assert "sess-other" in reason and "wf_busy" in reason

    def test_launch_allowed_once_that_run_has_ended(self, tmp_path):
        guard = ni_guard(tmp_path)
        other = session(tmp_path / "o", session_id="sess-other", run_id="wf_done")
        record = write_run_record(Path(other["session_dir"]), "wf_done", "completed")
        later = time.time() + 5
        os.utime(record, (later, later))
        (guard / "sentinels").mkdir()
        (guard / "sentinels" / "sess-other.json").write_text(json.dumps(
            {"pid": 999999, "session_id": "sess-other", "session_dir": other["session_dir"], "state": "exited",
             "heartbeat_at": time.time() - 900}))
        s = quiet_session(tmp_path)
        live_sentinel(guard, s)
        assert decide(guard, payload(s, "Workflow", self.WF)) is None

    def test_second_launch_from_the_same_session_is_refused(self, tmp_path):
        guard = ni_guard(tmp_path)
        s = session(tmp_path, run_id="wf_first")
        live_sentinel(guard, s)
        assert "wf_first" in decide(guard, payload(s, "Workflow", self.WF))


# --- resumes go through the launch floor (RC12), and a refusal leaves a wake marker --

class TestResumeFloor:
    def _resume(self, s):
        return payload(s, "Workflow", {"scriptPath": "/x.js", "resumeFromRunId": s["run_id"]})

    def _failed_run_session(self, tmp_path):
        s = session(tmp_path, live=False)
        write_run_record(Path(s["session_dir"]), s["run_id"], "failed")
        return s

    def test_resume_below_the_floor_without_a_standby_is_refused(self, tmp_path):
        guard = ni_guard(tmp_path, five=85.0)
        s = self._failed_run_session(tmp_path)
        live_sentinel(guard, s)
        assert "headroom" in decide(guard, self._resume(s))

    def test_the_refusal_leaves_a_marker_naming_the_run_for_the_sentinel(self, tmp_path):
        guard = ni_guard(tmp_path, five=85.0)
        s = self._failed_run_session(tmp_path)
        live_sentinel(guard, s)
        decide(guard, self._resume(s))
        marker = json.loads((guard / "sentinels" / f"{s['session_id']}.denied.json").read_text())
        assert (marker["resume_run"], marker["decision"]) == (s["run_id"], "deny-headroom")

    def test_resume_below_the_floor_with_a_standby_switches_and_is_allowed(self, tmp_path):
        rows = {"1": cswap_row(85.0, 30.0), "2": cswap_row(10.0, 20.0)}
        guard = ni_guard(tmp_path, five=85.0, rows=rows)
        s = self._failed_run_session(tmp_path)
        live_sentinel(guard, s)
        assert decide(guard, self._resume(s)) is None
        assert wait_for(lambda: ["switch", "2", "--json"] in calls_of(tmp_path), 10)


# --- room per scope; the 2026-10-11 trap -----------------------------------------------

def trap_rows(a1_five=4.0, a1_seven=88.0):
    return {"1": cswap_row(a1_five, a1_seven, seven_reset_in=7 * HOUR, scoped=[("Fable", 40.0)]),
            "2": cswap_row(0.0, 83.0, seven_reset_in=29 * HOUR, scoped=[("Fable", 100.0)])}


def run_session(tmp_path: Path, models: list, caller: int = 0) -> dict:
    """A session with a live run whose in-flight agents ran on `models` (one agent each);
    agent `caller` holds TID."""
    s = session(tmp_path, agents_started=len(models), agents_done=0)
    for i, model in enumerate(models):
        agent_transcript(s["run_dir"] / f"agent-a{i}.jsonl", time.time() - 300 + i, model,
                         [TID] if i == caller else [f"toolu_other_{i}"])
    return s


class TestTheTrapIsClosed:
    def test_weekly_near_its_reset_does_not_pause_the_run(self, tmp_path):
        guard = ni_guard(tmp_path, five=4.0, seven=88.0, seven_reset_in=7 * HOUR, rows=trap_rows())
        s = run_session(tmp_path, [OPUS])
        assert decide(guard, payload(s, "Bash", tool_use_id=TID)) is None
        assert not (guard / "pause_episode.json").exists()

    def test_weekly_near_its_reset_still_stops_at_the_hard_ceiling(self, tmp_path):
        guard = ni_guard(tmp_path, five=4.0, seven=97.5, seven_reset_in=7 * HOUR,
                         rows=trap_rows(a1_seven=97.5))
        s = run_session(tmp_path, [OPUS])
        assert decide(guard, payload(s, "Bash", tool_use_id=TID)) is not None

    def test_opus_work_over_the_line_switches_to_the_fable_exhausted_account(self, tmp_path):
        guard = ni_guard(tmp_path, five=89.0, rows=trap_rows(a1_five=89.0), cfg_extra=NO_RESERVE)
        s = run_session(tmp_path, [OPUS, OPUS])
        assert decide(guard, payload(s, "Bash", tool_use_id=TID)) is None
        assert wait_for(lambda: ["switch", "2", "--json"] in calls_of(tmp_path), 10)
        assert "decision=allow-standby-switch" in decisions(guard)

    def test_no_switch_onto_it_while_fable_work_is_in_flight(self, tmp_path):
        guard = ni_guard(tmp_path, five=89.0, rows=trap_rows(a1_five=89.0))
        s = run_session(tmp_path, [OPUS, FABLE])
        assert decide(guard, payload(s, "Bash", tool_use_id=TID)) is None      # running before the line
        time.sleep(1.0)
        assert calls_of(tmp_path) == []
        assert "decision=allow-inflight" in (guard / "attribution.log").read_text()

    def test_no_switch_while_the_daemon_folds_fable_in(self, tmp_path):
        guard = ni_guard(tmp_path, five=89.0, rows=trap_rows(a1_five=89.0), settings={"model": "Fable"})
        s = run_session(tmp_path, [OPUS])
        decide(guard, payload(s, "Bash", tool_use_id=TID))
        time.sleep(1.0)
        assert calls_of(tmp_path) == []

    def test_hard_ceiling_with_a_standby_switches_and_stops_this_call(self, tmp_path):
        rows = {"1": cswap_row(98.0, 30.0), "2": cswap_row(10.0, 20.0)}
        guard = ni_guard(tmp_path, five=98.0, rows=rows)
        s = run_session(tmp_path, [OPUS])
        reason = decide(guard, payload(s, "Bash", tool_use_id=TID))
        assert "switching to account 2" in reason
        assert wait_for(lambda: ["switch", "2", "--json"] in calls_of(tmp_path), 10)


# --- whose call it is: the CLI tags a subagent's call with agent_id, the parent's with none ----
# 2026-10-14 21:57-22:06: the parent (Opus) was refused three times during an Opus run as "model
# unknown, so every model allowance counts" over a spent Fable weekly - the CLI writes the parent's
# tool_use to its transcript only after the hook, so attribution never finds a parent call.

def fable_spent_rows() -> dict:
    """The active account: five-hour and weekly with room, Fable weekly over the line; the other
    account's Fable allowance is spent too, so nothing is a switch target for Fable work."""
    return {"1": cswap_row(69.0, 78.0, scoped=[("Fable", 92.0)]),
            "2": cswap_row(0.0, 40.0, scoped=[("Fable", 95.0)])}


def parent_run_session(tmp_path: Path, parent_model: str) -> dict:
    """A live run with one Opus agent (holding TID) under a parent whose last turn ran on parent_model."""
    s = session(tmp_path, parent_model=parent_model, agents_started=1, agents_done=0)
    agent_transcript(s["run_dir"] / "agent-a0.jsonl", time.time() - 300, OPUS, [TID])
    return s


def denial_marker(guard: Path, s: dict) -> Path:
    marker = guard / "sentinels" / f"{s['session_id']}.denied.json"
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(json.dumps({"at": time.time() - 60, "decision": "deny", "tool": "Bash",
                                  "resume_run": None, "models": None}))
    return marker


class TestTheParentsOwnCall:
    def test_an_opus_parent_is_allowed_during_a_run_when_only_fable_is_spent(self, tmp_path):
        guard = ni_guard(tmp_path, five=69.0, seven=78.0, rows=fable_spent_rows())
        s = parent_run_session(tmp_path, OPUS)
        assert decide(guard, payload(s, "Bash", tool_use_id="toolu_parent_1")) is None

    def test_a_fable_parent_is_refused_there(self, tmp_path):
        guard = ni_guard(tmp_path, five=69.0, seven=78.0, rows=fable_spent_rows())
        s = parent_run_session(tmp_path, FABLE)
        reason = decide(guard, payload(s, "Bash", tool_use_id="toolu_parent_1"))
        assert "this work (Fable)" in reason

    def test_a_call_naming_an_agent_no_transcript_holds_stays_bound_by_every_allowance(self, tmp_path):
        guard = ni_guard(tmp_path, five=69.0, seven=78.0, rows=fable_spent_rows())
        s = parent_run_session(tmp_path, OPUS)
        reason = decide(guard, payload(s, "Bash", tool_use_id="toolu_lost_1", agent_id="a9"))
        assert "model unknown" in reason

    def test_the_parents_allowed_call_during_a_run_clears_its_earlier_room_refusal(self, tmp_path):
        guard = ni_guard(tmp_path, rows={"1": cswap_row(10.0, 30.0, scoped=[("Fable", 20.0)]),
                                         "2": cswap_row(0.0, 40.0, scoped=[("Fable", 20.0)])})
        s = parent_run_session(tmp_path, OPUS)
        marker = denial_marker(guard, s)
        assert decide(guard, payload(s, "Bash", tool_use_id="toolu_parent_1")) is None
        assert "cleared_at" in json.loads(marker.read_text())

    def test_an_agents_allowed_call_does_not_clear_the_parents_refusal(self, tmp_path):
        guard = ni_guard(tmp_path, rows={"1": cswap_row(10.0, 30.0, scoped=[("Fable", 20.0)]),
                                         "2": cswap_row(0.0, 40.0, scoped=[("Fable", 20.0)])})
        s = parent_run_session(tmp_path, OPUS)
        marker = denial_marker(guard, s)
        assert decide(guard, payload(s, "Bash", tool_use_id=TID, agent_id="a0")) is None
        assert "cleared_at" not in json.loads(marker.read_text())


def reserve_rows(a1_seven: float = 76.0) -> dict:
    """The active account's weekly past the 75% reserve (scarce: 3 days to its reset); the other
    account at 80% weekly, past it too, so no switch target for autonomous work."""
    return {"1": cswap_row(5.0, a1_seven, scoped=[("Fable", 20.0)]),
            "2": cswap_row(0.0, 80.0, scoped=[("Fable", 20.0)])}


class TestWeeklyReserveAtTheGate:
    def test_the_parents_call_during_a_run_past_the_reserve_is_paused_and_says_why(self, tmp_path):
        guard = ni_guard(tmp_path, five=5.0, seven=76.0, rows=reserve_rows())
        s = parent_run_session(tmp_path, OPUS)
        reason = decide(guard, payload(s, "Bash", tool_use_id="toolu_parent_1"))
        assert "pause line 75%" in reason and "weekly reserve" in reason

    def test_the_parent_with_no_run_in_flight_keeps_the_pause_line(self, tmp_path):
        guard = ni_guard(tmp_path, five=5.0, seven=80.0, rows=reserve_rows(80.0))
        s = quiet_session(tmp_path)
        assert decide(guard, payload(s, "Bash")) is None

    def test_a_workflow_launch_past_the_reserve_is_refused_naming_it(self, tmp_path):
        guard = ni_guard(tmp_path, five=5.0, seven=76.0, rows=reserve_rows())
        s = quiet_session(tmp_path)
        live_sentinel(guard, s)
        reason = decide(guard, payload(s, "Workflow", {"script": "export const meta = {name: 'x'}"}))
        assert "not enough headroom" in reason and "weekly reserve" in reason


# --- batches the gate can count; limits freeze a run instead of thinning it ------------

def fan_out_session(tmp_path: Path, n: int, died: int | None = None) -> dict:
    """A live run with n agents started 100 s apart (a0 first); agent `died` died on the
    five-hour limit 50 s after it started (its journal line says failed)."""
    s = session(tmp_path, agents_started=n, agents_done=0)
    base = time.time() - 600
    journal = [{"type": "launched"}]
    for i in range(n):
        tail = (limit_entry(base + 100 * i + 50),) if i == died else ()
        agent_transcript(s["run_dir"] / f"agent-a{i}.jsonl", base + 100 * i, OPUS, [f"toolu_a{i}"], tail=tail)
        journal.append({"type": "started", "agentId": f"a{i}", "label": f"agent {i}", "phase": "P"})
    journal += [{"type": "failed", "key": "v2:x", "agentId": f"a{i}"} for i in range(n) if i == died]
    (s["run_dir"] / "journal.jsonl").write_text("".join(json.dumps(x) + "\n" for x in journal))
    return s


class TestBatchCap:
    def test_agents_beyond_the_cap_are_refused_on_their_first_call(self, tmp_path):
        guard = ni_guard(tmp_path, cfg_extra={"max_agents_in_flight": 4})
        s = fan_out_session(tmp_path, 6)
        reason = decide(guard, payload(s, "Bash", tool_use_id="toolu_a4"))
        assert "NEW agent" in reason and "4" in reason

    def test_agents_within_the_cap_run(self, tmp_path):
        guard = ni_guard(tmp_path, cfg_extra={"max_agents_in_flight": 4})
        s = fan_out_session(tmp_path, 6)
        assert decide(guard, payload(s, "Bash", tool_use_id="toolu_a3")) is None

    def test_cap_zero_disables_it(self, tmp_path):
        guard = ni_guard(tmp_path, cfg_extra={"max_agents_in_flight": 0})
        s = fan_out_session(tmp_path, 6)
        assert decide(guard, payload(s, "Bash", tool_use_id="toolu_a5")) is None


class TestLimitEventFreezesTheRun:
    def test_agent_started_after_another_died_on_the_limit_is_refused(self, tmp_path):
        guard = ni_guard(tmp_path)
        s = fan_out_session(tmp_path, 3, died=0)        # a0 died at base+50; a1 started base+100
        reason = decide(guard, payload(s, "Bash", tool_use_id="toolu_a1"))
        assert "NEW agent" in reason and "limit" in reason

    def test_agent_started_before_the_death_continues(self, tmp_path):
        guard = ni_guard(tmp_path)
        s = fan_out_session(tmp_path, 3, died=1)        # a1 died at base+150; a0 started at base
        assert decide(guard, payload(s, "Bash", tool_use_id="toolu_a0")) is None

    def test_resume_after_the_run_ended_lifts_the_freeze(self, tmp_path):
        guard = ni_guard(tmp_path)
        s = fan_out_session(tmp_path, 3, died=0)
        record = write_run_record(Path(s["session_dir"]), s["run_id"], "failed")
        ended = time.time() - 450                         # after a0 died (-550), before a2 started (-400)
        os.utime(record, (ended, ended))
        assert decide(guard, payload(s, "Bash", tool_use_id="toolu_a2")) is None


# --- what the paused parent is told ---------------------------------------------------

class TestParentIsToldHowItWakes:
    def test_parent_with_a_live_sentinel_is_told_it_wakes_it(self, tmp_path):
        guard = ni_guard(tmp_path, five=96.0)
        s = quiet_session(tmp_path)
        proc = live_sentinel(guard, s)
        reason = decide(guard, payload(s, "Bash"))
        assert f"sentinel (pid {proc.pid})" in reason and "# usage-guard-sentinel" not in reason

    def test_parent_without_one_is_handed_the_arm_call(self, tmp_path):
        guard = ni_guard(tmp_path, five=96.0)
        s = quiet_session(tmp_path)
        assert arm_command(s, "--paused") in decide(guard, payload(s, "Bash"))

    def test_messages_name_the_scope_and_never_the_cli_wording(self, tmp_path):
        guard = ni_guard(tmp_path, five=4.0, seven=91.0, rows={
            "1": cswap_row(4.0, 91.0, scoped=[("Fable", 40.0)]),
            "2": cswap_row(0.0, 95.0, scoped=[("Fable", 100.0)])})
        s = quiet_session(tmp_path)
        reason = decide(guard, payload(s, "Bash"))
        assert "seven_day" in reason and "Fable" in reason and "monthly" not in reason

    def test_room_the_running_daemon_would_undo_is_named_with_the_owner_action(self, tmp_path):
        guard = ni_guard(tmp_path, five=96.0, rows={"1": cswap_row(96.0, 30.0, scoped=[("Fable", 20.0)]),
                                                    "2": cswap_row(0.0, 30.0, scoped=[("Fable", 100.0)])},
                         settings={"model": "Fable"})
        s = quiet_session(tmp_path)
        reason = decide(guard, payload(s, "Bash"))
        assert "All cswap accounts are at their limits" not in reason
        assert "account 2" in reason and "--apply-cswap" in reason

    def test_all_full_names_when_the_first_account_frees(self, tmp_path):
        guard = ni_guard(tmp_path, five=96.0, rows={"1": cswap_row(96.0, 30.0, five_reset_in=4 * HOUR),
                                                    "2": cswap_row(100.0, 30.0, five_reset_in=HOUR)})
        s = quiet_session(tmp_path)
        frees = time.strftime("%H:%M", time.localtime(time.time() + HOUR))
        reason = decide(guard, payload(s, "Bash"))
        assert "no account has room" in reason and "account 2" in reason and frees in reason
