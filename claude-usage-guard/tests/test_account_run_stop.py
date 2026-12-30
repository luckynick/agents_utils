"""A run stop of its own per account (account_workflow_threshold, since 2026-12-06).

The run stop is the pause line while a workflow run is in flight (workflow_threshold, 0.93 live). Work judged
on an account listed in account_workflow_threshold pauses at that account's share instead; an account not
listed keeps the global one; work whose account is unknown takes the lowest of them all. The stop never rises
above `threshold`, and the research cap still binds wherever it is lower.

The gate runs as a subprocess on real-shaped payloads, transcripts and cswap files (the research-cap lab);
the scopes predicates the sentinel and room.py share are called in-process on cswap files in tmp_path.
Tests named "..._as_today" or "..._todays_..." pin behaviour the change must keep; every other test
describes the new behaviour.
"""
from __future__ import annotations

import importlib
import json
import time
from pathlib import Path

import pytest

from never_idle_lab import (
    OPUS,
    PACKAGE,
    ROOM,
    cswap_row,
    decide,
    gate_decision,
    payload,
    quiet_session,
    reap,  # noqa: F401 - fixture
    run,
    session,
    write_cswap,
)
from never_idle_r1_lab import guard_dir, rows_at, snapshot
from test_research_cap import CAP, agent_call, fan_out, plan_guard

pytestmark = pytest.mark.usefixtures("reap")
HOUR = 3600.0

ULTRA_97 = {"account_workflow_threshold": {"2": 0.97}}     # the live value to be: account 2 pauses at 97
ULTRA_CAP_97 = {"account_autonomous_cap": {"2": 0.97}}     # the live research cap: account 2 stops at 96
ULTRA_CAP_99 = {"account_autonomous_cap": {"2": 0.99}}     # a cap that leaves room above 97 (stops at 98)


def live_like(*extras: dict) -> dict:
    out = {}
    for e in extras:
        out.update(e)
    return out


def episode_before(guard: Path, window: str, started_at: float) -> None:
    """A pause episode of `window` that began at `started_at` (the line was reached then, by today's rule)."""
    rec = {"started_at": started_at, "resets_at": time.time() + 4 * 24 * HOUR}
    (guard / "pause_episode.json").write_text(json.dumps(
        {"started_at": started_at, "window": window, "resets_at": rec["resets_at"], "windows": {window: rec}}))


# --- the gate, never_idle on, research cap on (the live shape) ---------------------------------------------

