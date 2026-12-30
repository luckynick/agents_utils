"""idle_check.py after verification round 1 (verify_refute_r1.md F3).

Fix-bug protocol: the tests not marked "control" failed against the build of 2026-10-12 04:37.
The outside check reported a dead sentinel only while its run was in flight; the moment that
run ended the entry stopped being a problem - which is when a wake-up was needed. A killed
sentinel plus a run ending on a limit is the 2026-10-11 06:11 shape, and nobody was told.
"""
from __future__ import annotations

import json
import time
from pathlib import Path

from never_idle_lab import PACKAGE, run
from never_idle_r1_lab import OPUS, add_run, append_entries, assistant_entry, guard_dir, limit_entry, new_session
from test_never_idle_gaps import osascript_on_path

IDLE_CHECK = PACKAGE / "idle_check.py"
HOUR = 3600.0


def dead_sentinel(guard: Path, s: dict, heartbeat_at: float) -> None:
    """The registry still says 'watching', but the process is gone (killed, crashed)."""
    (guard / "sentinels").mkdir(parents=True, exist_ok=True)
    (guard / "sentinels" / f"{s['session_id']}.json").write_text(json.dumps(
        {"pid": 999999, "session_id": s["session_id"], "session_dir": s["session_dir"], "state": "watching",
         "heartbeat_at": heartbeat_at, "started_at": heartbeat_at - 600}))


def check(tmp_path: Path, guard: Path) -> tuple:
    env, log = osascript_on_path(tmp_path)
    proc = run(IDLE_CHECK, "", guard, extra_env=env)
    return proc.returncode, (log.read_text().splitlines() if log.exists() else [])


class TestADeadSentinelWhoseRunEnded:
    def test_a_run_that_ended_after_it_died_and_whose_notification_turn_died_is_reported(self, tmp_path):
        guard = guard_dir(tmp_path)
        s = new_session(tmp_path)
        dead_sentinel(guard, s, time.time() - 30 * 60)
        run_ = add_run(s, "wf_x-01", [{"id": "o0", "model": OPUS, "died": "usage_limit_reached"}])   # ended now
        append_entries(Path(s["main_transcript"]), limit_entry(run_["record"].stat().st_mtime + 1,
                                                               resets_at=time.time() + HOUR))
        code, notes = check(tmp_path, guard)
        assert (code, len(notes)) == (1, 1)

    def test_a_run_that_ended_after_it_died_with_no_turn_at_all_is_reported_after_the_grace(self, tmp_path):
        guard = guard_dir(tmp_path, cfg_extra={"sentinel_completed_grace_seconds": 1})
        s = new_session(tmp_path)
        dead_sentinel(guard, s, time.time() - 30 * 60)
        add_run(s, "wf_x-01", [{"id": "o0", "model": OPUS, "died": "usage_limit_reached"}])
        time.sleep(1.5)                                   # past the grace, with no turn at all
        code, notes = check(tmp_path, guard)
        assert (code, len(notes)) == (1, 1)

    def test_the_refuters_shape_dead_sentinel_run_ended_and_the_sessions_last_turn_a_limit_death(self, tmp_path):
        guard = guard_dir(tmp_path)
        s = new_session(tmp_path)
        dead_sentinel(guard, s, time.time() - 30 * 60)
        append_entries(Path(s["main_transcript"]), limit_entry(time.time() - 60, resets_at=time.time() + HOUR))
        add_run(s, "wf_x-01", [{"id": "o0", "model": OPUS, "died": "usage_limit_reached"}])
        code, notes = check(tmp_path, guard)
        assert (code, len(notes)) == (1, 1)

    def test_control_quiet_when_the_session_had_a_working_turn_after_the_run_ended(self, tmp_path):
        guard = guard_dir(tmp_path)
        s = new_session(tmp_path)
        dead_sentinel(guard, s, time.time() - 30 * 60)
        run_ = add_run(s, "wf_x-01", [{"id": "o0", "model": OPUS, "died": "usage_limit_reached"}])
        append_entries(Path(s["main_transcript"]), assistant_entry(OPUS, run_["record"].stat().st_mtime + 5))
        assert check(tmp_path, guard) == (0, [])

    def test_control_quiet_for_a_run_that_ended_before_it_died(self, tmp_path):
        guard = guard_dir(tmp_path)
        s = new_session(tmp_path)
        add_run(s, "wf_x-01", [{"id": "o0", "model": OPUS, "died": "usage_limit_reached"}])
        dead_sentinel(guard, s, time.time() + 60)        # its last heartbeat came after the run's end
        assert check(tmp_path, guard)[0] == 0


class TestADeadSentinelWhoseSessionsTurnDied:
    def test_a_limit_death_of_the_session_after_it_died_is_reported(self, tmp_path):
        guard = guard_dir(tmp_path)
        s = new_session(tmp_path)
        dead_sentinel(guard, s, time.time() - 30 * 60)
        append_entries(Path(s["main_transcript"]), limit_entry(time.time() - 60, resets_at=time.time() + HOUR))
        code, notes = check(tmp_path, guard)
        assert (code, len(notes)) == (1, 1)
