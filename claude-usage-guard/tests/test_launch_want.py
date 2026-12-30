"""A queued launch (2026-11-01): a NEW workflow to start at the first room.

The owner's wf49 was queued for account 1's weekly reset (23:00). The session armed the sentinel with
--paused at 19:01 and kept working; the gate cleared that want on the session's next allowed call (by design:
a session that works is not paused), the sentinel then waited for nothing, and nobody woke the session at
23:00 - the run started at 23:19 when the owner asked. --launch <workflow script> is the want for this:
the session's own work does not clear it, a run of the session started after the arm ends it, and the
sentinel wakes the session when there is room for a launch, naming the script. room.py shows what every
sentinel waits for, so one that waits for nothing is visible.

Real entrypoints as subprocesses, scratch guard dirs under pytest's tmp_path, fakes only at cswap's and
claude's CLIs. No conditionals in tests.
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest

from never_idle_lab import (
    OPUS,
    ROOM,
    arm_payload,
    decide,
    make_probe_claude,
    output_of,
    payload,
    reap,  # noqa: F401 - fixture
    registry_entry,
    run,
    start_sentinel,
    wait_for,
    write_state,
)
from never_idle_r1_lab import HOUR, add_run, new_session, rows_at
from test_research_cap import cap_guard

pytestmark = pytest.mark.usefixtures("reap")


def ended(proc, timeout: float) -> bool:
    return bool(wait_for(lambda: proc.poll() is not None, timeout))


def watching(guard: Path, s: dict) -> bool:
    return bool(wait_for(lambda: registry_entry(guard, s["session_id"]).get("state") == "watching", 10))


def wants_text(guard: Path, s: dict) -> str:
    return " | ".join(registry_entry(guard, s["session_id"]).get("wants") or [])


def sentinel_log(guard: Path) -> str:
    p = guard / "sentinel.log"
    return p.read_text() if p.exists() else ""


def queued_script(tmp_path: Path) -> Path:
    p = tmp_path / "repo" / "wf49_queued.js"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("export const meta = {name: 'queued'}\nconst r = await agent('x', {label: 'x'})\n")
    return p


def capped_out(tmp_path: Path) -> Path:
    """Both accounts at 96 % weekly: over the research cap (94 %), so no room for a launch; the owner's
    chats still run (threshold and hard ceiling 100 %)."""
    return cap_guard(tmp_path, 10.0, 96.0, other=(10.0, 96.0))


def reset_account_1(tmp_path: Path, guard: Path) -> None:
    """Account 1's weekly window resets: fresh cswap rows, a fresh snapshot, and the probe reads it."""
    make_probe_claude(tmp_path, five=0.0, seven=0.0)
    rows = rows_at((0.0, 0.0), (10.0, 96.0), age=0.0)
    (guard / "cswap" / "cache" / "usage.json").write_text(json.dumps({"schemaVersion": 2, "accounts": rows}))
    write_state(guard, {"five_hour": {"used_percentage": 0.0, "resets_at": time.time() + 5 * HOUR},
                        "seven_day": {"used_percentage": 0.0, "resets_at": time.time() + 7 * 24 * HOUR}})


class TestTheLaunchArm:
    def test_an_arm_naming_an_existing_workflow_script_is_accepted(self, tmp_path):
        guard = capped_out(tmp_path)
        s = new_session(tmp_path)
        assert decide(guard, arm_payload(s, "--launch", str(queued_script(tmp_path)))) is None

    def test_an_arm_naming_a_missing_script_is_refused_and_says_so(self, tmp_path):
        guard = capped_out(tmp_path)
        s = new_session(tmp_path)
        reason = decide(guard, arm_payload(s, "--launch", str(tmp_path / "repo" / "gone.js"))) or ""
        assert ("--launch" in reason, "does not exist" in reason) == (True, True), reason

    def test_an_arm_naming_a_file_that_is_not_a_workflow_script_is_refused(self, tmp_path):
        guard = capped_out(tmp_path)
        s = new_session(tmp_path)
        notes = tmp_path / "repo" / "notes.md"
        notes.parent.mkdir(parents=True, exist_ok=True)
        notes.write_text("# notes\n")
        reason = decide(guard, arm_payload(s, "--launch", str(notes))) or ""
        assert ("--launch" in reason, ".js" in reason) == (True, True), reason

    def test_the_backstop_takes_no_launch(self, tmp_path):
        guard = capped_out(tmp_path)
        s = new_session(tmp_path)
        reason = decide(guard, arm_payload(s, "--backstop", "--launch", str(queued_script(tmp_path)))) or ""
        assert "backstop takes no" in reason, reason


