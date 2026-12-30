"""Room per account per model scope (scopes.py) and what the CLI wrote (transcripts.py).

The owner's trap (2026-10-11 16:47 -> 00:00): the guard paused every call at account 1's
WEEKLY 88% seven hours before that window reset, and counted account 2 (five_hour 0,
seven_day 83, Fable weekly 100) as full, so 7 h of non-Fable capacity sat idle. These tests
pin the rules that close it: a Fable-scope reading binds Fable work only, a weekly window
close to its reset is not protected as scarce, and a switch target must have room for
every model in use and be one the running cswap daemon will not leave.
"""
from __future__ import annotations

import importlib
import json
import sys
import time
from pathlib import Path

import pytest

from never_idle_lab import (
    NO_RESERVE,
    FABLE,
    OPUS,
    PACKAGE,
    append_entries,
    assistant_entry,
    cswap_row,
    limit_entry,
    org_entry,
    write_cswap,
)

HOUR = 3600.0


@pytest.fixture
def mods(tmp_path, monkeypatch):
    guard = tmp_path / "guard"
    guard.mkdir()
    monkeypatch.setenv("CLAUDE_USAGE_GUARD_DIR", str(guard))
    monkeypatch.setenv("CLAUDE_USAGE_GUARD_CSWAP_DIR", str(guard / "cswap"))
    monkeypatch.syspath_prepend(str(PACKAGE))
    scopes = importlib.import_module("scopes")
    transcripts = importlib.import_module("transcripts")
    gc = importlib.import_module("guard_common")
    never_idle = importlib.import_module("never_idle")
    cfg = dict(gc.DEFAULT_CONFIG, never_idle=True, workflow_threshold=0.88, workflow_pause_lead_seconds=120)
    # the moment of THIS test: cswap's fetchedAt is written now, so a module-level time taken at
    # collection would be older than the readings in a long run and make them look stale
    return type("M", (), {"scopes": scopes, "transcripts": transcripts, "cfg": cfg, "guard": guard,
                          "never_idle": never_idle, "now": time.time()})


def W(m, name, pct, resets_in=None):
    return m.scopes.Win(name, pct, None if resets_in is None else m.now + resets_in)


class TestWhichWindowsBindWhichModels:
    def test_a_model_scope_binds_only_that_model(self, mods):
        assert mods.scopes.applies("seven_day_fable", [FABLE]) is True
        assert mods.scopes.applies("seven_day_fable", [OPUS]) is False

    def test_core_windows_bind_every_model(self, mods):
        assert [mods.scopes.applies(n, [OPUS]) for n in ("five_hour", "seven_day")] == [True, True]

    def test_unknown_caller_is_bound_by_every_scope(self, mods):
        assert mods.scopes.applies("seven_day_fable", None) is True


class TestWeeklyWindowNearItsResetIsNotScarce:
    def test_weekly_resetting_within_twelve_hours_is_not_scarce(self, mods):
        assert mods.scopes.is_scarce(W(mods, "seven_day", 88.0, 11.9 * HOUR), mods.cfg, mods.now) is False

    def test_weekly_resetting_later_is_scarce(self, mods):
        assert mods.scopes.is_scarce(W(mods, "seven_day", 88.0, 12.1 * HOUR), mods.cfg, mods.now) is True

    def test_model_weekly_follows_the_same_rule(self, mods):
        assert mods.scopes.is_scarce(W(mods, "seven_day_fable", 88.0, 3 * HOUR), mods.cfg, mods.now) is False

    def test_five_hour_window_is_always_scarce(self, mods):
        assert mods.scopes.is_scarce(W(mods, "five_hour", 88.0, 600.0), mods.cfg, mods.now) is True

    def test_window_without_a_reset_time_is_scarce(self, mods):
        assert mods.scopes.is_scarce(W(mods, "seven_day", 88.0), mods.cfg, mods.now) is True


