"""The backstop sentinel (verify round 1, verify_tests_r1.md F5).

A background command's exit is the only thing that reliably gives an idle session a turn,
and the sentinel's exit is spent once. When the turn it gives dies - the session process has
not picked up the account cswap/the guard switched to (40 s - 6 min seen), an API error - or
never comes, nothing re-arms: in the replay of 2026-10-11 with a 360 s pickup lag, nothing
resumed by 08:30. The backstop is a second zero-token background process of the session,
armed once (`--backstop`), that outlives the sentinel's wake-ups: when the sentinel woke the
session and the session has had no usable turn since, it waits for room (longer, for the
credential pickup) and wakes the session once more, pointing it at the sentinel's report.

Fix-bug protocol: every test here, except those marked "control", failed against the build
of 2026-10-12 04:37 (there was no backstop: the arm with --backstop was refused, the gate
did not ask for one, nothing woke a session after a dead wake-up turn, and a sentinel started
with --backstop was an ordinary sentinel that registered as the session's sentinel).
"""
from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path

import pytest

from never_idle_lab import (
    arm_command,
    arm_payload,
    decide,
    output_of,
    payload,
    reap,  # noqa: F401 - fixture
    start_sentinel,
    wait_for,
)
from never_idle_r1_lab import (
    HOUR,
    OPUS,
    append_entries,
    assistant_entry,
    fake_live_sentinel,
    guard_dir,
    limit_entry,
    new_session,
)

pytestmark = pytest.mark.usefixtures("reap")
WF = {"script": "export const meta = {name: 'x'}"}
ON = {"sentinel_backstop": True, "backstop_settle_seconds": 2, "backstop_grace_seconds": 3}


def ended(proc, timeout: float) -> bool:
    return bool(wait_for(lambda: proc.poll() is not None, timeout))


def backstop_entry(guard: Path, s: dict) -> dict:
    p = guard / "sentinels" / f"{s['session_id']}.backstop.json"
    return json.loads(p.read_text()) if p.exists() else {}


def armed_backstop(guard: Path, s: dict) -> bool:
    return bool(wait_for(lambda: backstop_entry(guard, s).get("state") == "watching", 10))


def primary_woke(guard: Path, s: dict, at: float) -> None:
    """The session's sentinel woke it at `at` (its exit; its report is kept)."""
    d = guard / "sentinels"
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{s['session_id']}.json").write_text(json.dumps(
        {"pid": 999999, "session_id": s["session_id"], "session_dir": s["session_dir"], "state": "exited",
         "exited_at": at, "heartbeat_at": at, "started_at": at - 600}))
    (d / f"{s['session_id']}.report.txt").write_text("usage-guard sentinel: WAKE UP - run wf_x failed\n")


def live_backstop_entry(guard: Path, s: dict) -> subprocess.Popen:
    proc = subprocess.Popen(["sleep", "120"])
    (guard / "sentinels").mkdir(parents=True, exist_ok=True)
    (guard / "sentinels" / f"{s['session_id']}.backstop.json").write_text(json.dumps(
        {"pid": proc.pid, "session_id": s["session_id"], "session_dir": s["session_dir"], "state": "watching",
         "heartbeat_at": time.time() + 600, "started_at": time.time() - 60, "role": "backstop"}))
    return proc


class TestTheGateAsksForTheBackstop:
    def test_a_workflow_call_without_a_backstop_is_refused_with_its_arm_call(self, tmp_path):
        guard = guard_dir(tmp_path, cfg_extra=ON)
        s = new_session(tmp_path)
        fake_live_sentinel(guard, s)
        reason = decide(guard, payload(s, "Workflow", WF)) or ""
        assert arm_command(s, "--backstop") in reason

    def test_the_backstop_arm_is_allowed_while_paused(self, tmp_path):
        guard = guard_dir(tmp_path, five=96.0, cfg_extra=ON)
        s = new_session(tmp_path)
        assert decide(guard, payload(s, "Bash")) is not None
        assert decide(guard, arm_payload(s, "--backstop")) is None

    def test_control_a_backstop_arm_that_also_waits_for_a_run_is_refused(self, tmp_path):
        guard = guard_dir(tmp_path, cfg_extra=ON)
        s = new_session(tmp_path)
        assert decide(guard, arm_payload(s, "--backstop", "--paused")) is not None

    def test_control_with_both_armed_the_workflow_call_passes(self, tmp_path):
        guard = guard_dir(tmp_path, cfg_extra=ON)
        s = new_session(tmp_path)
        fake_live_sentinel(guard, s)
        live_backstop_entry(guard, s)
        assert decide(guard, payload(s, "Workflow", WF)) is None

    def test_control_switched_off_it_is_not_asked_for(self, tmp_path):
        guard = guard_dir(tmp_path, cfg_extra=dict(ON, sentinel_backstop=False))
        s = new_session(tmp_path)
        fake_live_sentinel(guard, s)
        assert decide(guard, payload(s, "Workflow", WF)) is None