class TestTheGateOnAccount2:
    def test_the_parent_is_not_paused_at_94_with_a_run_in_flight(self, tmp_path):
        guard = plan_guard(tmp_path, "2", (10.0, 99.0), (10.0, 94.0), live_like(ULTRA_97, ULTRA_CAP_97))
        s = fan_out(tmp_path, 1, finished_calls=(0,))
        assert decide(guard, payload(s, "Bash")) is None

    def test_a_new_agent_starts_at_94_where_its_research_cap_leaves_room(self, tmp_path):
        guard = plan_guard(tmp_path, "2", (10.0, 99.0), (10.0, 94.0), live_like(ULTRA_97, ULTRA_CAP_99))
        s = fan_out(tmp_path, 1)                                      # 94 + 3.5 <= 98
        episode_before(guard, "seven_day", time.time() - 120)        # before the agent started (60 s ago)
        assert decide(guard, agent_call(s, 0)) is None

    def test_a_new_agent_at_94_is_still_refused_by_its_research_cap_as_today(self, tmp_path):
        guard = plan_guard(tmp_path, "2", (10.0, 99.0), (10.0, 94.0), live_like(ULTRA_97, ULTRA_CAP_97))
        s = fan_out(tmp_path, 1)                                      # 94 + 3.5 > 96
        assert "no account keeps room for 1 agent(s) under the research cap" in (decide(guard, agent_call(s, 0)) or "")

    def test_the_parent_is_not_paused_at_95_below_its_cap_of_96(self, tmp_path):
        guard = plan_guard(tmp_path, "2", (10.0, 99.0), (10.0, 95.0), live_like(ULTRA_97, ULTRA_CAP_97))
        s = fan_out(tmp_path, 1, finished_calls=(0,))
        assert decide(guard, payload(s, "Bash")) is None

    def test_the_cap_of_96_below_the_stop_of_97_stops_it_as_today(self, tmp_path):
        guard = plan_guard(tmp_path, "2", (10.0, 99.0), (10.0, 96.0), live_like(ULTRA_97, ULTRA_CAP_97))
        s = fan_out(tmp_path, 1, finished_calls=(0,))
        assert "Research cap 96%" in (decide(guard, payload(s, "Bash")) or "")

    def test_a_stop_of_95_below_the_cap_of_98_pauses_at_95(self, tmp_path):
        guard = plan_guard(tmp_path, "2", (10.0, 99.0), (10.0, 95.0),
                           live_like({"account_workflow_threshold": {"2": 0.95}}, ULTRA_CAP_99))
        s = fan_out(tmp_path, 1, finished_calls=(0,))
        assert "pause line 95% reached" in (decide(guard, payload(s, "Bash")) or "")

    def test_a_stop_below_the_global_one_pauses_account_2_at_91(self, tmp_path):
        guard = plan_guard(tmp_path, "2", (10.0, 99.0), (10.0, 91.0), {"account_workflow_threshold": {"2": 0.90}})
        s = fan_out(tmp_path, 1, finished_calls=(0,))
        assert "pause line 90% reached" in (decide(guard, payload(s, "Bash")) or "")

    def test_with_no_run_in_flight_a_chat_on_account_2_keeps_todays_line(self, tmp_path):
        guard = plan_guard(tmp_path, "2", (10.0, 99.0), (10.0, 95.0), {"account_workflow_threshold": {"2": 0.80}})
        assert decide(guard, payload(quiet_session(tmp_path), "Bash")) is None

    def test_with_the_key_empty_account_2_pauses_at_93_as_today(self, tmp_path):
        guard = plan_guard(tmp_path, "2", (10.0, 99.0), (10.0, 94.0),
                           live_like({"account_workflow_threshold": {}}, ULTRA_CAP_97))
        s = fan_out(tmp_path, 1, finished_calls=(0,))
        assert "pause line 93% reached" in (decide(guard, payload(s, "Bash")) or "")

    def test_without_the_key_account_2_pauses_at_93_as_today(self, tmp_path):
        guard = plan_guard(tmp_path, "2", (10.0, 99.0), (10.0, 94.0), ULTRA_CAP_97)
        s = fan_out(tmp_path, 1, finished_calls=(0,))
        assert "pause line 93% reached" in (decide(guard, payload(s, "Bash")) or "")


class TestTheGateOnAccount1:
    def test_account_1_not_listed_pauses_at_93_as_today(self, tmp_path):
        guard = plan_guard(tmp_path, "1", (10.0, 93.0), (10.0, 99.0), live_like(ULTRA_97, ULTRA_CAP_97))
        s = fan_out(tmp_path, 1, finished_calls=(0,))
        assert "pause line 93% reached" in (decide(guard, payload(s, "Bash")) or "")

    def test_account_1_keeps_working_at_92_as_today(self, tmp_path):
        guard = plan_guard(tmp_path, "1", (10.0, 92.0), (10.0, 99.0), live_like(ULTRA_97, ULTRA_CAP_97))
        s = fan_out(tmp_path, 1, finished_calls=(0,))
        assert decide(guard, payload(s, "Bash")) is None


# --- the pause path with never_idle off (guard_common.overloaded_windows_ctx as the gate calls it) ------------

LEGACY_STOP = {"never_idle": False, "threshold": 1.0, "hard_ceiling": 1.0, "workflow_threshold": 0.93}


