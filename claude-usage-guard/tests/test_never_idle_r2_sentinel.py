"""Never idle, fix round 3 (verification round 2): the sentinel's findings.

From the round-2 refuter (run records 20261011_never_idle verify_refute_r2.md), moved here
from scratch/refute/test_refute_r2.py once green, plus the paths its tests did not cover:
  F1 - the sentinel's exit needed a probe it could read, with no bound: a probe whose CLI call works but whose
       output the parser cannot read exits at once; probes that keep failing exit once they have failed
       sentinel_probe_fail_exit_count times over sentinel_probe_fail_exit_seconds; both with a report that
       says the turn may die and the backstop wakes the session again;
  F3 - a run that only went quiet (an agent inside a long tool call) is not an ended run; a quiet run is
       ended only with a limit event in it (or a pause episode), after sentinel_stale_run_seconds;
  F4 - the sentinel's switch-and-wake (its gate side is in test_never_idle_r2_gate.py).

Real entrypoints as subprocesses, scratch guard dirs under pytest's tmp_path, fakes only at cswap's and
claude's CLIs. No conditionals in tests.
"""
from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from never_idle_lab import (
    OPUS,
    make_probe_claude,
    output_of,
    reap,  # noqa: F401 - fixture
    start_sentinel,
    wait_for,
    write_config,
)
from never_idle_r1_lab import (
    add_run,
    guard_dir,
    new_session,
    rows_at,
)
from never_idle_r2_lab import working_fable_run

pytestmark = pytest.mark.usefixtures("reap")

FRESH_BOTH = rows_at((10.0, 30.0), (10.0, 30.0))


def ended(proc, timeout: float) -> bool:
    return bool(wait_for(lambda: proc.poll() is not None, timeout))


def watching(guard: Path, s: dict) -> bool:
    def state():
        p = guard / "sentinels" / f"{s['session_id']}.json"
        return json.loads(p.read_text()).get("state") == "watching" if p.exists() else False
    return bool(wait_for(state, 10))


def sentinel_log(guard: Path) -> str:
    p = guard / "sentinel.log"
    return p.read_text() if p.exists() else ""


def config_with(guard: Path, **extra) -> None:
    cfg = json.loads((guard / "config.json").read_text())
    cfg.update(extra)
    write_config(guard, cfg)


# --- F1: the probe is bounded --------------------------------------------------------------------------------

BLIND_CLAUDE_SRC = '''#!/usr/bin/env python3
"""A claude CLI that works - it answers and reports success - but carries the rate-limit information in a
shape the probe's parser does not know."""
import json, pathlib, sys
HERE = pathlib.Path(__file__).resolve().parent
with open(HERE / "claude_calls.jsonl", "a") as f:
    f.write(json.dumps({"argv": sys.argv[1:]}) + "\\n")
print('{"type":"system","subtype":"init"}')
print(json.dumps({"type": "rate_limit_status", "windows": [{"name": "five_hour", "used": 0.05}]}))
print('{"type":"assistant","message":{"content":[{"type":"text","text":"ok"}]}}')
print('{"type":"result","subtype":"success","is_error":false,"result":"ok"}')
sys.exit(0)
'''


def blind_claude(tmp_path: Path) -> Path:
    d = tmp_path / "blind_claude"
    d.mkdir(exist_ok=True)
    b = d / "claude"
    b.write_text(BLIND_CLAUDE_SRC)
    b.chmod(0o755)
    return b


def died_run(s: dict) -> None:
    add_run(s, "wf_r", [{"id": "a0", "model": OPUS, "died": "usage_limit_reached"}], status="failed")


class TestF1AProbeTheParserCannotReadDoesNotKeepTheSessionIdle:
    def test_a_run_does_not_sit_idle_with_room_everywhere_because_the_probe_parser_is_blind(self, tmp_path):
        guard = guard_dir(tmp_path, 10.0, 30.0, rows=FRESH_BOTH, cfg_extra={"sentinel_probe_backoff_seconds": 1})
        config_with(guard, claude_bin=str(blind_claude(tmp_path)))
        s = new_session(tmp_path)
        proc = start_sentinel(guard, s)
        assert watching(guard, s)
        died_run(s)
        assert ended(proc, 15), sentinel_log(guard)[-600:]

    def test_its_report_says_the_turn_may_die_and_the_backstop_wakes_the_session_again(self, tmp_path):
        guard = guard_dir(tmp_path, 10.0, 30.0, rows=FRESH_BOTH, cfg_extra={"sentinel_probe_backoff_seconds": 1})
        config_with(guard, claude_bin=str(blind_claude(tmp_path)))
        s = new_session(tmp_path)
        proc = start_sentinel(guard, s)
        assert watching(guard, s)
        died_run(s)
        assert ended(proc, 15)
        head = output_of(proc).splitlines()[0]
        assert ("could not read" in head, "this turn may die - the backstop wakes you again" in head,
                "WAKE UP" in output_of(proc)) == (True, True, True), output_of(proc)

    def test_control_the_same_run_wakes_the_session_without_that_warning_when_the_probe_can_be_read(self, tmp_path):
        guard = guard_dir(tmp_path, 10.0, 30.0, rows=FRESH_BOTH, cfg_extra={"sentinel_probe_backoff_seconds": 1})
        s = new_session(tmp_path)
        proc = start_sentinel(guard, s)
        assert watching(guard, s)
        died_run(s)
        assert ended(proc, 15)
        assert ("WAKE UP" in output_of(proc), "this turn may die" in output_of(proc)) == (True, False)