class TestOverTheLinePerScope:
    def test_non_scarce_weekly_at_the_workflow_line_does_not_pause(self, mods):
        a = mods.scopes.assess([W(mods, "five_hour", 4.0, 3 * HOUR), W(mods, "seven_day", 88.0, 7 * HOUR)],
                               [OPUS], mods.cfg, True, mods.now)
        assert (a.over, a.hard) == ([], False)

    def test_non_scarce_weekly_at_the_hard_ceiling_stops_everything(self, mods):
        a = mods.scopes.assess([W(mods, "seven_day", 97.0, 7 * HOUR)], [OPUS], mods.cfg, True, mods.now)
        assert ([o[0] for o in a.over], a.hard) == (["seven_day"], True)

    def test_scarce_weekly_at_the_workflow_line_pauses(self, mods):
        a = mods.scopes.assess([W(mods, "seven_day", 88.0, 3 * 24 * HOUR)], [OPUS], mods.cfg, True, mods.now)
        assert [o[0] for o in a.over] == ["seven_day"]

    def test_full_fable_scope_does_not_touch_opus_work(self, mods):
        a = mods.scopes.assess([W(mods, "five_hour", 4.0, 3 * HOUR), W(mods, "seven_day_fable", 100.0, 30 * HOUR)],
                               [OPUS], mods.cfg, True, mods.now)
        assert (a.over, a.hard) == ([], False)

    def test_full_fable_scope_stops_fable_work(self, mods):
        a = mods.scopes.assess([W(mods, "seven_day_fable", 100.0, 30 * HOUR)], [FABLE], mods.cfg, True, mods.now)
        assert a.hard is True

    def test_launch_floor_counts_scarce_windows_only(self, mods):
        a = mods.scopes.assess([W(mods, "five_hour", 50.0, 3 * HOUR), W(mods, "seven_day", 86.0, 5 * HOUR)],
                               [OPUS], mods.cfg, False, mods.now)
        assert a.tight == []

    def test_scarce_window_at_the_floor_is_tight(self, mods):
        a = mods.scopes.assess([W(mods, "five_hour", 81.0, 3 * HOUR)], [OPUS], mods.cfg, False, mods.now)
        assert [w.name for w in a.tight] == ["five_hour"]


class TestWeeklyReserve:
    """The owner keeps a quarter of every weekly allowance (2026-10-14: "I don't want limits to burn
    almost entirely"): autonomous work - a workflow in flight, or a Workflow launch - stops at
    weekly_reserve (default 75%) of a scarce weekly window; the parent's own work keeps the line."""

    def test_work_with_a_run_in_flight_pauses_at_the_reserve(self, mods):
        a = mods.scopes.assess([W(mods, "seven_day", 75.0, 3 * 24 * HOUR)], [OPUS], mods.cfg, True, mods.now)
        assert [(o[0], o[4]) for o in a.over] == [("seven_day", 75.0)]

    def test_just_below_the_reserve_it_runs(self, mods):
        a = mods.scopes.assess([W(mods, "seven_day", 74.9, 3 * 24 * HOUR)], [OPUS], mods.cfg, True, mods.now)
        assert a.over == []

    def test_a_model_weekly_has_the_same_reserve(self, mods):
        a = mods.scopes.assess([W(mods, "seven_day_fable", 80.0, 3 * 24 * HOUR)], [FABLE], mods.cfg, True,
                               mods.now)
        assert [o[0] for o in a.over] == ["seven_day_fable"]

    def test_the_parents_own_work_without_a_run_keeps_the_line(self, mods):
        a = mods.scopes.assess([W(mods, "seven_day", 85.0, 3 * 24 * HOUR)], [OPUS], mods.cfg, False, mods.now)
        assert a.over == []

    def test_the_five_hour_window_has_no_reserve(self, mods):
        a = mods.scopes.assess([W(mods, "five_hour", 80.0, 3 * HOUR)], [OPUS], mods.cfg, True, mods.now)
        assert a.over == []

    def test_a_weekly_near_its_reset_has_no_reserve(self, mods):
        a = mods.scopes.assess([W(mods, "seven_day", 85.0, 5 * HOUR)], [OPUS], mods.cfg, True, mods.now)
        assert a.over == []

    def test_a_workflow_launch_over_the_reserve_is_blocked_with_no_run_in_flight(self, mods):
        a = mods.scopes.assess([W(mods, "seven_day", 76.0, 3 * 24 * HOUR)], [OPUS], mods.cfg, False, mods.now)
        assert (mods.scopes.blocked("workflow", a), a.tight_weekly_only(mods.cfg)) == (True, False)

    def test_a_workflow_launch_below_the_reserve_goes(self, mods):
        a = mods.scopes.assess([W(mods, "seven_day", 74.0, 3 * 24 * HOUR)], [OPUS], mods.cfg, False, mods.now)
        assert mods.scopes.blocked("workflow", a) is False

    def test_an_account_past_the_reserve_is_no_switch_target_for_autonomous_work(self, mods):
        assert mods.scopes.standby(trap_room(mods, a2_seven=73.0), [OPUS], mods.cfg, True, mods.now) is None

    def test_an_account_well_below_it_is(self, mods):
        assert mods.scopes.standby(trap_room(mods, a2_seven=71.0), [OPUS], mods.cfg, True, mods.now).number == "2"

    def test_a_batch_is_sized_to_the_reserve(self, mods):
        n, _notes = mods.scopes.recommended_batch([W(mods, "seven_day", 64.0, 3 * 24 * HOUR)], mods.cfg, mods.now)
        assert n == 3                                   # (75 - 64) / 3.5 points per agent

    def test_reserve_zero_turns_it_off(self, mods):
        cfg = dict(mods.cfg, weekly_reserve=0)
        a = mods.scopes.assess([W(mods, "seven_day", 85.0, 3 * 24 * HOUR)], [OPUS], cfg, True, mods.now)
        assert a.over == []