class TestTheLegacyPausePath:
    def test_account_2_active_is_not_paused_at_94(self, tmp_path):
        guard = guard_dir(tmp_path, 10.0, 94.0, rows=rows_at((10.0, 99.0), (10.0, 94.0)), active="2",
                          cfg_extra=live_like(LEGACY_STOP, ULTRA_97))
        assert decide(guard, payload(session(tmp_path), "Bash")) is None

    def test_account_1_active_is_paused_at_94_as_today(self, tmp_path):
        guard = guard_dir(tmp_path, 10.0, 94.0, rows=rows_at((10.0, 94.0), (10.0, 99.0)), active="1",
                          cfg_extra=live_like(LEGACY_STOP, ULTRA_97))
        assert "pause line 93% reached" in (decide(guard, payload(session(tmp_path), "Bash")) or "")

    def test_with_no_cswap_view_the_unknown_account_takes_the_lowest_stop(self, tmp_path):
        guard = guard_dir(tmp_path, 10.0, 91.0, cfg_extra=live_like(LEGACY_STOP, {"account_workflow_threshold": {
            "2": 0.97, "3": 0.90}}))
        assert "pause line 90% reached" in (decide(guard, payload(session(tmp_path), "Bash")) or "")

    def test_with_no_cswap_view_and_only_higher_stops_the_global_one_holds_as_today(self, tmp_path):
        guard = guard_dir(tmp_path, 10.0, 93.0, cfg_extra=live_like(LEGACY_STOP, ULTRA_97))
        assert "pause line 93% reached" in (decide(guard, payload(session(tmp_path), "Bash")) or "")

    def test_with_no_run_in_flight_account_2_keeps_todays_line(self, tmp_path):
        guard = guard_dir(tmp_path, 10.0, 95.0, rows=rows_at((10.0, 99.0), (10.0, 95.0)), active="2",
                          cfg_extra=live_like(LEGACY_STOP, {"account_workflow_threshold": {"2": 0.80}}))
        assert decide(guard, payload(quiet_session(tmp_path), "Bash")) is None


# --- room.py: the report and the batch judge each account on its own stop ------------------------------------

def room_out(guard: Path, *args: str) -> str:
    proc = run(ROOM, "", guard, *args)
    assert proc.returncode == 0, proc.stderr
    return proc.stdout


ROOM_CFG = live_like(CAP, ULTRA_97, ULTRA_CAP_99)


class TestTheRoomReport:
    def test_a_launch_on_account_2_at_94_has_room(self, tmp_path):
        guard = guard_dir(tmp_path, 10.0, 94.0, rows=rows_at((10.0, 99.0), (10.0, 94.0)), active="2",
                          cfg_extra=ROOM_CFG)
        assert "NO ROOM" not in room_out(guard, "--batch")

    def test_a_launch_on_account_1_at_93_has_no_room_as_today(self, tmp_path):
        guard = guard_dir(tmp_path, 10.0, 93.0, rows=rows_at((10.0, 93.0), (10.0, 99.0)), active="1",
                          cfg_extra=ROOM_CFG)
        assert "NO ROOM" in room_out(guard, "--batch")

    def test_the_report_names_account_2s_own_stop(self, tmp_path):
        guard = guard_dir(tmp_path, 10.0, 94.0, rows=rows_at((10.0, 99.0), (10.0, 94.0)), active="2",
                          cfg_extra=ROOM_CFG)
        assert "account 2 pauses at 97%" in room_out(guard)

    def test_the_report_names_account_1s_global_stop(self, tmp_path):
        guard = guard_dir(tmp_path, 10.0, 94.0, rows=rows_at((10.0, 99.0), (10.0, 94.0)), active="2",
                          cfg_extra=ROOM_CFG)
        assert "account 1 pauses at 93%" in room_out(guard)

    def test_the_json_carries_each_accounts_stop(self, tmp_path):
        guard = guard_dir(tmp_path, 10.0, 94.0, rows=rows_at((10.0, 99.0), (10.0, 94.0)), active="2",
                          cfg_extra=ROOM_CFG)
        rows = json.loads(room_out(guard, "--json"))["accounts"]
        assert {r["number"]: r.get("run_stop") for r in rows} == {"1": 93.0, "2": 97.0}


# --- the predicates the gate, the sentinel, the switch and room.py share (scopes, in-process) ------------------

# the research cap off, so the run stop itself is what binds; no weekly reserve, no launch band
STOP_CFG = {"threshold": 1.0, "hard_ceiling": 1.0, "autonomous_cap": 0, "workflow_threshold": 0.93,
            "weekly_reserve": 0, "weekly_launch_to_line": False, "workflow_pause_lead_seconds": 120}


