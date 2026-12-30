"""Never idle, fix round 4 (verification round 3): the sentinel's findings.

From the round-3 refuter (run records 20261011_never_idle verify_refute_r3.md), moved here from
scratch/refute/test_refute_r3.py, plus the paths its tests did not cover, and the round-3 test verifier's N3
(verify_tests_r3.md):
  F1 - the wake without a readable probe was judged on the guard's own snapshot - which a probe that cannot be
       read freezes - while its report cited cswap's reading: the active account's core windows now come from
       cswap's reading whenever it is fresh and newer than the snapshot, and the report names the reading the
       room was judged on;
  F2 - one run at a time saw another session's run only while it wrote (30 min): a run of another session that
       may still be running (no end, an agent inside a long tool call) keeps this session's sentinel waiting;
  F3 - any pause episode ended a quiet run: only an episode of a window that binds the run's unfinished work,
       in effect when the run last wrote, does;
  F4 - the --paused want outlived the pause: a call of the session's parent the gate lets through after the arm
       cancels it, as it cancels a room refusal;
  N3 - a probe the parser cannot read is reported by the outside check (idle_check.py), not only logged.

Real entrypoints as subprocesses, scratch guard dirs under pytest's tmp_path, fakes only at cswap's and
claude's CLIs. No conditionals in tests.
"""
from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from never_idle_lab import (
    FABLE,
    OPUS,
    PACKAGE,
    append_entries,
    assistant_entry,
    decide,
    make_probe_claude,
    output_of,
    payload,
    quiet_session,
    reap,  # noqa: F401 - fixture
    run,
    start_sentinel,
    wait_for,
    write_config,
)
from never_idle_r1_lab import (
    HOUR,
    add_run,
    cswap_row,
    fake_live_sentinel,
    guard_dir,
    model_attachment,
    new_session,
    rows_at,
)
from test_never_idle_gaps import osascript_on_path

pytestmark = pytest.mark.usefixtures("reap")

FRESH_BOTH = rows_at((10.0, 30.0), (10.0, 30.0))
IDLE_CHECK = PACKAGE / "idle_check.py"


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


def died_run(s: dict, run_id: str = "wf_r") -> None:
    add_run(s, run_id, [{"id": "a0", "model": OPUS, "died": "usage_limit_reached"}], status="failed")


def quiet_run(s: dict, run_id: str = "wf_long") -> dict:
    """A run with no end record whose one agent is inside a tool call (its last entry is the tool_use)."""
    return add_run(s, run_id, [{"id": "a0", "model": OPUS, "tool_use_ids": ["toolu_long"]}], status=None)


