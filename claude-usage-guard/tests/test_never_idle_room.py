"""room.py: the parent's one command for room per account per scope, the batch size,
why a run died (from the transcripts, never from the CLI wording), the sentinel registry
and a lint for workflow scripts that thin a phase on a limit."""
from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from never_idle_lab import (
    FABLE,
    NI,
    ROOM,
    agent_transcript,
    cswap_row,
    limit_entry,
    run,
    session,
    write_config,
    write_cswap,
    write_run_record,
    write_state,
)

HOUR = 3600.0


def room_guard(tmp_path: Path, settings: dict | None = None, five: float = 0.0) -> Path:
    guard = tmp_path / "guard"
    write_config(guard, NI)
    write_state(guard, {"five_hour": {"used_percentage": five, "resets_at": time.time() + 3 * HOUR},
                        "seven_day": {"used_percentage": 10.0, "resets_at": time.time() + 5 * 24 * HOUR}})
    write_cswap(guard, "1", {"1": cswap_row(five, 10.0, scoped=[("Fable", 12.0)]),
                             "2": cswap_row(0.0, 83.0, seven_reset_in=29 * HOUR, scoped=[("Fable", 100.0)])},
                settings=settings if settings is not None else {"threshold": 97.0})
    return guard


class TestRoomPerAccountPerScope:
    def test_json_says_which_account_has_room_for_which_work(self, tmp_path):
        guard = room_guard(tmp_path)
        data = json.loads(run(ROOM, "", guard, "--json").stdout)
        a2 = [a for a in data["accounts"] if a["number"] == "2"][0]
        assert a2["room"] == {"Fable": False, "other": True}

    def test_json_names_the_daemon_mode(self, tmp_path):
        guard = room_guard(tmp_path, settings={"model": "Fable"})
        assert json.loads(run(ROOM, "", guard, "--json").stdout)["daemon"]["mode"] == "compat"

    def test_plain_text_tells_the_owner_action_in_compat_mode(self, tmp_path):
        guard = room_guard(tmp_path, settings={"model": "Fable"})
        out = run(ROOM, "", guard).stdout
        assert "compat" in out and "--apply-cswap" in out and "account 2" in out


class TestBatch:
    def test_batch_number_first(self, tmp_path):
        guard = room_guard(tmp_path, five=0.0)
        assert run(ROOM, "", guard, "--batch").stdout.splitlines()[0] == "3"

    def test_batch_for_a_tighter_window(self, tmp_path):
        guard = room_guard(tmp_path, five=40.0)
        assert run(ROOM, "", guard, "--batch").stdout.splitlines()[0] == "1"

    def test_batch_split_over_pipeline_stages(self, tmp_path):
        guard = room_guard(tmp_path, five=0.0)
        assert run(ROOM, "", guard, "--batch", "--stages", "3").stdout.splitlines()[0] == "1"


def full_guard(tmp_path: Path, other_five: float) -> Path:
    """Account 1 active with its five-hour window used up; account 2's five-hour window at other_five."""
    guard = tmp_path / "guard"
    write_config(guard, NI)
    write_state(guard, {"five_hour": {"used_percentage": 100.0, "resets_at": time.time() + 3 * HOUR},
                        "seven_day": {"used_percentage": 10.0, "resets_at": time.time() + 5 * 24 * HOUR}})
    write_cswap(guard, "1", {"1": cswap_row(100.0, 10.0), "2": cswap_row(other_five, 20.0, five_reset_in=2 * HOUR)},
                settings={"threshold": 97.0})
    return guard


class TestBatchSaysWhenALaunchWouldBeRefused:
    """--batch's first line is the batch size to pass and is never 0, so it read as a go on 2026-11-30 11:11
    (`1`, with a window at `0 agent(s)`): the launch a minute later was refused on the capped account."""

    def test_no_room_on_the_active_account_names_the_account_to_wait_for(self, tmp_path):
        lines = run(ROOM, "", full_guard(tmp_path, 5.0), "--batch").stdout.splitlines()
        assert (lines[0], "NO ROOM on the active account 1" in lines[-1], "Account 2 has room" in lines[-1]) == (
            "1", True, True)

    def test_no_room_on_any_account_says_when_room_returns(self, tmp_path):
        last = run(ROOM, "", full_guard(tmp_path, 100.0), "--batch").stdout.splitlines()[-1]
        assert ("NO ROOM on the active account 1" in last, "Room returns around" in last) == (True, True)

    def test_control_with_room_there_is_no_such_line(self, tmp_path):
        assert "NO ROOM" not in run(ROOM, "", room_guard(tmp_path, five=0.0), "--batch").stdout