@pytest.fixture
def mods(tmp_path, monkeypatch):
    guard = tmp_path / "guard"
    guard.mkdir()
    monkeypatch.setenv("CLAUDE_USAGE_GUARD_DIR", str(guard))
    monkeypatch.setenv("CLAUDE_USAGE_GUARD_CSWAP_DIR", str(guard / "cswap"))
    monkeypatch.syspath_prepend(str(PACKAGE))
    gc = importlib.import_module("guard_common")
    cfg = dict(gc.DEFAULT_CONFIG, never_idle=True, **STOP_CFG)
    return type("M", (), {"scopes": importlib.import_module("scopes"), "cfg": cfg, "guard": guard,
                          "now": time.time()})


def windows_on(m, active: str, a1: tuple, a2: tuple) -> tuple:
    """(room, the active account's windows as the gate reads them: each carries its account)."""
    write_cswap(m.guard, active, {"1": cswap_row(*a1), "2": cswap_row(*a2)}, settings={"threshold": 97.0})
    room = m.scopes.load_room(m.cfg, m.now)
    return room, m.scopes.active_windows(None, room, m.cfg, m.now)


def unknown(m, five: float, seven: float) -> list:
    """Windows whose account is not known (no cswap view)."""
    return [m.scopes.Win("five_hour", five, m.now + 3 * HOUR), m.scopes.Win("seven_day", seven, m.now + 3 * 24 * HOUR)]


def cfg_with(m, **extra) -> dict:
    return dict(m.cfg, **extra)


class TestTheLineOfEachAccount:
    def test_account_2_is_judged_on_97(self, mods):
        _room, ws = windows_on(mods, "2", (10.0, 99.0), (10.0, 94.0))
        assert mods.scopes.assess(ws, [OPUS], cfg_with(mods, **ULTRA_97), True, mods.now).line == 97.0

    def test_account_2_at_94_is_not_over(self, mods):
        _room, ws = windows_on(mods, "2", (10.0, 99.0), (10.0, 94.0))
        assert mods.scopes.assess(ws, [OPUS], cfg_with(mods, **ULTRA_97), True, mods.now).over == []

    def test_account_1_is_judged_on_93_as_today(self, mods):
        _room, ws = windows_on(mods, "1", (10.0, 94.0), (10.0, 99.0))
        assert mods.scopes.assess(ws, [OPUS], cfg_with(mods, **ULTRA_97), True, mods.now).line == 93.0

    def test_the_stop_never_rises_above_the_threshold(self, mods):
        _room, ws = windows_on(mods, "2", (10.0, 99.0), (10.0, 94.0))
        cfg = cfg_with(mods, threshold=0.95, **ULTRA_97)
        assert mods.scopes.assess(ws, [OPUS], cfg, True, mods.now).line == 95.0

    def test_a_stop_below_the_global_one_tightens_account_2(self, mods):
        _room, ws = windows_on(mods, "2", (10.0, 99.0), (10.0, 91.0))
        cfg = cfg_with(mods, account_workflow_threshold={"2": 0.90})
        assert [o[0] for o in mods.scopes.assess(ws, [OPUS], cfg, True, mods.now).over] == ["seven_day"]

    def test_a_stop_below_the_global_one_leaves_account_1_as_today(self, mods):
        _room, ws = windows_on(mods, "1", (10.0, 91.0), (10.0, 99.0))
        cfg = cfg_with(mods, account_workflow_threshold={"2": 0.90})
        assert mods.scopes.assess(ws, [OPUS], cfg, True, mods.now).over == []

    def test_with_no_run_in_flight_the_line_is_todays_threshold(self, mods):
        _room, ws = windows_on(mods, "2", (10.0, 99.0), (10.0, 94.0))
        cfg = cfg_with(mods, account_workflow_threshold={"2": 0.80})
        assert mods.scopes.assess(ws, [OPUS], cfg, False, mods.now).line == 100.0

    def test_the_unknown_account_takes_the_lowest_stop(self, mods):
        cfg = cfg_with(mods, account_workflow_threshold={"2": 0.97, "3": 0.90})
        assert mods.scopes.assess(unknown(mods, 10.0, 50.0), [OPUS], cfg, True, mods.now).line == 90.0

    def test_the_unknown_account_keeps_the_global_stop_when_every_listed_one_is_higher_as_today(self, mods):
        assert mods.scopes.assess(unknown(mods, 10.0, 50.0), [OPUS], cfg_with(mods, **ULTRA_97), True,
                                  mods.now).line == 93.0

    def test_windows_of_two_accounts_take_the_lowest_stop(self, mods):
        ws = [mods.scopes.Win("five_hour", 10.0, mods.now + 3 * HOUR, account="2"),
              mods.scopes.Win("seven_day", 50.0, mods.now + 3 * 24 * HOUR, account="1")]
        cfg = cfg_with(mods, account_workflow_threshold={"2": 0.97, "1": 0.91})
        assert mods.scopes.assess(ws, [OPUS], cfg, True, mods.now).line == 91.0

    @pytest.mark.parametrize("bad", [True, False, "0.97", float("nan"), float("inf"), 0, -0.5, 1.5, [0.97], None,
                                     {"x": 1}])
    def test_an_invalid_value_keeps_todays_global_stop(self, mods, bad):
        _room, ws = windows_on(mods, "2", (10.0, 99.0), (10.0, 94.0))
        cfg = cfg_with(mods, account_workflow_threshold={"2": bad})
        assert mods.scopes.assess(ws, [OPUS], cfg, True, mods.now).line == 93.0

    @pytest.mark.parametrize("bad", [True, "0.5", float("nan"), 0, -0.5, 1.5, [0.5]])
    def test_an_invalid_value_never_lowers_the_unknown_accounts_stop_as_today(self, mods, bad):
        cfg = cfg_with(mods, account_workflow_threshold={"2": 0.97, "3": bad})
        assert mods.scopes.assess(unknown(mods, 10.0, 50.0), [OPUS], cfg, True, mods.now).line == 93.0

    @pytest.mark.parametrize("table", ["0.97", [0.97], 0.97])
    def test_a_table_that_is_not_a_map_keeps_todays_global_stop(self, mods, table):
        _room, ws = windows_on(mods, "2", (10.0, 99.0), (10.0, 94.0))
        cfg = cfg_with(mods, account_workflow_threshold=table)
        assert mods.scopes.assess(ws, [OPUS], cfg, True, mods.now).line == 93.0

    def test_account_2s_five_hour_window_at_95_is_not_over(self, mods):
        # verify r2 M4b: a five-hour window is judged on its own account's stop (97), not the unknown one (93)
        _room, ws = windows_on(mods, "2", (10.0, 99.0), (95.0, 30.0))
        assert mods.scopes.assess(ws, [OPUS], cfg_with(mods, **ULTRA_97), True, mods.now).over == []

    def test_the_key_absent_and_empty_give_todays_line(self, mods):
        _room, ws = windows_on(mods, "2", (10.0, 99.0), (10.0, 94.0))
        lines = (mods.scopes.assess(ws, [OPUS], mods.cfg, True, mods.now).line,
                 mods.scopes.assess(ws, [OPUS], cfg_with(mods, account_workflow_threshold={}), True, mods.now).line)
        assert lines == (93.0, 93.0)


