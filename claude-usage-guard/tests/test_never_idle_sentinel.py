"""run_sentinel.py: the wake-up that cannot be forgotten.

A background command's exit is the only thing that reliably gives an idle session a turn,
and a turn on an exhausted ACTIVE account dies (forensics 2026-10-11 section 12). So the
sentinel exits only when the session has something to do (a run ended without a usable
parent turn, the parent was refused, or it was armed to wait) AND the active account has
room for the parent's and the runs' models - switching first when the room is elsewhere,
probing once before it exits. These tests run the real process with --poll 1 against a
scratch guard dir; the fakes are cswap's CLI and claude's (the probe).
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from never_idle_lab import (
    FABLE,
    GATE,
    NI,
    OPUS,
    SENTINEL,
    agent_transcript,
    append_entries,
    assistant_entry,
    cswap_calls,
    cswap_row,
    env_for,
    limit_entry,
    make_fake_cswap,
    make_probe_claude,
    output_of,
    payload,
    quiet_session,
    reap,  # noqa: F401 - fixture
    registry_entry,
    run,
    session,
    start_sentinel,
    wait_for,
    write_config,
    write_cswap,
    write_run_record,
)

pytestmark = pytest.mark.usefixtures("reap")
HOUR = 3600.0


def write_snapshot(guard: Path, five: float, seven: float = 30.0, account: str = "1",
                   five_reset_in: float = 3 * HOUR) -> None:
    guard.mkdir(parents=True, exist_ok=True)
    (guard / "state.json").write_text(json.dumps({
        "captured_at": time.time(), "source": "probe", "cswap_account": account,
        "windows": {"five_hour": {"used_percentage": five, "resets_at": time.time() + five_reset_in},
                    "seven_day": {"used_percentage": seven, "resets_at": time.time() + 4 * 24 * HOUR}}}))


def sentinel_guard(tmp_path: Path, five: float = 10.0, probe_fails: bool = False, rows: dict | None = None,
                   active: str = "1", cfg_extra: dict | None = None) -> Path:
    guard = tmp_path / "guard"
    cswap_bin, _ = make_fake_cswap(tmp_path, guard / "cswap")
    probe_bin, _ = make_probe_claude(tmp_path, five=5.0, seven=20.0, fail=probe_fails)
    write_config(guard, dict(NI, cswap_bin=str(cswap_bin), claude_bin=str(probe_bin), **(cfg_extra or {})))
    write_snapshot(guard, five, account=active)
    if rows is not None:
        write_cswap(guard, active, rows, settings={"threshold": 97.0})
    return guard


def probe_calls(tmp_path: Path) -> int:
    p = tmp_path / "fake_probe_claude" / "claude_calls.jsonl"
    return len(p.read_text().splitlines()) if p.exists() else 0


def watching(guard: Path, s: dict) -> bool:
    return bool(wait_for(lambda: registry_entry(guard, s["session_id"]).get("state") == "watching", 10))


def armed(guard: Path, s: dict) -> bool:
    live = ("watching", "waiting", "switching", "probing")
    return bool(wait_for(lambda: registry_entry(guard, s["session_id"]).get("state") in live, 10))


def ended(proc, timeout: float) -> bool:
    return bool(wait_for(lambda: proc.poll() is not None, timeout))


def failed_run(s: dict, died_model: str = OPUS) -> Path:
    """The session's run ends now: one agent died on the five-hour limit, record says failed."""
    agent_transcript(s["run_dir"] / "agent-a0.jsonl", time.time() - 300, died_model, ["toolu_x"],
                     tail=(limit_entry(time.time() - 5, resets_at=time.time() + 2 * HOUR),))
    return write_run_record(Path(s["session_dir"]), s["run_id"], "failed")


class TestRegistry:
    def test_it_registers_and_keeps_a_heartbeat(self, tmp_path):
        guard = sentinel_guard(tmp_path)
        s = quiet_session(tmp_path)
        proc = start_sentinel(guard, s)
        assert watching(guard, s)
        first = registry_entry(guard, s["session_id"])["heartbeat_at"]
        assert wait_for(lambda: registry_entry(guard, s["session_id"])["heartbeat_at"] > first, 5)
        assert registry_entry(guard, s["session_id"])["pid"] == proc.pid