class TestTheBackstopWakesAfterADeadWakeUp:
    def test_the_wake_up_turn_died_so_it_wakes_the_session_again(self, tmp_path):
        guard = guard_dir(tmp_path, cfg_extra=ON)
        s = new_session(tmp_path)
        woke = time.time() - 30
        primary_woke(guard, s, woke)
        append_entries(Path(s["main_transcript"]), limit_entry(woke + 5, resets_at=time.time() + HOUR))
        proc = start_sentinel(guard, s, "--backstop")
        assert ended(proc, 20) and proc.returncode == 0
        out = output_of(proc)
        assert f"{s['session_id']}.report.txt" in out and "--backstop" in out

    def test_no_turn_at_all_after_the_wake_up_wakes_it_after_the_grace(self, tmp_path):
        guard = guard_dir(tmp_path, cfg_extra=ON)
        s = new_session(tmp_path)
        primary_woke(guard, s, time.time())
        proc = start_sentinel(guard, s, "--backstop")
        assert not ended(proc, 2)
        assert ended(proc, 20) and proc.returncode == 0

    def test_it_stays_armed_after_waking(self, tmp_path):
        guard = guard_dir(tmp_path, cfg_extra=ON)
        s = new_session(tmp_path)
        woke = time.time() - 30
        primary_woke(guard, s, woke)
        append_entries(Path(s["main_transcript"]), limit_entry(woke + 5, resets_at=time.time() + HOUR))
        proc = start_sentinel(guard, s, "--backstop")
        assert ended(proc, 20)
        assert backstop_entry(guard, s).get("state") == "exited"

    def test_a_wake_up_turn_that_worked_needs_nothing(self, tmp_path):
        guard = guard_dir(tmp_path, cfg_extra=ON)
        s = new_session(tmp_path)
        woke = time.time() - 30
        primary_woke(guard, s, woke)
        append_entries(Path(s["main_transcript"]), assistant_entry(OPUS, woke + 5))
        proc = start_sentinel(guard, s, "--backstop")
        assert armed_backstop(guard, s)
        assert not ended(proc, 6), output_of(proc)

    def test_a_live_sentinel_needs_nothing(self, tmp_path):
        guard = guard_dir(tmp_path, cfg_extra=ON)
        s = new_session(tmp_path)
        fake_live_sentinel(guard, s)
        proc = start_sentinel(guard, s, "--backstop")
        assert armed_backstop(guard, s)
        assert not ended(proc, 6), output_of(proc)

    def test_it_waits_for_room(self, tmp_path):
        guard = guard_dir(tmp_path, five=99.0, cfg_extra=ON)
        s = new_session(tmp_path)
        woke = time.time() - 30
        primary_woke(guard, s, woke)
        append_entries(Path(s["main_transcript"]), limit_entry(woke + 5, resets_at=time.time() + HOUR))
        proc = start_sentinel(guard, s, "--backstop")
        assert not ended(proc, 6), output_of(proc)


class TestTheSentinelsReportNamesTheBackstop:
    def test_a_report_tells_the_session_to_arm_a_backstop_when_none_is_live(self, tmp_path):
        guard = guard_dir(tmp_path, cfg_extra=ON)
        s = new_session(tmp_path)
        proc = start_sentinel(guard, s, "--paused")
        assert ended(proc, 15) and proc.returncode == 0
        assert arm_command(s, "--backstop") in output_of(proc)
