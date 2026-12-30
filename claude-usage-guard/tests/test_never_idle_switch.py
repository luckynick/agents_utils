"""guard_switch.py: the guard switches accounts itself instead of waiting for cswap.

The helper runs `cswap switch N --json` (here a fake cswap that rewrites sequence.json the
way the real one does), at most once per cooldown, only onto an account that still has
room when it runs, and watches for a reversal: if the active account goes back while the
target was healthy, the running cswap daemon disagrees (a misread mode), so the guard
stops switching and says so instead of ping-ponging.
"""
from __future__ import annotations

import importlib
import json
import time
from pathlib import Path

import pytest

from never_idle_lab import (
    NI,
    OPUS,
    PACKAGE,
    SWITCH,
    cswap_calls,
    cswap_row,
    decide,
    make_fake_cswap,
    payload,
    quiet_session,
    reap,  # noqa: F401 - fixture
    run,
    wait_for,
    write_config,
    write_cswap,
    write_state,
)

pytestmark = pytest.mark.usefixtures("reap")


def switch_guard(tmp_path: Path, control: dict | None = None, a2_five: float = 5.0,
                 cfg_extra: dict | None = None) -> tuple[Path, Path]:
    guard = tmp_path / "guard"
    cswap_bin, calls_log = make_fake_cswap(tmp_path, guard / "cswap", control)
    write_config(guard, dict(NI, cswap_bin=str(cswap_bin), **(cfg_extra or {})))
    write_cswap(guard, "1", {"1": cswap_row(92.0, 30.0), "2": cswap_row(a2_five, 20.0)}, settings={"threshold": 97.0})
    write_state(guard, {"five_hour": {"used_percentage": 92.0, "resets_at": time.time() + 3600}})
    return guard, calls_log


def helper(guard: Path, to: str = "2"):
    return run(SWITCH, "", guard, "--to", to, "--reason", "test", "--models", OPUS, timeout=60)


def active(guard: Path) -> int:
    return json.loads((guard / "cswap" / "sequence.json").read_text())["activeAccountNumber"]


def state(guard: Path) -> dict:
    return json.loads((guard / "switch_state.json").read_text())


class TestOneSwitch:
    def test_switches_once_and_records_it(self, tmp_path):
        guard, calls_log = switch_guard(tmp_path)
        assert helper(guard).returncode == 0
        assert cswap_calls(calls_log) == [["switch", "2", "--json"]]
        assert (active(guard), state(guard)["result"], state(guard)["from"], state(guard)["to"]) == (2, "switched", "1", "2")

    def test_logs_carry_account_numbers_never_emails(self, tmp_path):
        guard, _ = switch_guard(tmp_path)
        helper(guard)
        log = (guard / "cswap.log").read_text()
        assert "guard-switch" in log and "1 -> 2" in log
        assert "@" not in log and "@" not in (guard / "switch_state.json").read_text()

    def test_no_second_switch_inside_the_cooldown(self, tmp_path):
        guard, calls_log = switch_guard(tmp_path)
        helper(guard)
        seq = json.loads((guard / "cswap" / "sequence.json").read_text())
        (guard / "cswap" / "sequence.json").write_text(json.dumps(dict(seq, activeAccountNumber=1)))
        helper(guard)
        assert cswap_calls(calls_log) == [["switch", "2", "--json"]]

    def test_target_that_lost_its_room_is_not_switched_to(self, tmp_path):
        guard, calls_log = switch_guard(tmp_path, a2_five=95.0)
        helper(guard)
        assert (cswap_calls(calls_log), state(guard)["result"]) == ([], "skipped")

    def test_failed_cswap_is_recorded_and_leaves_the_account(self, tmp_path):
        guard, _ = switch_guard(tmp_path, control={"fail": True})
        helper(guard)
        assert (state(guard)["result"], active(guard)) == ("failed", 1)


class TestFight:
    def test_an_undone_switch_stops_guard_switching(self, tmp_path):
        guard, calls_log = switch_guard(tmp_path, control={"undo_after": 1})
        helper(guard)
        assert json.loads((guard / "switch_fight.json").read_text())["to"] == "2"

    def test_after_a_fight_the_gate_falls_back_to_letting_cswap_switch(self, tmp_path):
        guard, calls_log = switch_guard(tmp_path, control={"undo_after": 1})
        helper(guard)
        s = quiet_session(tmp_path)
        assert decide(guard, payload(s, "Bash")) is None
        time.sleep(1.0)
        assert cswap_calls(calls_log) == [["switch", "2", "--json"]]
        assert "decision=allow-standby " in (guard / "never_idle.log").read_text()


class TestRequest:
    def test_concurrent_requests_spawn_one_switch(self, tmp_path, monkeypatch):
        guard, calls_log = switch_guard(tmp_path)
        monkeypatch.setenv("CLAUDE_USAGE_GUARD_DIR", str(guard))
        monkeypatch.setenv("CLAUDE_USAGE_GUARD_CSWAP_DIR", str(guard / "cswap"))
        monkeypatch.syspath_prepend(str(PACKAGE))
        gs = importlib.import_module("guard_switch")
        gc = importlib.import_module("guard_common")
        cfg = gc.load_config()
        for _ in range(5):
            gs.request("2", "test", [OPUS], cfg, time.time())
        assert wait_for(lambda: cswap_calls(calls_log), 10)
        time.sleep(1.5)
        assert cswap_calls(calls_log) == [["switch", "2", "--json"]]