class TestTheSharedPredicates:
    def test_the_sentinel_wakes_a_resume_on_account_2_at_94(self, mods):
        room, ws = windows_on(mods, "2", (10.0, 99.0), (10.0, 94.0))
        cfg = cfg_with(mods, **CAP, **ULTRA_97, **ULTRA_CAP_99)
        v = mods.scopes.verdict("workflow", ws, room, [OPUS], cfg, False, mods.now)
        assert (v.ok, v.how) == (True, "active")

    def test_the_sentinel_holds_a_resume_on_account_1_at_93_as_today(self, mods):
        room, ws = windows_on(mods, "1", (10.0, 93.0), (10.0, 99.0))
        cfg = cfg_with(mods, **CAP, **ULTRA_97, **ULTRA_CAP_99)
        assert mods.scopes.verdict("workflow", ws, room, [OPUS], cfg, False, mods.now).ok is False

    def test_the_batch_on_account_2_fills_to_its_stop(self, mods):
        _room, ws = windows_on(mods, "2", (10.0, 99.0), (10.0, 89.0))
        n, notes = mods.scopes.recommended_batch(ws, cfg_with(mods, **ULTRA_97), mods.now)
        assert (n, "seven_day 89%: 8 points to 97% = 2 agent(s) at 3.5 points each" in notes) == (2, True)

    def test_the_batch_on_account_1_keeps_93_as_today(self, mods):
        _room, ws = windows_on(mods, "1", (10.0, 89.0), (10.0, 99.0))
        n, notes = mods.scopes.recommended_batch(ws, cfg_with(mods, **ULTRA_97), mods.now)
        assert (n, "seven_day 89%: 4 points to 93% = 1 agent(s) at 3.5 points each" in notes) == (1, True)

    def test_the_batch_on_account_2_tops_its_five_hour_window_at_its_stop(self, mods):
        # verify r2 M12b: the five-hour top is account 2's stop (97), not the unknown one (93)
        _room, ws = windows_on(mods, "2", (10.0, 99.0), (20.0, 30.0))
        assert mods.scopes.recommended_batch(ws, cfg_with(mods, **ULTRA_97), mods.now)[0] == 3

    def test_a_switch_targets_strict_weekly_bar_is_its_own(self, mods):
        # verify r2 M8b: with {"1": 0.85}, account 2 keeps its stop of 93 and its weekly bar of 85 (not 82)
        room, _ws = windows_on(mods, "1", (10.0, 99.0), (10.0, 83.0))
        cfg = cfg_with(mods, account_workflow_threshold={"1": 0.85})
        assert mods.scopes.standby(room, [OPUS], cfg, True, mods.now).number == "2"

    def test_a_switch_target_is_judged_on_its_own_stop(self, mods):
        # account 2's five-hour bar is min(80, its line - 3): 77 with a stop of 80, so 78 is no target
        room, _ws = windows_on(mods, "1", (10.0, 99.0), (78.0, 30.0))
        cfg = cfg_with(mods, account_workflow_threshold={"2": 0.80})
        assert mods.scopes.standby(room, [OPUS], cfg, True, mods.now) is None

    def test_a_switch_target_not_listed_keeps_todays_bars(self, mods):
        room, _ws = windows_on(mods, "1", (10.0, 99.0), (78.0, 30.0))
        cfg = cfg_with(mods, account_workflow_threshold={"1": 0.80})
        assert mods.scopes.standby(room, [OPUS], cfg, True, mods.now).number == "2"