BLIND_CLAUDE_SRC = '''#!/usr/bin/env python3
"""A claude CLI that works (exit 0, success) but carries the rate-limit information in a shape the probe's
parser does not know."""
import json, pathlib, sys
HERE = pathlib.Path(__file__).resolve().parent
with open(HERE / "claude_calls.jsonl", "a") as f:
    f.write(json.dumps({"argv": sys.argv[1:]}) + "\\n")
print('{"type":"system","subtype":"init"}')
print(json.dumps({"type": "rate_limit_status", "windows": [{"name": "five_hour", "used": 0.99}]}))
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


# --- F1: the unread-probe wake is judged on the newest reading, and names it -------------------------------------

def frozen_snapshot_guard(tmp_path: Path, active_five: float, **cfg_extra) -> Path:
    """The guard's snapshot: five_hour 10 %, captured two hours ago (frozen since the probe stopped giving a
    reading). cswap's reading of the active account 1, 30 s old: five_hour `active_five`; account 2 at 99 %."""
    rows = {"1": cswap_row(active_five, 30.0), "2": cswap_row(99.0, 30.0)}
    guard = guard_dir(tmp_path, 10.0, 30.0, rows=rows,
                      cfg_extra=dict({"sentinel_probe_backoff_seconds": 1}, **cfg_extra))
    state = json.loads((guard / "state.json").read_text())
    state["captured_at"] = time.time() - 2 * HOUR
    (guard / "state.json").write_text(json.dumps(state))
    return guard


class TestF1TheUnreadProbeWakeIsJudgedOnTheNewestReading:
    def test_a_blind_probe_does_not_wake_the_session_when_cswaps_newer_reading_shows_no_room(self, tmp_path):
        guard = frozen_snapshot_guard(tmp_path, active_five=99.0)
        config_with(guard, claude_bin=str(blind_claude(tmp_path)))
        s = new_session(tmp_path)
        proc = start_sentinel(guard, s)
        assert watching(guard, s)
        died_run(s)
        assert not ended(proc, 12), ("woke into a five-hour window at 99 % on cswap's fresh reading, judged on a "
                                     "two-hour-old snapshot:\n" + output_of(proc))

    def test_three_failed_probes_do_not_wake_the_session_when_cswaps_newer_reading_shows_no_room(self, tmp_path):
        guard = frozen_snapshot_guard(tmp_path, active_five=99.0, sentinel_probe_fail_exit_count=3,
                                      sentinel_probe_fail_exit_seconds=1.5)
        failing_bin, _ = make_probe_claude(tmp_path, fail=True, name="failing_claude")
        config_with(guard, claude_bin=str(failing_bin))
        s = new_session(tmp_path)
        proc = start_sentinel(guard, s)
        assert watching(guard, s)
        died_run(s)
        assert not ended(proc, 12), "woke after 3 failed probes although cswap's reading says 99 %:\n" + output_of(proc)

    def test_control_a_blind_probe_wakes_the_session_when_cswaps_newer_reading_shows_room(self, tmp_path):
        guard = frozen_snapshot_guard(tmp_path, active_five=10.0)
        config_with(guard, claude_bin=str(blind_claude(tmp_path)))
        s = new_session(tmp_path)
        proc = start_sentinel(guard, s)
        assert watching(guard, s)
        died_run(s)
        assert ended(proc, 15), sentinel_log(guard)[-600:]
        head = output_of(proc).splitlines()[0]
        assert ("room per cswap's reading of account 1" in head, "WAKE UP" in output_of(proc)) == (True, True), \
            output_of(proc)

    def test_the_report_names_the_guard_snapshot_when_that_is_the_newer_reading_it_was_judged_on(self, tmp_path):
        guard = guard_dir(tmp_path, 10.0, 30.0, rows=rows_at((10.0, 30.0), (10.0, 30.0)),
                          cfg_extra={"sentinel_probe_backoff_seconds": 1})
        config_with(guard, claude_bin=str(blind_claude(tmp_path)))      # snapshot: now; cswap's reading: 30 s old
        s = new_session(tmp_path)
        proc = start_sentinel(guard, s)
        assert watching(guard, s)
        died_run(s)
        assert ended(proc, 15), sentinel_log(guard)[-600:]
        head = output_of(proc).splitlines()[0]
        assert ("room per the guard's snapshot" in head, "room per cswap's reading" in head) == (True, False), head


# --- F2: another session's run that may still be running ----------------------------------------------------------

class TestF2AnotherSessionsQuietRunKeepsTheSentinelWaiting:
    def test_the_sentinel_does_not_wake_its_session_to_resume_next_to_another_sessions_quiet_run(self, tmp_path):
        guard = guard_dir(tmp_path, 10.0, 30.0, rows=FRESH_BOTH, cfg_extra={"workflow_live_window_seconds": 2})
        a = new_session(tmp_path / "a", session_id="sess-a")
        b = new_session(tmp_path / "b", session_id="sess-b")
        fake_live_sentinel(guard, a)
        quiet_run(a)
        time.sleep(2.5)                                     # a's agent is inside its tool call: nothing is written
        proc = start_sentinel(guard, b)
        assert watching(guard, b)
        died_run(b)
        assert not ended(proc, 10), "woke sess-b to resume next to sess-a's quiet run:\n" + output_of(proc)


# --- F3: only an episode that explains the silence ends a quiet run ------------------------------------------------

def episode(guard: Path, window: str, started_ago: float = 600.0) -> None:
    now = time.time()
    (guard / "pause_episode.json").write_text(json.dumps({
        "started_at": now - started_ago, "window": window, "resets_at": now + 5 * HOUR,
        "windows": {window: {"started_at": now - started_ago, "resets_at": now + 5 * HOUR}}}))


class TestF3OnlyARelevantPauseEpisodeEndsAQuietRun:
    def stale_guard(self, tmp_path: Path) -> Path:
        return guard_dir(tmp_path, 10.0, 30.0, rows=FRESH_BOTH,
                         cfg_extra={"workflow_live_window_seconds": 1, "sentinel_stale_run_seconds": 3})

    def test_a_quiet_opus_run_is_not_ended_by_a_fable_weekly_episode(self, tmp_path):
        guard = self.stale_guard(tmp_path)
        episode(guard, "seven_day_fable")
        s = new_session(tmp_path)
        proc = start_sentinel(guard, s)
        assert watching(guard, s)
        quiet_run(s)
        assert not ended(proc, 10), "declared a running Opus agent's run ended on a Fable-weekly episode:\n" + output_of(proc)

    def test_a_quiet_run_is_not_ended_by_an_episode_that_started_after_its_last_write(self, tmp_path):
        guard = self.stale_guard(tmp_path)
        s = new_session(tmp_path)
        proc = start_sentinel(guard, s)
        assert watching(guard, s)
        quiet_run(s)
        time.sleep(1.5)
        episode(guard, "five_hour", started_ago=0.0)     # a later line on another call: it does not explain the silence
        assert not ended(proc, 10), output_of(proc)

    def test_control_a_quiet_run_is_ended_by_an_episode_of_a_window_its_work_draws_on(self, tmp_path):
        guard = self.stale_guard(tmp_path)
        episode(guard, "five_hour")
        s = new_session(tmp_path)
        proc = start_sentinel(guard, s)
        assert watching(guard, s)
        quiet_run(s)
        assert ended(proc, 20), sentinel_log(guard)[-600:]
        assert "run wf_long stopped writing" in output_of(proc), output_of(proc)


# --- F4: the --paused want ends when the session works again ---------------------------------------------------

class TestF4ThePausedWantAfterTheOwnerContinues:
    def paused(self, tmp_path: Path) -> tuple:
        guard = guard_dir(tmp_path, 10.0, 30.0, rows=rows_at((10.0, 30.0), (10.0, 30.0), a1_fable=100.0,
                                                               a2_fable=100.0))
        s = quiet_session(tmp_path, parent_model=FABLE)
        proc = start_sentinel(guard, s, "--paused")
        assert watching(guard, s)
        assert not ended(proc, 4), output_of(proc)                     # no Fable room anywhere: it waits
        return guard, s, proc

    def test_a_session_that_works_again_on_another_model_is_not_woken_for_its_old_pause(self, tmp_path):
        guard, s, proc = self.paused(tmp_path)
        append_entries(Path(s["main_transcript"]), model_attachment(OPUS, time.time()),
                       assistant_entry(OPUS, time.time() + 0.5))      # the owner switched to Opus and works on
        assert decide(guard, payload(s, "Bash")) is None               # the gate lets the Opus call through
        assert not ended(proc, 10), "woke a session that works again, for its old pause:\n" + output_of(proc)

    def test_control_a_refused_call_keeps_the_pause_and_the_session_wakes_when_fable_room_returns(self, tmp_path):
        guard, s, proc = self.paused(tmp_path)
        assert decide(guard, payload(s, "Bash")) is not None           # still on Fable: refused
        rows = rows_at((10.0, 30.0), (10.0, 30.0), a1_fable=40.0, a2_fable=100.0, age=0.0)
        (guard / "cswap" / "cache" / "usage.json").write_text(json.dumps({"schemaVersion": 2, "accounts": rows}))
        assert ended(proc, 15) and "WAKE UP" in output_of(proc), sentinel_log(guard)[-600:]


# --- N3: the outside check reports a probe the parser cannot read ------------------------------------------------

def outside_check(tmp_path: Path, guard: Path) -> tuple:
    env, log = osascript_on_path(tmp_path)
    proc = run(IDLE_CHECK, "", guard, extra_env=env)
    return proc.returncode, (log.read_text().splitlines() if log.exists() else [])


class TestN3TheOutsideCheckReportsABlindProbe:
    def test_a_probe_the_parser_cannot_read_is_reported(self, tmp_path):
        guard = guard_dir(tmp_path, 10.0, 30.0, rows=FRESH_BOTH, cfg_extra={"sentinel_probe_backoff_seconds": 1})
        config_with(guard, claude_bin=str(blind_claude(tmp_path)))
        s = new_session(tmp_path)
        proc = start_sentinel(guard, s)
        assert watching(guard, s)
        died_run(s)
        assert ended(proc, 15), sentinel_log(guard)[-600:]
        code, notes = outside_check(tmp_path, guard)
        assert (code, len(notes), "probe" in " ".join(notes)) == (1, 1, True), notes

    def test_control_a_readable_probe_leaves_the_outside_check_quiet(self, tmp_path):
        guard = guard_dir(tmp_path, 10.0, 30.0, rows=FRESH_BOTH, cfg_extra={"sentinel_probe_backoff_seconds": 1})
        s = new_session(tmp_path)
        proc = start_sentinel(guard, s)
        assert watching(guard, s)
        died_run(s)
        assert ended(proc, 15), sentinel_log(guard)[-600:]
        assert outside_check(tmp_path, guard) == (0, [])
