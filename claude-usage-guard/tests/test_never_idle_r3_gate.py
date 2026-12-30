"""Never idle, fix round 4 (verification round 3): the gate's findings.

From the round-3 refuter (run records 20261011_never_idle verify_refute_r3.md), moved here from
scratch/refute/test_refute_r3.py, plus the paths its tests did not cover:
  F1 - the gate judged the active account on its own snapshot even when cswap's reading of that account was
       fresh and newer (a probe that cannot be read freezes the snapshot for up to a day): a Workflow launch
       was allowed at a real 99 %;
  F2 - one run at a time saw another session's run only while it wrote (workflow_live_window_seconds): a run
       with no end that wrote within sentinel_stale_run_seconds may still be running (an agent inside a long
       tool call), in any session - unless the registry knows that session's process is gone.

Real entrypoints as subprocesses, scratch guard dirs under pytest's tmp_path, fakes only at cswap's and
claude's CLIs. No conditionals in tests.
"""
from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path

import pytest

from never_idle_lab import (
    OPUS,
    decide,
    payload,
    reap,  # noqa: F401 - fixture
)
from never_idle_r1_lab import (
    HOUR,
    add_run,
    cswap_row,
    fake_live_sentinel,
    guard_dir,
    new_session,
    rows_at,
)

pytestmark = pytest.mark.usefixtures("reap")

FRESH_BOTH = rows_at((10.0, 30.0), (10.0, 30.0))
LAUNCH = {"script": "export const meta = {name: 'x'}"}


def decisions(guard: Path) -> str:
    p = guard / "never_idle.log"
    return p.read_text() if p.exists() else ""


def quiet_run(s: dict, run_id: str = "wf_long") -> dict:
    """A run with no end record whose one agent is inside a tool call (its last entry is the tool_use)."""
    return add_run(s, run_id, [{"id": "a0", "model": OPUS, "tool_use_ids": ["toolu_long"]}], status=None)


# --- F1: the newer reading of the active account decides ---------------------------------------------------------

def snapshot_and_reading(tmp_path: Path, snapshot_age: float, active_five: float) -> Path:
    """The guard's snapshot of account 1: five_hour 10 %, `snapshot_age` s old. cswap's reading of account 1,
    30 s old: five_hour `active_five`; account 2 at 99 % (no switch target)."""
    rows = {"1": cswap_row(active_five, 30.0), "2": cswap_row(99.0, 30.0)}
    guard = guard_dir(tmp_path, 10.0, 30.0, rows=rows)
    state = json.loads((guard / "state.json").read_text())
    state["captured_at"] = time.time() - snapshot_age
    (guard / "state.json").write_text(json.dumps(state))
    return guard


class TestF1TheNewerReadingOfTheActiveAccountDecides:
    def test_a_launch_is_refused_when_cswaps_newer_reading_shows_99_percent(self, tmp_path):
        guard = snapshot_and_reading(tmp_path, snapshot_age=2 * HOUR, active_five=99.0)
        s = new_session(tmp_path)
        fake_live_sentinel(guard, s)
        reason = decide(guard, payload(s, "Workflow", LAUNCH, tool_use_id="toolu_wf"))
        assert reason is not None, "a Workflow launch allowed at five_hour 99 % (cswap, 30 s old) on a 2 h old snapshot"

    def test_control_the_snapshot_decides_when_it_is_the_newer_reading(self, tmp_path):
        guard = snapshot_and_reading(tmp_path, snapshot_age=0.0, active_five=99.0)
        s = new_session(tmp_path)
        fake_live_sentinel(guard, s)
        assert decide(guard, payload(s, "Workflow", LAUNCH, tool_use_id="toolu_wf")) is None, decisions(guard)


# --- F2: one run at a time sees a run that may still be running, in any session -------------------------------------

def dead_pid() -> int:
    p = subprocess.Popen(["true"])
    p.wait()
    return p.pid


class TestF2OneRunAtATimeAndAQuietRun:
    def two_sessions(self, tmp_path: Path, live: bool) -> tuple:
        """Session a (armed) with a run inside a long tool call; session b armed."""
        guard = guard_dir(tmp_path, 10.0, 30.0, rows=FRESH_BOTH, cfg_extra={"workflow_live_window_seconds": 2})
        a = new_session(tmp_path / "a", session_id="sess-a")
        b = new_session(tmp_path / "b", session_id="sess-b")
        fake_live_sentinel(guard, a)
        fake_live_sentinel(guard, b)
        quiet_run(a)
        time.sleep(0.0 if live else 2.5)                     # the agent's tool call runs on, nothing is written
        return guard, a, b

    def test_a_launch_from_another_session_is_refused_while_that_run_may_still_be_running(self, tmp_path):
        guard, a, b = self.two_sessions(tmp_path, live=False)
        reason = decide(guard, payload(b, "Workflow", LAUNCH, tool_use_id="toolu_b")) or ""
        assert ("one workflow run at a time" in reason, "wf_long" in reason, "may still be running" in reason) \
            == (True, True, True), f"{reason!r}\n{decisions(guard)}"

    def test_control_the_same_launch_is_refused_while_that_run_is_writing(self, tmp_path):
        guard, a, b = self.two_sessions(tmp_path, live=True)
        reason = decide(guard, payload(b, "Workflow", LAUNCH, tool_use_id="toolu_b")) or ""
        assert "one workflow run at a time" in reason, decisions(guard)

    def test_a_new_launch_of_the_same_session_is_refused_while_its_other_run_may_still_be_running(self, tmp_path):
        guard, a, b = self.two_sessions(tmp_path, live=False)
        reason = decide(guard, payload(a, "Workflow", LAUNCH, tool_use_id="toolu_a")) or ""
        assert ("wf_long" in reason, "may still be running" in reason) == (True, True), f"{reason!r}\n{decisions(guard)}"

    def test_a_quiet_run_of_a_session_whose_process_is_gone_does_not_block_another_session(self, tmp_path):
        guard, a, b = self.two_sessions(tmp_path, live=False)
        entry = guard / "sentinels" / "sess-a.json"
        entry.write_text(json.dumps(dict(json.loads(entry.read_text()), session_pid=dead_pid())))
        assert decide(guard, payload(b, "Workflow", LAUNCH, tool_use_id="toolu_b")) is None, decisions(guard)