class TestWakesForAnEndedRun:
    def test_failed_run_with_room_wakes_the_session_with_the_next_steps(self, tmp_path):
        guard = sentinel_guard(tmp_path)
        s = session(tmp_path, live=False)
        proc = start_sentinel(guard, s)
        assert watching(guard, s)
        failed_run(s)
        assert ended(proc, 15) and proc.returncode == 0
        out = output_of(proc)
        assert s["run_id"] in out and "failed" in out and "five-hour" in out
        assert "resumeFromRunId" in out and "# usage-guard-sentinel" in out and "room.py --batch" in out

    def test_it_probes_the_account_once_before_waking(self, tmp_path):
        guard = sentinel_guard(tmp_path)
        s = session(tmp_path, live=False)
        proc = start_sentinel(guard, s)
        assert watching(guard, s)
        failed_run(s)
        assert ended(proc, 15)
        assert probe_calls(tmp_path) == 1

    def test_its_report_is_kept_and_its_entry_says_exited(self, tmp_path):
        guard = sentinel_guard(tmp_path)
        s = session(tmp_path, live=False)
        proc = start_sentinel(guard, s)
        assert watching(guard, s)
        failed_run(s)
        assert ended(proc, 15)
        report = (guard / "sentinels" / f"{s['session_id']}.report.txt").read_text()
        assert s["run_id"] in report and registry_entry(guard, s["session_id"])["state"] == "exited"

    def test_completed_run_the_parent_saw_does_not_wake(self, tmp_path):
        guard = sentinel_guard(tmp_path)
        s = session(tmp_path, live=False)
        proc = start_sentinel(guard, s)
        assert watching(guard, s)
        write_run_record(Path(s["session_dir"]), s["run_id"], "completed")
        append_entries(Path(s["main_transcript"]), assistant_entry(OPUS, time.time() + 1))
        assert not ended(proc, 4)

    def test_completed_run_whose_parent_turn_died_wakes(self, tmp_path):
        guard = sentinel_guard(tmp_path)
        s = session(tmp_path, live=False)
        proc = start_sentinel(guard, s)
        assert watching(guard, s)
        write_run_record(Path(s["session_dir"]), s["run_id"], "completed")
        append_entries(Path(s["main_transcript"]), limit_entry(time.time() + 1))
        assert ended(proc, 15) and "completed" in output_of(proc)

    def test_a_live_run_holds_the_wake_until_it_ends(self, tmp_path):
        guard = sentinel_guard(tmp_path)
        s = session(tmp_path)                                    # in flight, no record
        proc = start_sentinel(guard, s, "--paused")
        assert watching(guard, s)
        assert not ended(proc, 3)
        failed_run(s)
        assert ended(proc, 15) and proc.returncode == 0


