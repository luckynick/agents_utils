"""The research cap (owner, 2026-10-29): "always maximize windows usage for research work, while leaving 5%
for other day to day chats (must be highly reliable cap)" - on both accounts, "and the switch between
accounts should progress smoothly up until exhaustion".

Autonomous work (a workflow in flight, or a Workflow call) never takes a window of any account past
autonomous_cap (95 %): it stops for good at the cap less a 1-point margin (94 % here), a new workflow
agent starts only where room is left for it and the run's agents in flight before it (25 five-hour /
3.5 weekly points each), else on the account where they all fit, and a launch needs room for one agent.
The owner's own chats are not stopped before the real limit. The gate runs as a subprocess on real-shaped
payloads, transcripts and cswap files; only the cswap and claude CLIs are fakes.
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
    TID,
    agent_transcript,
    append_entries,
    assistant_entry,
    cswap_calls,
    decide,
    payload,
    quiet_session,
    reap,  # noqa: F401 - fixture
    registry_entry,
    session,
    start_sentinel,
    wait_for,
    write_run_record,
    write_state,
)
from never_idle_r1_lab import guard_dir, fake_live_sentinel, rows_at, tool_result

pytestmark = pytest.mark.usefixtures("reap")
HOUR = 3600.0
# the live config's research-cap settings (~/.claude/usage-guard/config.json, 2026-10-29)
CAP = {"autonomous_cap": 0.95, "autonomous_cap_margin_points": 1.0, "threshold": 1.0, "hard_ceiling": 1.0,
       "workflow_threshold": 0.93, "weekly_reserve": 0, "weekly_launch_to_line": False}


def cap_guard(tmp_path: Path, five: float, seven: float, other: tuple | None = None,
              seven_reset_in: float = 4 * 24 * HOUR) -> Path:
    """Account 1 active at (five, seven); account 2 at `other` (five, seven) when given (cswap's daemon at 97 %:
    it leaves every switch below to the guard)."""
    guard = guard_dir(tmp_path, five, seven, rows=rows_at((five, seven), other) if other else None,
                      cfg_extra=CAP)
    write_state(guard, {"five_hour": {"used_percentage": five, "resets_at": time.time() + 3 * HOUR},
                        "seven_day": {"used_percentage": seven, "resets_at": time.time() + seven_reset_in}})
    return guard


def switched_to(tmp_path: Path, account: str) -> bool:
    return wait_for(lambda: ["switch", account, "--json"] in cswap_calls(tmp_path / "fake_cswap_bin" /
                                                                        "cswap_calls.jsonl"), 10)


def fan_out(tmp_path: Path, n: int, finished_calls: tuple = ()) -> dict:
    """A live run whose n agents started together (one phase), each on its first tool call - agent i's call is
    toolu_a{i}; an agent in `finished_calls` has had a call answered before (it is running, not new)."""
    s = session(tmp_path, agents_started=n, agents_done=0)
    t0 = time.time() - 60
    for i in range(n):
        path = s["run_dir"] / f"agent-a{i}.jsonl"
        if i in finished_calls:
            agent_transcript(path, t0, OPUS, [f"toolu_first_{i}"])
            done = assistant_entry(OPUS, t0 + 20)
            done["message"]["content"] = [{"type": "tool_use", "id": f"toolu_a{i}", "name": "Bash",
                                           "input": {"command": "ls"}}]
            append_entries(path, tool_result(f"toolu_first_{i}", t0 + 10, False, "ok"), done)
        else:
            agent_transcript(path, t0, OPUS, [f"toolu_a{i}"])
    return s


def agent_call(s: dict, i: int, tool: str = "Bash") -> str:
    return payload(s, tool, {"command": "ls"} if tool == "Bash" else {"result": "x"}, tool_use_id=f"toolu_a{i}")


def next_call(s: dict, i: int) -> str:
    """Agent i answered (its refused call has a result) and calls again."""
    path = s["run_dir"] / f"agent-a{i}.jsonl"
    again = assistant_entry(OPUS, time.time())
    again["message"]["content"] = [{"type": "tool_use", "id": f"toolu_again_{i}", "name": "Bash",
                                    "input": {"command": "ls"}}]
    append_entries(path, tool_result(f"toolu_a{i}", time.time(), True, "usage-guard: refused"), again)
    return payload(s, "Bash", tool_use_id=f"toolu_again_{i}")


# --- the owner's share above the cap ------------------------------------------------------------

class TestTheOwnerKeepsTheShareAboveTheCap:
    def test_a_chat_at_99_percent_of_the_week_is_not_stopped(self, tmp_path):
        guard = cap_guard(tmp_path, five=10.0, seven=99.0)
        assert decide(guard, payload(quiet_session(tmp_path), "Bash")) is None

    def test_a_chat_at_99_percent_of_five_hours_is_not_stopped(self, tmp_path):
        guard = cap_guard(tmp_path, five=99.0, seven=40.0)
        assert decide(guard, payload(quiet_session(tmp_path), "Bash")) is None


# --- research stops at the cap ------------------------------------------------------------------

class TestResearchStopsAtTheCap:
    def test_a_running_agent_is_stopped_at_the_cap(self, tmp_path):
        guard = cap_guard(tmp_path, five=10.0, seven=94.0)
        s = fan_out(tmp_path, 1, finished_calls=(0,))
        assert "Research cap 94%" in decide(guard, agent_call(s, 0))

    def test_a_running_agent_just_below_it_keeps_working(self, tmp_path):
        guard = cap_guard(tmp_path, five=10.0, seven=93.0)
        s = fan_out(tmp_path, 1, finished_calls=(0,))
        assert decide(guard, agent_call(s, 0)) is None

    def test_the_cap_binds_the_five_hour_window_too(self, tmp_path):
        guard = cap_guard(tmp_path, five=94.0, seven=40.0)
        s = fan_out(tmp_path, 1, finished_calls=(0,))
        assert "Research cap 94%" in decide(guard, agent_call(s, 0))

    def test_the_parent_is_stopped_at_the_cap_while_its_run_is_in_flight(self, tmp_path):
        guard = cap_guard(tmp_path, five=10.0, seven=94.0)
        s = fan_out(tmp_path, 1, finished_calls=(0,))
        assert decide(guard, payload(s, "Bash")) is not None

    def test_the_cap_holds_on_a_weekly_window_near_its_reset(self, tmp_path):
        guard = cap_guard(tmp_path, five=10.0, seven=94.0, seven_reset_in=6 * HOUR)
        s = fan_out(tmp_path, 1, finished_calls=(0,))
        assert "Research cap 94%" in decide(guard, agent_call(s, 0))

    def test_at_the_cap_with_another_account_free_the_guard_moves_research_there(self, tmp_path):
        guard = cap_guard(tmp_path, five=10.0, seven=94.0, other=(5.0, 60.0))
        s = fan_out(tmp_path, 1, finished_calls=(0,))
        assert "switching to account 2" in decide(guard, agent_call(s, 0))
        assert switched_to(tmp_path, "2")


# --- a launch or resume needs room for one agent --------------------------------------------------

class TestALaunchNeedsRoomForOneAgent:
    def _resume(self, tmp_path: Path, guard: Path) -> str | None:
        s = session(tmp_path, live=False)
        write_run_record(Path(s["session_dir"]), s["run_id"], "failed")
        proc = fake_live_sentinel(guard, s)
        try:
            return decide(guard, payload(s, "Workflow", {"scriptPath": "/x.js", "resumeFromRunId": s["run_id"]}))
        finally:
            proc.kill()

    def test_refused_when_no_account_has_room_for_an_agent(self, tmp_path):
        guard = cap_guard(tmp_path, five=10.0, seven=91.0, other=(10.0, 92.0))       # 91 + 3.5 > 94
        assert "the research cap is 94%" in self._resume(tmp_path, guard)

    def test_allowed_when_one_agent_fits(self, tmp_path):
        guard = cap_guard(tmp_path, five=10.0, seven=90.0, other=(10.0, 92.0))       # 90 + 3.5 <= 94
        assert self._resume(tmp_path, guard) is None

    def test_it_moves_to_the_account_with_room(self, tmp_path):
        guard = cap_guard(tmp_path, five=10.0, seven=92.0, other=(10.0, 60.0))
        assert self._resume(tmp_path, guard) is None
        assert switched_to(tmp_path, "2")

    def test_five_hour_room_counts_as_much_as_weekly(self, tmp_path):
        guard = cap_guard(tmp_path, five=70.0, seven=40.0, other=(69.0, 40.0))       # 70 + 25 > 94 >= 69 + 25
        assert self._resume(tmp_path, guard) is None
        assert switched_to(tmp_path, "2")


# --- a new agent starts only where it fits --------------------------------------------------------

class TestANewAgentStartsOnlyWhereItFits:
    def test_the_first_agent_starts_when_it_fits(self, tmp_path):
        guard = cap_guard(tmp_path, five=10.0, seven=90.0)
        assert decide(guard, agent_call(fan_out(tmp_path, 1), 0)) is None

    def test_an_agent_that_would_take_the_window_past_the_cap_does_not_start(self, tmp_path):
        guard = cap_guard(tmp_path, five=10.0, seven=88.0, other=(10.0, 95.0))
        s = fan_out(tmp_path, 2)
        assert decide(guard, agent_call(s, 0)) is None                               # 88 + 3.5 <= 94
        assert "no account keeps room for 2 agent(s) under the research cap" in decide(guard, agent_call(s, 1))

    def test_a_refused_agent_stays_refused_on_its_next_call(self, tmp_path):
        guard = cap_guard(tmp_path, five=10.0, seven=88.0, other=(10.0, 95.0))
        s = fan_out(tmp_path, 2)
        decide(guard, agent_call(s, 1))
        assert decide(guard, next_call(s, 1)) is not None

    def test_an_admitted_agent_keeps_working_as_the_room_shrinks(self, tmp_path):
        guard = cap_guard(tmp_path, five=10.0, seven=92.0)                             # no room for a new one
        s = fan_out(tmp_path, 1, finished_calls=(0,))
        assert decide(guard, agent_call(s, 0)) is None

    def test_the_agent_moves_the_run_to_an_account_where_all_fit(self, tmp_path):
        guard = cap_guard(tmp_path, five=10.0, seven=88.0, other=(10.0, 50.0))
        s = fan_out(tmp_path, 2)
        assert decide(guard, agent_call(s, 1)) is None
        assert switched_to(tmp_path, "2")

    def test_a_target_must_hold_every_agent_in_flight(self, tmp_path):
        guard = cap_guard(tmp_path, five=10.0, seven=88.0, other=(10.0, 85.0))       # 85 + 3 x 3.5 > 94
        s = fan_out(tmp_path, 3)
        assert "room for 3 agent(s)" in decide(guard, agent_call(s, 2))

    def test_five_hour_room_is_counted_per_agent(self, tmp_path):
        guard = cap_guard(tmp_path, five=40.0, seven=30.0)                             # 40 + 2 x 25 <= 94 < 40 + 3 x 25
        s = fan_out(tmp_path, 3)
        assert (decide(guard, agent_call(s, 1)), decide(guard, agent_call(s, 2)) is None) == (None, False)

    def test_a_finished_result_is_never_held_back(self, tmp_path):
        guard = cap_guard(tmp_path, five=10.0, seven=88.0)
        s = fan_out(tmp_path, 2)
        assert decide(guard, agent_call(s, 1, tool="StructuredOutput")) is None


# --- a bigger plan on one account (account_plan_scale; owner, 2026-11-28: account 2's plan doubled) -----

DOUBLED = {"account_plan_scale": {"2": 2.0}}


def plan_guard(tmp_path: Path, active: str, a1: tuple, a2: tuple, extra: dict) -> Path:
    """`active` active; accounts 1 and 2 at (five, seven) each (the guard's snapshot is the active one's)."""
    mine = {"1": a1, "2": a2}[active]
    return guard_dir(tmp_path, mine[0], mine[1], rows=rows_at(a1, a2), active=active, cfg_extra=dict(CAP, **extra))


class TestADoubledPlanTakesHalfTheCostPerAgent:
    def test_a_doubled_plan_admits_twice_the_agents(self, tmp_path):
        guard = plan_guard(tmp_path, "2", (95.0, 30.0), (60.0, 30.0), DOUBLED)      # 60 + 2 x 12.5 <= 94 < 60 + 3 x 12.5
        s = fan_out(tmp_path, 3)
        assert (decide(guard, agent_call(s, 1)), decide(guard, agent_call(s, 2)) is None) == (None, False)

    def test_the_refusal_names_the_scaled_cost(self, tmp_path):
        guard = plan_guard(tmp_path, "2", (95.0, 30.0), (60.0, 30.0), DOUBLED)
        s = fan_out(tmp_path, 3)
        assert "~12.5 points of a five-hour and ~1.75 of a weekly window" in decide(guard, agent_call(s, 2))

    def test_the_unchanged_plan_keeps_the_full_cost(self, tmp_path):
        guard = plan_guard(tmp_path, "1", (60.0, 30.0), (95.0, 30.0), DOUBLED)      # 60 + 2 x 25 > 94
        s = fan_out(tmp_path, 3)
        assert "no account keeps room for 2 agent(s) under the research cap" in decide(guard, agent_call(s, 1))

    def test_without_the_mapping_account_2_keeps_the_full_cost(self, tmp_path):
        guard = plan_guard(tmp_path, "2", (95.0, 30.0), (60.0, 30.0), {})
        s = fan_out(tmp_path, 3)
        assert "no account keeps room for 2 agent(s) under the research cap" in decide(guard, agent_call(s, 1))

    def test_a_launch_fits_on_the_doubled_plan(self, tmp_path):
        guard = plan_guard(tmp_path, "2", (95.0, 30.0), (75.0, 30.0), DOUBLED)      # 75 + 12.5 <= 94
        assert TestALaunchNeedsRoomForOneAgent()._resume(tmp_path, guard) is None

    def test_the_same_reading_on_account_1_refuses_the_launch(self, tmp_path):
        guard = plan_guard(tmp_path, "1", (75.0, 30.0), (95.0, 30.0), DOUBLED)      # 75 + 25 > 94
        assert "the research cap is 94%" in TestALaunchNeedsRoomForOneAgent()._resume(tmp_path, guard)


# --- a cap of its own for one account (account_autonomous_cap, since 2026-12-05) -------------------------------------------------------

ULTRA_97 = {"account_autonomous_cap": {"2": 0.97}}       # account 2 stops at 96 (97 less the 1-point margin)


class TestAnAccountWithItsOwnCap:
    def test_a_running_agent_on_account_2_keeps_working_past_the_global_cap(self, tmp_path):
        guard = plan_guard(tmp_path, "2", (10.0, 99.0), (10.0, 95.0), ULTRA_97)      # 94 < 95 < 96
        s = fan_out(tmp_path, 1, finished_calls=(0,))
        assert decide(guard, agent_call(s, 0)) is None

    def test_a_running_agent_on_account_2_is_stopped_at_its_own_cap(self, tmp_path):
        guard = plan_guard(tmp_path, "2", (10.0, 99.0), (10.0, 96.0), ULTRA_97)
        s = fan_out(tmp_path, 1, finished_calls=(0,))
        assert "Research cap 96%" in decide(guard, agent_call(s, 0))

    def test_the_stop_names_the_applied_cap_beside_the_window(self, tmp_path):
        guard = plan_guard(tmp_path, "2", (10.0, 99.0), (10.0, 96.0), ULTRA_97)
        s = fan_out(tmp_path, 1, finished_calls=(0,))
        assert "the research cap (96%" in decide(guard, agent_call(s, 0))

    def test_account_1_in_the_same_config_stops_at_the_global_cap(self, tmp_path):
        guard = plan_guard(tmp_path, "1", (10.0, 94.0), (10.0, 99.0), ULTRA_97)
        s = fan_out(tmp_path, 1, finished_calls=(0,))
        assert "Research cap 94%" in decide(guard, agent_call(s, 0))

    def test_a_new_agent_starts_on_account_2_where_the_global_cap_refuses_it(self, tmp_path):
        guard = plan_guard(tmp_path, "2", (10.0, 99.0), (10.0, 92.0), ULTRA_97)      # 92 + 3.5 <= 96, > 94
        s = fan_out(tmp_path, 2)
        assert decide(guard, agent_call(s, 0)) is None

    def test_the_next_agent_that_would_pass_account_2s_cap_does_not_start(self, tmp_path):
        guard = plan_guard(tmp_path, "2", (10.0, 99.0), (10.0, 92.0), ULTRA_97)      # 92 + 2 x 3.5 > 96
        s = fan_out(tmp_path, 2)
        assert "no account keeps room for 2 agent(s) under the research cap" in decide(guard, agent_call(s, 1))

    def test_a_launch_fits_on_account_2_under_its_own_cap(self, tmp_path):
        guard = plan_guard(tmp_path, "2", (10.0, 99.0), (10.0, 92.0), ULTRA_97)      # 92 + 3.5 <= 96
        assert TestALaunchNeedsRoomForOneAgent()._resume(tmp_path, guard) is None

    def test_a_launch_refused_on_account_2_names_its_own_cap(self, tmp_path):
        guard = plan_guard(tmp_path, "2", (10.0, 99.0), (72.0, 30.0), ULTRA_97)      # 72 + 25 > 96
        assert "the research cap is 96%" in TestALaunchNeedsRoomForOneAgent()._resume(tmp_path, guard)

    def test_the_same_launch_on_account_1_is_refused_at_the_global_cap(self, tmp_path):
        guard = plan_guard(tmp_path, "1", (10.0, 92.0), (10.0, 99.0), ULTRA_97)      # 92 + 3.5 > 94
        assert "the research cap is 94%" in TestALaunchNeedsRoomForOneAgent()._resume(tmp_path, guard)

    @pytest.mark.parametrize("bad", [0, -0.5, 1.5, True, "0.97", None])
    def test_an_invalid_value_is_the_global_cap(self, tmp_path, bad):
        guard = plan_guard(tmp_path, "2", (10.0, 99.0), (10.0, 95.0), {"account_autonomous_cap": {"2": bad}})
        s = fan_out(tmp_path, 1, finished_calls=(0,))
        assert "Research cap 94%" in decide(guard, agent_call(s, 0))

    def test_without_the_key_account_2_stops_at_the_global_cap(self, tmp_path):
        guard = plan_guard(tmp_path, "2", (10.0, 99.0), (10.0, 95.0), {})
        s = fan_out(tmp_path, 1, finished_calls=(0,))
        assert "Research cap 94%" in decide(guard, agent_call(s, 0))

    def test_the_override_never_turns_the_cap_on(self, tmp_path):
        # the global cap off: a running agent on account 2 at 96 % is judged on the pause line as before
        guard = plan_guard(tmp_path, "2", (10.0, 99.0), (10.0, 96.0), dict(ULTRA_97, autonomous_cap=0))
        s = fan_out(tmp_path, 1, finished_calls=(0,))
        assert "Research cap" not in (decide(guard, agent_call(s, 0)) or "")


# --- the sentinel wakes the session only when the gate would let the work through ----------------

@pytest.fixture
def mods(tmp_path, monkeypatch):
    guard = tmp_path / "guard"
    guard.mkdir()
    monkeypatch.setenv("CLAUDE_USAGE_GUARD_DIR", str(guard))
    monkeypatch.setenv("CLAUDE_USAGE_GUARD_CSWAP_DIR", str(guard / "cswap"))
    monkeypatch.syspath_prepend(str(PACKAGE))
    gc = importlib.import_module("guard_common")
    cfg = dict(gc.DEFAULT_CONFIG, never_idle=True, workflow_pause_lead_seconds=120, **CAP)
    return type("M", (), {"scopes": importlib.import_module("scopes"),
                          "transcripts": importlib.import_module("transcripts"), "cfg": cfg, "guard": guard})


def room_verdict(mods, active: tuple, other: tuple):
    from test_guard import write_cswap
    now = time.time()
    write_cswap(mods.guard, "1", rows_at(active, other), settings={"threshold": 97.0})
    room = mods.scopes.load_room(mods.cfg, now)
    windows = [mods.scopes.Win("five_hour", active[0], now + 3 * HOUR),
               mods.scopes.Win("seven_day", active[1], now + 4 * 24 * HOUR)]
    return mods.scopes.verdict("workflow", windows, room, [OPUS], mods.cfg, False, now, relaxed_targets=True)


class TestTheSentinelsPredicate:
    def test_no_wake_while_no_account_has_room_for_an_agent(self, mods):
        assert room_verdict(mods, (10.0, 91.0), (10.0, 92.0)).ok is False

    def test_a_wake_onto_the_account_with_room(self, mods):
        v = room_verdict(mods, (10.0, 92.0), (10.0, 60.0))
        assert (v.ok, v.how, v.standby.number) == (True, "switch", "2")

    def test_both_accounts_are_used_to_the_cap_before_it_waits(self, mods):
        # account 1 at the last agent's room, account 2 likewise: each still takes one more agent
        assert (room_verdict(mods, (10.0, 90.0), (10.0, 90.0)).ok,
                room_verdict(mods, (10.0, 91.0), (10.0, 90.0)).ok) == (True, True)

    def test_the_batch_is_what_fits_under_the_cap_near_a_weekly_reset_too(self, mods):
        now = time.time()
        windows = [mods.scopes.Win("five_hour", 10.0, now + 3 * HOUR), mods.scopes.Win("seven_day", 87.0, now + 6 * HOUR)]
        assert mods.scopes.recommended_batch(windows, mods.cfg, now)[0] == 2              # (94 - 87) // 3.5

    def test_a_parent_refused_at_the_cap_is_not_woken_before_its_run_ends(self, tmp_path):
        # each wake-up turn would spend the owner's share above the cap: the run's end is the event
        guard = cap_guard(tmp_path, five=10.0, seven=94.0)
        s = fan_out(tmp_path, 1, finished_calls=(0,))
        proc = start_sentinel(guard, s)
        assert wait_for(lambda: registry_entry(guard, s["session_id"]).get("state") == "watching", 10)
        assert decide(guard, payload(s, "Bash")) is not None                          # the parent, at the cap
        time.sleep(4.0)
        assert proc.poll() is None


# --- helpers ------------------------------------------------------------------------------------

class TestHelpers:
    def test_a_transcript_with_no_tool_result_is_on_its_first_call(self, mods, tmp_path):
        path = tmp_path / "agent-x.jsonl"
        agent_transcript(path, time.time(), OPUS, ["toolu_1"])
        assert mods.transcripts.first_tool_call(path) is True

    def test_the_clis_compact_tool_result_counts(self, mods, tmp_path):
        path = tmp_path / "agent-x.jsonl"
        agent_transcript(path, time.time(), OPUS, ["toolu_1"])
        with open(path, "a") as f:
            f.write(json.dumps(tool_result("toolu_1", time.time(), False, "ok"), separators=(",", ":")) + "\n")
        assert mods.transcripts.first_tool_call(path) is False

    def test_an_unreadable_transcript_is_not_a_first_call(self, mods, tmp_path):
        assert mods.transcripts.first_tool_call(tmp_path / "missing.jsonl") is False

    def test_cswap_is_set_just_under_the_real_limit(self, mods):
        assert mods.scopes.daemon_target_pct(mods.cfg) == 99.0