class TestF1ProbesThatKeepFailingAreBounded:
    def failing(self, tmp_path: Path, over_seconds: float) -> tuple:
        guard = guard_dir(tmp_path, 10.0, 30.0, rows=rows_at((10.0, 30.0), (10.0, 30.0)),   # read 30 s ago, now
                          cfg_extra={"sentinel_probe_backoff_seconds": 1, "sentinel_probe_fail_exit_count": 3,
                                     "sentinel_probe_fail_exit_seconds": over_seconds})
        failing_bin, _ = make_probe_claude(tmp_path, fail=True, name="failing_claude")
        config_with(guard, claude_bin=str(failing_bin))
        # the snapshot stopped moving when the probe began to fail; cswap's reading (30 s old) is newer - the
        # reading the room is judged on and the report names (verification round 3, refute F1)
        state = json.loads((guard / "state.json").read_text())
        (guard / "state.json").write_text(json.dumps(dict(state, captured_at=time.time() - 120)))
        s = new_session(tmp_path)
        proc = start_sentinel(guard, s)
        assert watching(guard, s)
        died_run(s)
        return guard, proc

    def test_three_failed_probes_over_the_bound_wake_the_session_with_room_on_cswaps_reading(self, tmp_path):
        guard, proc = self.failing(tmp_path, 1.5)       # probes >= 1 s apart: the third spans >= 2 s
        assert ended(proc, 20), sentinel_log(guard)[-600:]
        head = output_of(proc).splitlines()[0]
        assert ("failed 3 times" in head, "cswap's reading" in head,
                "this turn may die - the backstop wakes you again" in head) == (True, True, True), output_of(proc)

    def test_control_failed_probes_inside_the_bound_keep_the_sentinel_waiting(self, tmp_path):
        guard, proc = self.failing(tmp_path, 600)
        assert not ended(proc, 8), output_of(proc)


# --- F3: a quiet run is not an ended run ---------------------------------------------------------------------

class TestF3AQuietRunIsNotAnEndedRun:
    def test_an_agent_in_a_long_tool_call_does_not_wake_the_session(self, tmp_path):
        guard = guard_dir(tmp_path, 10.0, 30.0, rows=FRESH_BOTH, cfg_extra={"workflow_live_window_seconds": 2})
        s = new_session(tmp_path)
        add_run(s, "wf_long", [{"id": "a0", "model": OPUS}], status=None)          # running, no record
        proc = start_sentinel(guard, s)
        assert watching(guard, s)
        assert not ended(proc, 8), output_of(proc)

    def test_a_quiet_run_with_no_limit_event_is_not_ended_even_after_the_stale_window(self, tmp_path):
        guard = guard_dir(tmp_path, 10.0, 30.0, rows=FRESH_BOTH,
                          cfg_extra={"workflow_live_window_seconds": 1, "sentinel_stale_run_seconds": 3})
        s = new_session(tmp_path)
        add_run(s, "wf_long", [{"id": "a0", "model": OPUS}], status=None)
        proc = start_sentinel(guard, s)
        assert watching(guard, s)
        assert not ended(proc, 8), output_of(proc)

    def test_a_quiet_run_whose_agent_died_on_a_limit_is_ended_after_the_stale_window(self, tmp_path):
        guard = guard_dir(tmp_path, 10.0, 30.0, rows=FRESH_BOTH,
                          cfg_extra={"workflow_live_window_seconds": 1, "sentinel_stale_run_seconds": 3})
        s = new_session(tmp_path)
        add_run(s, "wf_dead", [{"id": "a0", "model": OPUS, "died": "usage_limit_reached"}], status=None)
        proc = start_sentinel(guard, s)
        assert watching(guard, s)
        assert ended(proc, 20), sentinel_log(guard)[-600:]
        assert ("WAKE UP" in output_of(proc), "run wf_dead" in output_of(proc)) == (True, True), output_of(proc)


# --- F4: the sentinel switches to the account with Fable room and wakes ---------------------------------------

class TestF4TheSentinelSwitchesAndWakes:
    def test_the_sentinel_switches_to_the_account_with_fable_room_and_wakes(self, tmp_path):
        guard = guard_dir(tmp_path, 10.0, 30.0, rows=rows_at((10.0, 30.0), (10.0, 30.0), a1_fable=100.0,
                                                               a2_fable=40.0))
        s = new_session(tmp_path)
        proc = start_sentinel(guard, s)
        assert watching(guard, s)
        working_fable_run(s, "wf_f", [time.time() - 20, time.time() - 10])
        assert ended(proc, 25) and "account 2 has room" in output_of(proc), output_of(proc)