def trap_room(m, settings=None, a2_seven=83.0, a2_age=30.0):
    """2026-10-11 ~17:20: account 1 active (weekly 88% resetting at midnight), account 2 with
    five_hour 0, seven_day 83 (scarce: 29 h to reset), Fable weekly 100."""
    write_cswap(m.guard, "1", {
        "1": cswap_row(4.0, 88.0, seven_reset_in=7 * HOUR, scoped=[("Fable", 40.0)]),
        "2": cswap_row(0.0, a2_seven, seven_reset_in=29 * HOUR, scoped=[("Fable", 100.0)], age=a2_age),
    }, settings=settings if settings is not None else {"threshold": 97.0})
    return m.scopes.load_room(m.cfg, m.now)


class TestSwitchTargetsPerScope:
    def test_account_with_room_for_opus_is_a_target_for_opus_work(self, mods):
        sb = mods.scopes.standby(trap_room(mods), [OPUS], dict(mods.cfg, **NO_RESERVE), True, mods.now)
        assert sb.number == "2"

    def test_it_is_no_target_while_fable_work_is_in_flight(self, mods):
        assert mods.scopes.standby(trap_room(mods), [OPUS, FABLE], mods.cfg, True, mods.now) is None

    def test_daemon_that_still_folds_fable_in_would_leave_it_so_it_is_no_target(self, mods):
        room = trap_room(mods, settings={"model": "Fable"})
        assert mods.scopes.standby(room, [OPUS], mods.cfg, True, mods.now) is None

    def test_settings_the_running_daemon_predates_are_not_trusted(self, mods):
        room = trap_room(mods, settings={"threshold": 97.0})
        (mods.guard / "cswap_daemon.json").write_text(json.dumps(
            {"effective": {"threshold": 90.0, "hysteresis": 10.0, "models": ["Fable"]}, "recorded_at": mods.now - 60}))
        room = mods.scopes.load_room(mods.cfg, mods.now)
        assert (mods.scopes.standby(room, [OPUS], mods.cfg, True, mods.now), room.daemon["mode"]) == (None, "compat")

    def test_target_must_sit_below_the_line_it_lifts(self, mods):
        assert mods.scopes.standby(trap_room(mods, a2_seven=86.0), [OPUS], mods.cfg, True, mods.now) is None

    def test_stale_reading_is_no_target(self, mods):
        assert mods.scopes.standby(trap_room(mods, a2_age=2000.0), [OPUS], mods.cfg, True, mods.now) is None