class TestRoomOnTheActiveAccountFirst:
    def test_room_only_on_the_other_account_is_switched_to_before_waking(self, tmp_path):
        rows = {"1": cswap_row(100.0, 50.0), "2": cswap_row(5.0, 20.0)}
        guard = sentinel_guard(tmp_path, five=100.0, rows=rows)
        s = session(tmp_path, live=False)
        proc = start_sentinel(guard, s)
        assert watching(guard, s)
        failed_run(s)
        assert ended(proc, 20) and proc.returncode == 0
        assert ["switch", "2", "--json"] in cswap_calls(tmp_path / "fake_cswap_bin" / "cswap_calls.jsonl")
        assert "account 2" in output_of(proc)

    def test_the_switch_does_not_wait_for_a_quiet_session_only_the_wake_up_does(self, tmp_path):
        """2026-11-30 11:10: account 1's window reset while the parent was mid-turn on account 2 (at the
        research cap). The sentinel asked for no switch while the session was writing, so the parent's own
        resume at 11:12:39 was refused on the capped account. The wake-up waits for a quiet session; the
        switch must not."""
        rows = {"1": cswap_row(100.0, 50.0), "2": cswap_row(5.0, 20.0)}
        guard = sentinel_guard(tmp_path, five=100.0, rows=rows, cfg_extra={"sentinel_quiet_seconds": 3600})
        s = session(tmp_path, live=False)
        proc = start_sentinel(guard, s)
        assert watching(guard, s)
        failed_run(s)
        append_entries(Path(s["main_transcript"]), assistant_entry(OPUS, time.time()))    # the parent is mid-turn
        calls = tmp_path / "fake_cswap_bin" / "cswap_calls.jsonl"
        assert wait_for(lambda: ["switch", "2", "--json"] in cswap_calls(calls), 15)
        assert not ended(proc, 4)                                  # no wake-up into the turn that is writing

    def test_control_an_active_session_with_room_on_its_own_account_is_neither_switched_nor_woken(self, tmp_path):
        rows = {"1": cswap_row(10.0, 30.0), "2": cswap_row(5.0, 20.0)}
        guard = sentinel_guard(tmp_path, rows=rows, cfg_extra={"sentinel_quiet_seconds": 3600})
        s = session(tmp_path, live=False)
        proc = start_sentinel(guard, s)
        assert watching(guard, s)
        failed_run(s)
        append_entries(Path(s["main_transcript"]), assistant_entry(OPUS, time.time()))
        assert not ended(proc, 5)
        assert cswap_calls(tmp_path / "fake_cswap_bin" / "cswap_calls.jsonl") == []

    def test_a_session_that_goes_quiet_after_the_early_switch_is_woken_once_on_the_new_account(self, tmp_path):
        rows = {"1": cswap_row(100.0, 50.0), "2": cswap_row(5.0, 20.0)}
        guard = sentinel_guard(tmp_path, five=100.0, rows=rows, cfg_extra={"sentinel_quiet_seconds": 6})
        s = session(tmp_path, live=False)
        proc = start_sentinel(guard, s)
        assert watching(guard, s)
        failed_run(s)
        append_entries(Path(s["main_transcript"]), assistant_entry(OPUS, time.time()))
        calls = tmp_path / "fake_cswap_bin" / "cswap_calls.jsonl"
        assert wait_for(lambda: ["switch", "2", "--json"] in cswap_calls(calls), 4)    # inside the six active seconds
        assert ended(proc, 30) and proc.returncode == 0
        assert "account 2" in output_of(proc)
        assert cswap_calls(calls).count(["switch", "2", "--json"]) == 1

    def test_an_account_with_no_five_hour_limit_is_switched_to_and_the_session_woken(self, tmp_path):
        """2026-11-30 21:00: account 2 (no five-hour limit any more: its reading holds weekly windows only)
        had just reset to 0% and the sentinel still waited for account 1's five-hour reset."""
        weekly_only = cswap_row(0.0, 0.0, scoped=[("Fable", 0.0)])
        del weekly_only["lastGood"]["five_hour"]
        rows = {"1": cswap_row(100.0, 50.0), "2": weekly_only}
        guard = sentinel_guard(tmp_path, five=100.0, rows=rows, cfg_extra={"accounts_without_five_hour": ["2"]})
        s = session(tmp_path, live=False)
        proc = start_sentinel(guard, s)
        assert watching(guard, s)
        failed_run(s)
        assert ended(proc, 20) and proc.returncode == 0
        assert ["switch", "2", "--json"] in cswap_calls(tmp_path / "fake_cswap_bin" / "cswap_calls.jsonl")

    def test_all_accounts_full_wakes_after_the_first_reset_not_before(self, tmp_path):
        rows = {"1": cswap_row(100.0, 50.0, five_reset_in=2 * HOUR), "2": cswap_row(100.0, 40.0, five_reset_in=5.0)}
        guard = sentinel_guard(tmp_path, five=100.0, rows=rows)
        s = session(tmp_path, live=False)
        proc = start_sentinel(guard, s)
        assert watching(guard, s)
        t0 = time.time()
        failed_run(s)
        assert ended(proc, 25) and proc.returncode == 0
        assert time.time() - t0 >= 3.5

    def test_a_failed_probe_keeps_it_waiting_and_says_why(self, tmp_path):
        guard = sentinel_guard(tmp_path, probe_fails=True)
        s = session(tmp_path, live=False)
        proc = start_sentinel(guard, s)
        assert watching(guard, s)
        failed_run(s)
        assert not ended(proc, 4)
        assert "probe failed" in (guard / "sentinel.log").read_text()

    def test_fable_runs_wait_for_fable_room(self, tmp_path):
        rows = {"1": cswap_row(10.0, 30.0, scoped=[("Fable", 100.0)], seven_reset_in=40 * HOUR),
                "2": cswap_row(90.0, 30.0, scoped=[("Fable", 10.0)])}
        guard = sentinel_guard(tmp_path, rows=rows)
        s = session(tmp_path, live=False)
        agent_transcript(s["run_dir"] / "agent-a0.jsonl", time.time() - 7200, FABLE, ["toolu_f"])
        write_run_record(Path(s["session_dir"]), s["run_id"], "failed")
        proc = start_sentinel(guard, s, "--resume", s["run_id"])
        assert armed(guard, s)
        assert not ended(proc, 3)
        write_cswap(guard, "1", {"1": cswap_row(10.0, 30.0, scoped=[("Fable", 40.0)], seven_reset_in=40 * HOUR),
                                 "2": cswap_row(90.0, 30.0, scoped=[("Fable", 10.0)])}, settings={"threshold": 97.0})
        assert ended(proc, 15) and proc.returncode == 0