# --- a launch with the research cap off: the launch band and the launch floor per account (verify r1, M1/M6) ---

# the research cap off, the launch floor at 90 (threshold 100 less 10 points), the launch band on
BAND = {"workflow_min_headroom": 0.10, "weekly_launch_to_line": True}


class TestALaunchOnTheBand:
    def test_a_launch_on_account_2_at_95_weekly_goes_through_as_one_batch(self, mods):
        room, ws = windows_on(mods, "2", (10.0, 99.0), (10.0, 95.0))
        v = mods.scopes.verdict("workflow", ws, room, [OPUS], cfg_with(mods, **BAND, **ULTRA_97), False, mods.now)
        assert (v.ok, v.how, v.relaxed) == (True, "active", True)

    def test_a_launch_on_account_1_at_95_weekly_waits_as_today(self, mods):
        room, ws = windows_on(mods, "1", (10.0, 95.0), (10.0, 99.0))
        v = mods.scopes.verdict("workflow", ws, room, [OPUS], cfg_with(mods, **BAND, **ULTRA_97), False, mods.now)
        assert (v.ok, v.how) == (False, "wait")

    def test_a_lower_stop_on_account_1_leaves_account_2s_launch_floor_at_90(self, mods):
        _room, ws = windows_on(mods, "2", (10.0, 99.0), (10.0, 87.0))
        cfg = cfg_with(mods, **BAND, account_workflow_threshold={"1": 0.85})
        assert mods.scopes.assess(ws, [OPUS], cfg, False, mods.now, autonomous=True).tight == []

    def test_a_lower_stop_on_account_1_lowers_its_own_launch_floor_to_85(self, mods):
        _room, ws = windows_on(mods, "1", (10.0, 87.0), (10.0, 99.0))
        cfg = cfg_with(mods, **BAND, account_workflow_threshold={"1": 0.85})
        assert [w.name for w in mods.scopes.assess(ws, [OPUS], cfg, False, mods.now, autonomous=True).tight] == [
            "seven_day"]


# --- when an account frees (the sentinel's wake), relaxed: each account on its own stop (verify r1, M10/M11) ---