class TestWhenRoomComesBack:
    def test_first_free_is_the_earliest_reset_of_any_account(self, mods):
        write_cswap(mods.guard, "1", {"1": cswap_row(100.0, 50.0, five_reset_in=2 * HOUR),
                                      "2": cswap_row(100.0, 40.0, five_reset_in=1200.0)},
                    settings={"threshold": 97.0})
        room = mods.scopes.load_room(mods.cfg, mods.now)
        windows = mods.scopes.active_windows(None, room, mods.cfg, mods.now)
        a = mods.scopes.assess(windows, [OPUS], mods.cfg, False, mods.now)
        free = mods.scopes.first_free(room, a, [OPUS], mods.cfg, False, mods.now)
        assert (free["account"], round(free["at"] - mods.now)) == ("2", 1200)

    def test_a_passed_reset_counts_as_room(self, mods):
        write_cswap(mods.guard, "1", {"1": cswap_row(100.0, 50.0, five_reset_in=2 * HOUR),
                                      "2": cswap_row(100.0, 40.0, five_reset_in=-30.0)},
                    settings={"threshold": 97.0})
        room = mods.scopes.load_room(mods.cfg, mods.now)
        assert mods.scopes.standby(room, [OPUS], mods.cfg, False, mods.now).number == "2"


class TestOneVerdictForTheGateAndTheSentinel:
    def _room(self, m, a1_five, a2_five):
        write_cswap(m.guard, "1", {"1": cswap_row(a1_five, 30.0), "2": cswap_row(a2_five, 30.0)},
                    settings={"threshold": 97.0})
        room = m.scopes.load_room(m.cfg, m.now)
        return room, m.scopes.active_windows(None, room, m.cfg, m.now)

    def test_room_on_the_active_account(self, mods):
        room, windows = self._room(mods, 10.0, 90.0)
        assert mods.scopes.verdict("workflow", windows, room, [OPUS], mods.cfg, False, mods.now).how == "active"

    def test_room_elsewhere_means_switch(self, mods):
        room, windows = self._room(mods, 82.0, 10.0)
        v = mods.scopes.verdict("workflow", windows, room, [OPUS], mods.cfg, False, mods.now)
        assert (v.how, v.standby.number) == ("switch", "2")

    def test_no_room_anywhere_means_wait(self, mods):
        room, windows = self._room(mods, 82.0, 95.0)
        assert mods.scopes.verdict("workflow", windows, room, [OPUS], mods.cfg, False, mods.now).how == "wait"

    def test_a_plain_call_needs_the_line_not_the_launch_floor(self, mods):
        room, windows = self._room(mods, 82.0, 95.0)
        assert mods.scopes.verdict("call", windows, room, [OPUS], mods.cfg, False, mods.now).how == "active"


def weekly_only(seven: float, seven_reset_in: float = 3 * 86400.0, scoped=(), **kw) -> dict:
    """A cswap row of an account whose plan has no five-hour limit: it reports its weekly windows only."""
    row = cswap_row(0.0, seven, seven_reset_in=seven_reset_in, scoped=scoped, **kw)
    del row["lastGood"]["five_hour"]
    return row


NO_FIVE_HOUR = {"accounts_without_five_hour": ["2"]}