class TestTheLaunchWant:
    def test_the_session_working_does_not_clear_it_and_it_wakes_the_session_at_the_first_room(self, tmp_path):
        guard = capped_out(tmp_path)
        s = new_session(tmp_path)
        script = queued_script(tmp_path)
        proc = start_sentinel(guard, s, "--launch", str(script))
        assert watching(guard, s)
        assert decide(guard, payload(s, "Bash")) is None              # the owner's chat goes on: let through
        assert not ended(proc, 4), output_of(proc)                     # no room for a launch: it waits
        assert str(script) in wants_text(guard, s), sentinel_log(guard)[-800:]
        reset_account_1(tmp_path, guard)
        assert ended(proc, 20), sentinel_log(guard)[-800:]
        assert ("WAKE UP" in output_of(proc), str(script) in output_of(proc)) == (True, True), output_of(proc)

    def test_control_the_paused_want_is_cleared_by_the_same_call(self, tmp_path):
        guard = capped_out(tmp_path)
        s = new_session(tmp_path)
        proc = start_sentinel(guard, s, "--paused")
        assert watching(guard, s)
        assert decide(guard, payload(s, "Bash")) is None
        assert wait_for(lambda: wants_text(guard, s) == "", 10), wants_text(guard, s)
        reset_account_1(tmp_path, guard)
        assert not ended(proc, 6), output_of(proc)

    def test_a_run_the_session_starts_after_the_arm_ends_it(self, tmp_path):
        guard = capped_out(tmp_path)
        s = new_session(tmp_path)
        script = queued_script(tmp_path)
        start_sentinel(guard, s, "--launch", str(script))
        assert watching(guard, s)
        assert wait_for(lambda: str(script) in wants_text(guard, s), 10), sentinel_log(guard)[-800:]
        add_run(s, "wf_launched", [{"id": "a1", "model": OPUS}], status=None, started_ago=5.0)
        assert wait_for(lambda: str(script) not in wants_text(guard, s), 10), wants_text(guard, s)

    def test_control_a_run_from_before_the_arm_does_not_end_it(self, tmp_path):
        guard = capped_out(tmp_path)
        s = new_session(tmp_path)
        add_run(s, "wf_old", [{"id": "a1", "model": OPUS, "done": True}], status="completed", started_ago=7200.0)
        script = queued_script(tmp_path)
        start_sentinel(guard, s, "--launch", str(script))
        assert watching(guard, s)
        time.sleep(3)
        assert str(script) in wants_text(guard, s), sentinel_log(guard)[-800:]


class TestRoomShowsWhatEachSentinelWaitsFor:
    def _entries(self, guard: Path) -> None:
        reg = guard / "sentinels"
        reg.mkdir(parents=True, exist_ok=True)
        for sid, wants in (("sess-idle", []), ("sess-queued", ["armed to launch workflow /x/wf49.js at the first room"])):
            (reg / f"{sid}.json").write_text(json.dumps(
                {"pid": os.getpid(), "session_id": sid, "role": "sentinel", "state": "watching",
                 "heartbeat_at": time.time(), "wants": wants}))

    def line(self, out: str, sid: str) -> str:
        return next((ln for ln in out.splitlines() if sid in ln), "")

    def test_the_status_names_each_sentinels_wants_and_an_empty_one_waits_for_nothing(self, tmp_path):
        guard = capped_out(tmp_path)
        self._entries(guard)
        out = run(ROOM, "", guard).stdout
        assert ("waiting for: nothing" in self.line(out, "sess-idle"),
                "waiting for: armed to launch workflow /x/wf49.js" in self.line(out, "sess-queued")) == (True, True), out

    def test_the_sentinel_listing_names_them_too(self, tmp_path):
        guard = capped_out(tmp_path)
        self._entries(guard)
        out = run(ROOM, "", guard, "--sentinels").stdout
        assert ("waiting for: nothing" in self.line(out, "sess-idle"),
                "waiting for: armed to launch" in self.line(out, "sess-queued")) == (True, True), out