class TestOtherReasonsToWake:
    def test_paused_flag_wakes_as_soon_as_there_is_room(self, tmp_path):
        guard = sentinel_guard(tmp_path)
        s = quiet_session(tmp_path)
        proc = start_sentinel(guard, s, "--paused")
        assert ended(proc, 15) and proc.returncode == 0

    def test_paused_flag_waits_while_the_account_is_over(self, tmp_path):
        guard = sentinel_guard(tmp_path, five=96.0)
        s = quiet_session(tmp_path)
        proc = start_sentinel(guard, s, "--paused")
        assert not ended(proc, 3)

    def test_a_refusal_after_arming_wakes_it_when_room_returns(self, tmp_path):
        guard = sentinel_guard(tmp_path, five=96.0)
        s = quiet_session(tmp_path)
        proc = start_sentinel(guard, s)
        assert watching(guard, s)
        assert run(GATE, payload(s, "Bash"), guard).stdout.strip() != ""      # the parent is refused
        assert not ended(proc, 2)
        write_snapshot(guard, 10.0)                                          # the window reset
        assert ended(proc, 15) and proc.returncode == 0


class TestOneSentinelPerSession:
    def test_second_arm_hands_its_request_to_the_live_one_and_exits(self, tmp_path):
        guard = sentinel_guard(tmp_path, five=96.0)
        s = session(tmp_path, live=False)
        write_run_record(Path(s["session_dir"]), s["run_id"], "failed")
        first = start_sentinel(guard, s)
        assert watching(guard, s)
        second = start_sentinel(guard, s, "--resume", s["run_id"])
        assert ended(second, 10) and second.returncode == 0
        assert "already armed" in output_of(second) and first.poll() is None
        assert s["run_id"] in (guard / "sentinels" / f"{s['session_id']}.requests.jsonl").read_text()

    def test_a_hung_sentinel_is_replaced(self, tmp_path):
        guard = sentinel_guard(tmp_path)
        s = quiet_session(tmp_path)
        hung = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)", "run_sentinel.py"])
        (guard / "sentinels").mkdir()
        (guard / "sentinels" / "sess-q.json").write_text(json.dumps(
            {"pid": hung.pid, "session_id": "sess-q", "state": "watching", "heartbeat_at": time.time() - 900}))
        proc = start_sentinel(guard, s)
        assert wait_for(lambda: hung.poll() is not None, 15)
        assert wait_for(lambda: registry_entry(guard, "sess-q").get("pid") == proc.pid, 10)

    def test_a_stale_entry_naming_another_program_is_not_killed(self, tmp_path):
        guard = sentinel_guard(tmp_path)
        s = quiet_session(tmp_path)
        other = subprocess.Popen(["sleep", "60"])
        (guard / "sentinels").mkdir()
        (guard / "sentinels" / "sess-q.json").write_text(json.dumps(
            {"pid": other.pid, "session_id": "sess-q", "state": "watching", "heartbeat_at": time.time() - 900}))
        proc = start_sentinel(guard, s)
        assert wait_for(lambda: registry_entry(guard, "sess-q").get("pid") == proc.pid, 15)
        alive = other.poll() is None
        other.kill()
        assert alive


class TestOrphan:
    def test_a_sentinel_whose_session_process_is_gone_stops(self, tmp_path):
        guard = sentinel_guard(tmp_path)
        s = quiet_session(tmp_path)
        launcher = ("import subprocess, sys; subprocess.Popen(sys.argv[1:], stdout=subprocess.DEVNULL, "
                    "stderr=subprocess.DEVNULL, start_new_session=False)")
        subprocess.run([sys.executable, "-c", launcher, sys.executable, str(SENTINEL), "--session", "sess-q",
                        "--session-dir", s["session_dir"]], env=env_for(guard), timeout=10)
        assert wait_for(lambda: registry_entry(guard, "sess-q").get("state") == "orphaned", 15)
        pid = registry_entry(guard, "sess-q")["pid"]
        assert wait_for(lambda: _gone(pid), 10)


def _gone(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except OSError:
        return True
    return False