def plan_guard(tmp_path: Path, active: str, extra: dict) -> Path:
    """Both accounts at five-hour 38 %, weekly 10 %, `active` active: 50 five-hour points to the 88 % line."""
    guard = tmp_path / "guard"
    write_config(guard, dict(NI, max_agents_in_flight=8, **extra))
    write_state(guard, {"five_hour": {"used_percentage": 38.0, "resets_at": time.time() + 3 * HOUR},
                        "seven_day": {"used_percentage": 10.0, "resets_at": time.time() + 5 * 24 * HOUR}})
    write_cswap(guard, active, {"1": cswap_row(38.0, 10.0), "2": cswap_row(38.0, 10.0)}, settings={"threshold": 97.0})
    return guard


DOUBLED = {"account_plan_scale": {"2": 2.0}}


class TestBatchOnADoubledPlan:
    def test_account_2_takes_twice_the_agents(self, tmp_path):
        lines = run(ROOM, "", plan_guard(tmp_path, "2", DOUBLED), "--batch").stdout.splitlines()
        assert (lines[0], "five_hour 38%: 50 points to 88% = 4 agent(s) at 12.5 points each" in lines) == ("4", True)

    def test_account_1_is_unchanged(self, tmp_path):
        lines = run(ROOM, "", plan_guard(tmp_path, "1", DOUBLED), "--batch").stdout.splitlines()
        assert (lines[0], "five_hour 38%: 50 points to 88% = 2 agent(s) at 25 points each" in lines) == ("2", True)

    def test_no_mapping_reproduces_todays_batch(self, tmp_path):
        assert run(ROOM, "", plan_guard(tmp_path, "2", {}), "--batch").stdout.splitlines()[0] == "2"

    @pytest.mark.parametrize("bad", [0, -1, "x"])
    def test_a_bad_scale_counts_as_the_full_cost(self, tmp_path, bad):
        guard = plan_guard(tmp_path, "2", {"account_plan_scale": {"2": bad}})
        assert run(ROOM, "", guard, "--batch").stdout.splitlines()[0] == "2"


class TestExplain:
    def test_explains_a_run_from_its_transcripts(self, tmp_path):
        guard = room_guard(tmp_path)
        s = session(tmp_path, live=False)
        agent_transcript(s["run_dir"] / "agent-a0.jsonl", time.time() - 600, FABLE, ["t0"],
                         tail=(limit_entry(time.time() - 300, resets_at=time.time() + HOUR,
                                           disabled_reason="org_level_disabled_until"),))
        agent_transcript(s["run_dir"] / "agent-a1.jsonl", time.time() - 600, FABLE, ["t1"],
                         tail=(limit_entry(time.time() - 200, api_error="model_requires_usage_credits"),))
        write_run_record(Path(s["session_dir"]), s["run_id"], "failed")
        out = run(ROOM, "", guard, "--explain", s["run_id"], "--session-dir", s["session_dir"]).stdout
        assert s["run_id"] in out and "failed" in out
        assert "five-hour" in out and "no money cap" in out and "weekly Fable allowance" in out


class TestLint:
    def test_flags_scripts_that_thin_a_phase(self, tmp_path):
        script = tmp_path / "wf.js"
        script.write_text("const r = await soft(agent('gen', {model: 'fable'}))\n"
                          "const s = await agent('gen (session model)', {})\n")
        proc = run(ROOM, "", tmp_path / "guard", "--lint", str(script))
        assert proc.returncode == 1 and "soft(" in proc.stdout and "(session model)" in proc.stdout

    def test_clean_script_passes(self, tmp_path):
        script = tmp_path / "wf.js"
        script.write_text("const r = must(await agent('gen', {model: 'fable'}), 'gen')\n")
        assert run(ROOM, "", tmp_path / "guard", "--lint", str(script)).returncode == 0


class TestSentinelRegistry:
    def _registry(self, guard: Path):
        (guard / "sentinels").mkdir(parents=True)
        (guard / "sentinels" / "sess-dead.json").write_text(json.dumps(
            {"pid": 999999, "session_id": "sess-dead", "state": "watching", "heartbeat_at": time.time() - 900}))

    def test_lists_entries_with_their_state(self, tmp_path):
        guard = room_guard(tmp_path)
        self._registry(guard)
        out = run(ROOM, "", guard, "--sentinels").stdout
        assert "sess-dead" in out and "dead" in out

    def test_clear_dead_marks_the_entry_and_keeps_the_file(self, tmp_path):
        guard = room_guard(tmp_path)
        self._registry(guard)
        run(ROOM, "", guard, "--sentinels", "--clear-dead")
        assert json.loads((guard / "sentinels" / "sess-dead.json").read_text())["state"] == "cleared"