class TestTheRelaxedWake:
    def test_account_2_at_95_weekly_inside_its_band_is_free_now(self, mods):
        room, ws = windows_on(mods, "2", (10.0, 99.0), (10.0, 95.0))
        cfg = cfg_with(mods, **BAND, **ULTRA_97)
        a = mods.scopes.assess(ws, [OPUS], cfg, False, mods.now, autonomous=True)
        free = mods.scopes.first_free(room, a, [OPUS], cfg, True, mods.now, include_tight=True, relaxed=True)
        assert free == {"account": "2", "at": mods.now}

    def test_another_account_at_95_weekly_is_not_counted_blocked_below_its_stop_of_97(self, mods):
        # account 1 active at 95 weekly (its stop 93: blocked until its reset in 3 days); account 2 at 95 weekly
        # resetting in 1 day: below its own relaxed bar (97) it blocks nothing, so the wake is not its reset
        cfg = cfg_with(mods, **BAND, **ULTRA_97)
        write_cswap(mods.guard, "1", {"1": cswap_row(10.0, 95.0, seven_reset_in=3 * 24 * HOUR),
                                      "2": cswap_row(10.0, 95.0, seven_reset_in=24 * HOUR)}, settings={"threshold": 97.0})
        room = mods.scopes.load_room(cfg, mods.now)
        ws = mods.scopes.active_windows(None, room, cfg, mods.now)
        a = mods.scopes.assess(ws, [OPUS], cfg, False, mods.now, autonomous=True)
        free = mods.scopes.first_free(room, a, [OPUS], cfg, True, mods.now, include_tight=True, relaxed=True,
                                      relaxed_targets=True)
        assert free["account"] == "1"


# --- the legacy pause path (never_idle off): a superseded snapshot, and never above threshold (M19/M20/M24) ----

class TestTheLegacyPausePathOnASupersededSnapshot:
    """The guard's snapshot is stamped account 1 while cswap says account 2 is active (a switch happened)."""

    def test_cswaps_fresh_reading_of_account_2_at_94_is_judged_on_its_stop_of_97(self, tmp_path):
        # account 1 full, so no cswap standby lets the call through whatever the line
        guard = guard_dir(tmp_path, 10.0, 50.0, rows=rows_at((10.0, 99.0), (10.0, 94.0)), active="2",
                          cfg_extra=live_like(LEGACY_STOP, ULTRA_97))
        snapshot(guard, 10.0, 50.0, account="1")
        assert decide(guard, payload(session(tmp_path), "Bash")) is None

    def test_with_no_fresh_reading_the_old_snapshot_at_94_pauses_at_the_lowest_stop_93(self, tmp_path):
        guard = guard_dir(tmp_path, 10.0, 94.0, rows=rows_at((10.0, 50.0), (10.0, 10.0), age=5000.0), active="2",
                          cfg_extra=live_like(LEGACY_STOP, ULTRA_97))
        snapshot(guard, 10.0, 94.0, account="1")
        assert "pause line 93% reached" in (decide(guard, payload(session(tmp_path), "Bash")) or "")


class TestTheLegacyPausePathNeverAboveTheThreshold:
    def test_account_2_with_a_stop_of_97_pauses_at_the_threshold_of_95(self, tmp_path):
        guard = guard_dir(tmp_path, 10.0, 95.5, rows=rows_at((10.0, 99.0), (10.0, 95.5)), active="2",
                          cfg_extra=live_like(LEGACY_STOP, {"threshold": 0.95}, ULTRA_97))
        assert "pause line 95% reached" in (decide(guard, payload(session(tmp_path), "Bash")) or "")


# --- old and new files of the folder side by side (the install replaces them one by one; verify r1, 1 and 3) ---
#
# A launcher puts, before the entry point runs, a module as an OLDER file of the folder would offer it: without
# the names that file did not have, with the signatures it had. The rest of the folder is this copy.

LAUNCHER = '''import importlib, runpy, sys, types
sys.path.insert(0, PACKAGE)


def installed_as(name, drop=(), **replace):
    real = importlib.import_module(name)
    mod = types.ModuleType(name)
    mod.__dict__.update({k: v for k, v in vars(real).items() if k not in drop})
    mod.__dict__.update(replace)
    sys.modules[name] = mod
'''

# guard_common.py of 2026-12-05: no account_share, no run_stop; overloaded_windows_ctx takes no account
OLD_GUARD_COMMON = '''
import guard_common as _gc
_ctx = _gc.overloaded_windows_ctx


def _old_ctx(state, cfg, ctx, now=None):
    return _ctx(state, cfg, ctx, now)


installed_as("guard_common", drop=("account_share", "run_stop"), overloaded_windows_ctx=_old_ctx)
'''