class TestAnAccountWithNoFiveHourLimit:
    """2026-11-30: the plan of cswap account 2 lost its five-hour limit, so its
    reading holds only seven_day and the Fable weekly window. The guard called that reading incomplete and the
    account 'no room' at 0% used: after its weekly reset the work stayed on account 1 with its five-hour stalls
    ("why are you still paused?"). An account the owner declares (accounts_without_five_hour) is complete with its
    weekly window alone; an undeclared one keeps the old rule."""

    def _room(self, m, cfg, a2: dict, a1: dict | None = None, active: str = "1"):
        write_cswap(m.guard, active, {"1": a1 or cswap_row(100.0, 50.0, five_reset_in=3 * HOUR), "2": a2},
                    settings={"threshold": 97.0})
        return m.scopes.load_room(cfg, m.now)

    def test_a_declared_account_with_its_weekly_windows_alone_is_a_switch_target(self, mods):
        cfg = dict(mods.cfg, **NO_FIVE_HOUR)
        room = self._room(mods, cfg, weekly_only(0.0, scoped=[("Fable", 0.0)]))
        assert mods.scopes.standby(room, [OPUS, FABLE], cfg, True, mods.now).number == "2"

    def test_control_an_undeclared_account_without_a_five_hour_window_is_incomplete(self, mods):
        room = self._room(mods, mods.cfg, weekly_only(0.0, scoped=[("Fable", 0.0)]))
        why = mods.scopes.fits(room, room.accounts["2"], [OPUS], mods.cfg, True, mods.now)[2]
        assert (mods.scopes.standby(room, [OPUS], mods.cfg, True, mods.now), why) == (None, "cswap's reading is incomplete")

    def test_a_resume_is_judged_as_a_switch_to_the_declared_account(self, mods):
        cfg = dict(mods.cfg, **NO_FIVE_HOUR)
        room = self._room(mods, cfg, weekly_only(0.0, scoped=[("Fable", 0.0)]))
        windows = mods.scopes.active_windows(None, room, cfg, mods.now)
        v = mods.scopes.verdict("workflow", windows, room, [OPUS, FABLE], cfg, False, mods.now)
        assert (v.how, v.standby.number) == ("switch", "2")

    def test_a_declared_account_with_a_full_weekly_window_frees_at_its_weekly_reset(self, mods):
        cfg = dict(mods.cfg, **NO_FIVE_HOUR)
        room = self._room(mods, cfg, weekly_only(96.0, seven_reset_in=2 * HOUR))
        windows = mods.scopes.active_windows(None, room, cfg, mods.now)
        a = mods.scopes.assess(windows, [OPUS], cfg, False, mods.now)
        free = mods.scopes.first_free(room, a, [OPUS], cfg, False, mods.now)
        assert (mods.scopes.standby(room, [OPUS], cfg, False, mods.now), free["account"], round(free["at"] - mods.now)) == (
            None, "2", 7200)

    def test_control_a_declared_account_that_reports_a_five_hour_window_is_judged_on_it(self, mods):
        cfg = dict(mods.cfg, **NO_FIVE_HOUR)
        room = self._room(mods, cfg, cswap_row(95.0, 10.0))
        assert mods.scopes.standby(room, [OPUS], cfg, False, mods.now) is None

    def test_cswaps_newer_reading_of_a_declared_active_account_replaces_an_older_snapshot(self, mods):
        cfg = dict(mods.cfg, **NO_FIVE_HOUR)
        room = self._room(mods, cfg, weekly_only(40.0), a1=cswap_row(5.0, 20.0), active="2")
        state = {"captured_at": mods.now - 600, "source": "probe", "cswap_account": "2",
                 "windows": {"seven_day": {"used_percentage": 10.0, "resets_at": mods.now + 3 * 86400.0}}}
        seven = [w.pct for w in mods.scopes.active_windows(state, room, cfg, mods.now) if w.name == "seven_day"]
        assert seven == [40.0]

    def test_cswaps_own_standby_rule_accepts_the_declared_account_too(self, mods):
        cfg = dict(mods.cfg, **NO_FIVE_HOUR)
        self._room(mods, cfg, weekly_only(0.0), a1=cswap_row(99.0, 50.0))
        view = importlib.import_module("cswap_accounts").load_view(cfg, mods.now)
        assert view.standby(mods.now).number == "2"


class TestMessagesNameAccountsAndScopes:
    def test_room_text_says_which_account_has_room_for_which_work(self, mods):
        room = trap_room(mods)
        windows = mods.scopes.active_windows(None, room, mods.cfg, mods.now)
        text = mods.scopes.room_text(room, windows, [FABLE], dict(mods.cfg, **NO_RESERVE), True, mods.now)
        assert "account 2" in text and "Fable" in text and "room for non-Fable work only" in text

    def test_room_text_never_says_monthly(self, mods):
        room = trap_room(mods)
        windows = mods.scopes.active_windows(None, room, mods.cfg, mods.now)
        assert "monthly" not in mods.scopes.room_text(room, windows, [OPUS], mods.cfg, True, mods.now)


class TestTranscriptFacts:
    def test_last_model_of_a_transcript(self, mods, tmp_path):
        p = tmp_path / "t.jsonl"
        append_entries(p, assistant_entry(FABLE, mods.now - 300), assistant_entry(OPUS, mods.now - 200),
                       limit_entry(mods.now - 100))
        assert mods.transcripts.last_model(p) == OPUS

    def test_turn_after_a_moment_that_died_on_the_limit_is_not_usable(self, mods, tmp_path):
        p = tmp_path / "t.jsonl"
        append_entries(p, assistant_entry(OPUS, mods.now - 300), limit_entry(mods.now - 10))
        assert mods.transcripts.usable_turn_after(p, mods.now - 60) is False

    def test_turn_after_a_moment_that_worked_is_usable(self, mods, tmp_path):
        p = tmp_path / "t.jsonl"
        append_entries(p, limit_entry(mods.now - 100), assistant_entry(OPUS, mods.now - 10))
        assert mods.transcripts.usable_turn_after(p, mods.now - 60) is True

    def test_no_turn_at_all_is_not_usable(self, mods, tmp_path):
        p = tmp_path / "t.jsonl"
        append_entries(p, assistant_entry(OPUS, mods.now - 300))
        assert mods.transcripts.usable_turn_after(p, mods.now - 60) is False

    def test_limit_death_is_read_from_rate_limit_info_not_the_cli_wording(self, mods, tmp_path):
        p = tmp_path / "t.jsonl"
        write_cswap(mods.guard, "2", {"1": cswap_row(10.0, 30.0, organizationUuid="org-1"),
                                      "2": cswap_row(100.0, 60.0, organizationUuid="org-2")})
        append_entries(p, org_entry("org-2", mods.now - 200), assistant_entry(FABLE, mods.now - 150),
                       limit_entry(mods.now - 100, resets_at=mods.now + 3600, disabled_reason="org_level_disabled_until"))
        text = mods.transcripts.limit_reason(p, mods.cfg)
        assert "account 2" in text and "five-hour" in text and "no money cap" in text

    def test_weekly_model_allowance_death_names_the_model(self, mods, tmp_path):
        p = tmp_path / "t.jsonl"
        append_entries(p, assistant_entry(FABLE, mods.now - 150), limit_entry(mods.now - 100, api_error="model_requires_usage_credits"))
        assert "weekly Fable allowance" in mods.transcripts.limit_reason(p, mods.cfg)

    def test_script_pins_are_read_as_models(self, mods):
        text = "agent('x', {model: 'fable'}); agent(\"y\", { model : \"opus\" })"
        assert sorted(mods.transcripts.script_models(text)) == ["fable", "opus"]


class TestBatchSize:
    @pytest.mark.parametrize("five,expected", [(0.0, 3), (12.0, 3), (40.0, 1), (70.0, 1)])
    def test_batch_follows_the_five_hour_room_to_the_line(self, mods, five, expected):
        windows = [W(mods, "five_hour", five, 3 * HOUR), W(mods, "seven_day", 10.0, 5 * 24 * HOUR)]
        assert mods.scopes.recommended_batch(windows, mods.cfg, mods.now)[0] == expected

    def test_batch_is_split_across_pipeline_stages(self, mods):
        windows = [W(mods, "five_hour", 0.0, 3 * HOUR)]
        assert mods.scopes.recommended_batch(windows, mods.cfg, mods.now, stages=2)[0] == 1

    def test_a_scarce_weekly_with_little_room_caps_the_batch(self, mods):
        windows = [W(mods, "five_hour", 0.0, 3 * HOUR), W(mods, "seven_day", 84.0, 3 * 24 * HOUR)]
        assert mods.scopes.recommended_batch(windows, mods.cfg, mods.now)[0] == 1


# --- a bigger plan on one account (account_plan_scale; owner, 2026-11-28: account 2's plan doubled) -----

DOUBLED = {"account_plan_scale": {"2": 2.0}}
# the research cap's settings (test_research_cap.py, the live config's)
RESEARCH_CAP = {"autonomous_cap": 0.95, "autonomous_cap_margin_points": 1.0, "threshold": 1.0, "hard_ceiling": 1.0,
                "workflow_threshold": 0.93, "weekly_reserve": 0, "weekly_launch_to_line": False}


def plan_windows(m, active: str, a1: tuple, a2: tuple):
    """cswap's readings of accounts 1 and 2 ((five, seven) each, weekly 3 days from its reset), `active`
    active: (room, the active account's windows as the gate and room.py read them)."""
    write_cswap(m.guard, active, {"1": cswap_row(*a1), "2": cswap_row(*a2)}, settings={"threshold": 97.0})
    room = m.scopes.load_room(m.cfg, m.now)
    return room, m.scopes.active_windows(None, room, m.cfg, m.now)


def plan_batch(m, active: str, extra: dict) -> tuple:
    """room.py --batch's answer with both accounts at five-hour 38 %, weekly 10 % (50 five-hour points
    to the 88 % line: 2 agents at 25 points, 4 at 12.5)."""
    _room, windows = plan_windows(m, active, (38.0, 10.0), (38.0, 10.0))
    return m.scopes.recommended_batch(windows, dict(m.cfg, max_agents_in_flight=8, **extra), m.now)