# scopes.py of 2026-12-05: line_pct and weekly_line_pct take no account
OLD_SCOPES = '''
import scopes as _sc
_line, _wline = _sc.line_pct, _sc.weekly_line_pct


def _old_line(cfg, in_flight):
    return _line(cfg, in_flight)


def _old_wline(cfg, in_flight):
    return _wline(cfg, in_flight)


installed_as("scopes", line_pct=_old_line, weekly_line_pct=_old_wline)
'''


def beside(tmp_path: Path, old: str, script: Path, stdin: str, guard: Path, *args: str):
    """Run `script` of this copy as its own process, with `old` (a file of the folder as it was) installed."""
    launcher = tmp_path / f"beside_{script.stem}.py"
    launcher.write_text(LAUNCHER.replace("PACKAGE", repr(str(PACKAGE)), 1) + old
                        + f"\nsys.argv[0] = {str(script)!r}\nrunpy.run_path({str(script)!r}, run_name='__main__')\n")
    return run(launcher, stdin, guard, *args)


class TestBesideAnOldGuardCommon:
    def test_the_gate_imports_and_judges_account_2_on_97(self, tmp_path):
        guard = plan_guard(tmp_path, "2", (10.0, 99.0), (10.0, 94.0), live_like(ULTRA_97, ULTRA_CAP_97))
        s = fan_out(tmp_path, 1, finished_calls=(0,))
        assert gate_decision(beside(tmp_path, OLD_GUARD_COMMON, PACKAGE / "gate.py", payload(s, "Bash"), guard)) is None

    def test_room_imports_and_prints_account_2s_stop(self, tmp_path):
        guard = guard_dir(tmp_path, 10.0, 94.0, rows=rows_at((10.0, 99.0), (10.0, 94.0)), active="2",
                          cfg_extra=ROOM_CFG)
        proc = beside(tmp_path, OLD_GUARD_COMMON, ROOM, "", guard)
        assert (proc.returncode, "account 2 pauses at 97%" in proc.stdout) == (0, True), proc.stderr

    def test_the_sentinel_and_the_switch_helper_import(self, tmp_path):
        script = tmp_path / "imports.py"
        script.write_text("import run_sentinel, guard_switch\nprint('imported')\n")
        proc = beside(tmp_path, OLD_GUARD_COMMON, script, "", guard_dir(tmp_path))
        assert proc.stdout.strip() == "imported", proc.stderr

    def test_the_legacy_gate_judges_on_the_old_pause_path_at_93(self, tmp_path):
        guard = guard_dir(tmp_path, 10.0, 94.0, rows=rows_at((10.0, 99.0), (10.0, 94.0)), active="2",
                          cfg_extra=live_like(LEGACY_STOP, ULTRA_97))
        proc = beside(tmp_path, OLD_GUARD_COMMON, PACKAGE / "gate.py", payload(session(tmp_path), "Bash"), guard)
        assert "pause line 93% reached" in (gate_decision(proc) or "")


class TestBesideAnOldScopes:
    def test_room_prints_the_line_the_old_scopes_judges_on(self, tmp_path):
        guard = guard_dir(tmp_path, 10.0, 94.0, rows=rows_at((10.0, 99.0), (10.0, 94.0)), active="2",
                          cfg_extra=ROOM_CFG)
        proc = beside(tmp_path, OLD_SCOPES, ROOM, "", guard)
        assert (proc.returncode, "account 2 pauses at 93%" in proc.stdout) == (0, True), proc.stderr

    def test_room_json_carries_the_line_the_old_scopes_judges_on(self, tmp_path):
        guard = guard_dir(tmp_path, 10.0, 94.0, rows=rows_at((10.0, 99.0), (10.0, 94.0)), active="2",
                          cfg_extra=ROOM_CFG)
        proc = beside(tmp_path, OLD_SCOPES, ROOM, "", guard, "--json")
        assert proc.returncode == 0, proc.stderr
        assert {r["number"]: r.get("run_stop") for r in json.loads(proc.stdout)["accounts"]} == {"1": 93.0, "2": 93.0}