class TestAccountPlanScale:
    def test_a_doubled_plan_takes_twice_the_agents_of_the_same_window(self, mods):
        assert (plan_batch(mods, "1", DOUBLED)[0], plan_batch(mods, "2", DOUBLED)[0]) == (2, 4)

    def test_the_batch_notes_name_the_scaled_cost(self, mods):
        notes = plan_batch(mods, "2", DOUBLED)[1]
        assert "five_hour 38%: 50 points to 88% = 4 agent(s) at 12.5 points each" in notes

    def test_no_mapping_reproduces_todays_numbers(self, mods):
        n, notes = plan_batch(mods, "2", {})
        assert (n, notes[0]) == (2, "five_hour 38%: 50 points to 88% = 2 agent(s) at 25 points each")

    @pytest.mark.parametrize("bad", [0, -1, "x"])
    def test_a_bad_scale_counts_as_the_full_cost(self, mods, bad):
        assert plan_batch(mods, "2", {"account_plan_scale": {"2": bad}})[0] == 2

    def test_a_window_of_no_known_account_takes_the_full_cost(self, mods):
        windows = [W(mods, "five_hour", 38.0, 3 * HOUR)]
        assert mods.scopes.recommended_batch(windows, dict(mods.cfg, max_agents_in_flight=8, **DOUBLED),
                                             mods.now)[0] == 2

    def test_room_under_the_cap_uses_the_scaled_cost_on_account_2_only(self, mods):
        cfg = dict(mods.cfg, **RESEARCH_CAP, **DOUBLED)
        _r1, on_1 = plan_windows(mods, "1", (70.0, 30.0), (70.0, 30.0))
        _r2, on_2 = plan_windows(mods, "2", (70.0, 30.0), (70.0, 30.0))
        five_1 = {w.name: w for w in on_1}["five_hour"]
        five_2 = {w.name: w for w in on_2}["five_hour"]
        # 70 + 25 > 94 >= 70 + 12.5
        assert (mods.scopes.room_for(five_1, cfg, 1), mods.scopes.room_for(five_2, cfg, 1)) == (False, True)

    def test_a_switch_target_on_the_doubled_plan_holds_twice_the_agents(self, mods):
        room, _windows = plan_windows(mods, "1", (95.0, 30.0), (50.0, 30.0))      # 50 + 2 x 25 > 94 >= 50 + 2 x 12.5
        base = mods.scopes.standby(room, [OPUS], dict(mods.cfg, **RESEARCH_CAP), True, mods.now, agents=2)
        scaled = mods.scopes.standby(room, [OPUS], dict(mods.cfg, **RESEARCH_CAP, **DOUBLED), True, mods.now, agents=2)
        assert (base, scaled.number) == (None, "2")


# --- a research cap of its own for one account (account_autonomous_cap, since 2026-12-05) ------------------------------------------------

ULTRA_97 = {"account_autonomous_cap": {"2": 0.97}}


def ultra_cfg(m, **extra) -> dict:
    return {**m.cfg, **RESEARCH_CAP, **ULTRA_97, **extra}


def weekly_of(m, active: str, a1: tuple, a2: tuple):
    """The active account's weekly window as the gate reads it (it carries its account)."""
    _room, windows = plan_windows(m, active, a1, a2)
    return {w.name: w for w in windows}["seven_day"]


class TestAccountAutonomousCap:
    def test_the_listed_account_stops_at_its_own_cap_less_the_margin(self, mods):
        cfg = ultra_cfg(mods)
        assert (mods.scopes.cap_pct(cfg, "2"), mods.scopes.cap_pct(cfg, "1"), mods.scopes.cap_pct(cfg)) == (96.0, 94.0, 94.0)

    @pytest.mark.parametrize("bad", [0, -0.5, 1.5, True, "0.97", None, float("nan"), float("inf")])
    def test_an_invalid_value_is_the_global_cap(self, mods, bad):
        cfg = dict(mods.cfg, **RESEARCH_CAP, account_autonomous_cap={"2": bad})
        assert mods.scopes.cap_pct(cfg, "2") == 94.0

    def test_the_override_never_turns_the_cap_on(self, mods):
        assert mods.scopes.cap_pct(ultra_cfg(mods, autonomous_cap=0), "2") is None

    def test_room_for_an_agent_on_account_2_only(self, mods):
        cfg = ultra_cfg(mods)
        on_1 = weekly_of(mods, "1", (10.0, 92.0), (10.0, 92.0))
        on_2 = weekly_of(mods, "2", (10.0, 92.0), (10.0, 92.0))
        # 92 + 3.5 > 94, <= 96
        assert (mods.scopes.room_for(on_1, cfg, 1), mods.scopes.room_for(on_2, cfg, 1)) == (False, True)

    def test_account_2_is_judged_hard_only_at_its_own_cap(self, mods):
        cfg = ultra_cfg(mods)
        _r, at_95 = plan_windows(mods, "2", (10.0, 99.0), (10.0, 95.0))
        _r, at_96 = plan_windows(mods, "2", (10.0, 99.0), (10.0, 96.0))
        assert (mods.scopes.assess(at_95, [OPUS], cfg, True, mods.now).hard,
                mods.scopes.assess(at_96, [OPUS], cfg, True, mods.now).hard) == (False, True)

    def test_account_1_in_the_same_config_is_hard_at_the_global_cap(self, mods):
        _r, at_94 = plan_windows(mods, "1", (10.0, 94.0), (10.0, 99.0))
        assert mods.scopes.assess(at_94, [OPUS], ultra_cfg(mods), True, mods.now).hard is True

    def test_a_launch_switches_to_account_2_with_room_under_its_cap(self, mods):
        room, windows = plan_windows(mods, "1", (10.0, 94.0), (10.0, 92.0))         # 92 + 3.5 <= 96
        v = mods.scopes.verdict("workflow", windows, room, [OPUS], ultra_cfg(mods), False, mods.now)
        assert (v.ok, v.how, v.standby.number) == (True, "switch", "2")

    def test_without_the_key_the_same_launch_waits(self, mods):
        room, windows = plan_windows(mods, "1", (10.0, 94.0), (10.0, 92.0))         # 92 + 3.5 > 94
        v = mods.scopes.verdict("workflow", windows, room, [OPUS], dict(mods.cfg, **RESEARCH_CAP), False, mods.now)
        assert (v.ok, v.how) == (False, "wait")

    def test_a_target_refused_names_its_own_cap(self, mods):
        room, _windows = plan_windows(mods, "1", (10.0, 99.0), (10.0, 95.0))
        why = mods.scopes.fits(room, room.accounts["2"], [OPUS], ultra_cfg(mods), True, mods.now)[2]
        assert "under the research cap 96%" in why

    def test_the_batch_on_account_2_fills_to_its_own_cap(self, mods):
        _room, windows = plan_windows(mods, "2", (10.0, 89.0), (10.0, 89.0))
        n, notes = mods.scopes.recommended_batch(windows, ultra_cfg(mods), mods.now)
        assert (n, "seven_day 89%: 7 points to 96% = 2 agent(s) at 3.5 points each" in notes) == (2, True)

    def test_the_batch_on_account_1_keeps_the_global_cap(self, mods):
        _room, windows = plan_windows(mods, "1", (10.0, 89.0), (10.0, 89.0))
        n, notes = mods.scopes.recommended_batch(windows, ultra_cfg(mods), mods.now)
        assert (n, "seven_day 89%: 5 points to 94% = 1 agent(s) at 3.5 points each" in notes) == (1, True)

    def test_a_window_of_no_known_account_keeps_the_global_cap(self, mods):
        windows = [W(mods, "five_hour", 10.0, 3 * HOUR), W(mods, "seven_day", 89.0, 3 * 24 * HOUR)]
        assert mods.scopes.recommended_batch(windows, ultra_cfg(mods), mods.now)[0] == 1

    def test_no_key_reproduces_todays_numbers(self, mods):
        cfg = dict(mods.cfg, **RESEARCH_CAP)
        _room, windows = plan_windows(mods, "2", (10.0, 89.0), (10.0, 89.0))
        assert (mods.scopes.cap_pct(cfg), mods.scopes.recommended_batch(windows, cfg, mods.now)[0]) == (94.0, 1)
