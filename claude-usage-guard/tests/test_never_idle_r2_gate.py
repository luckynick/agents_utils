"""Never idle, fix round 3 (verification round 2): the gate's findings.

From the round-2 refuter (verify_refute_r2.md: F2, F3, F4) and the round-2 test verifier
(verify_tests_r2.md: F1, F2), moved here from scratch/refute/test_refute_r2.py and
verify_r2_replay/test_verify_r2_probes.py once green, plus the paths their tests did not cover:
  refute F2 - a plain session paused on a model's allowance is handed the --paused sentinel arm, never the
              auto-resume watcher's promise (whose predicate cannot see a scoped allowance), and is not forked;
  refute F3 - the resume of a run that has no end record and wrote within sentinel_stale_run_seconds is
              refused (it may still be running: an agent inside a long tool call);
  refute F4 - an allowance death is recorded once, on the account that made the call (its credential_org
              however far back, else the account active at the death's time), so a resume on the account the
              sentinel switched to is not refused by a re-attributed death;
  tests F1  - a run the gate let through with a batch (the weekly band, or args.batch) runs at most that
              many agents at once;
  tests F2  - a failed guard switch is retried after guard_switch_retry_seconds, not on every call.

Real entrypoints as subprocesses, scratch guard dirs under pytest's tmp_path, fakes only at cswap's and
claude's CLIs. No conditionals in tests.
"""
from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path

import pytest

from never_idle_lab import (
    NO_RESERVE,
    FABLE,
    OPUS,
    ROOM,
    SWITCH,
    arm_command,
    cswap_calls,
    decide,
    env_for,
    output_of,
    payload,
    quiet_session,
    reap,  # noqa: F401 - fixture
    start_sentinel,
    wait_for,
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
from never_idle_r2_lab import resumed_fan_out, working_fable_run

pytestmark = pytest.mark.usefixtures("reap")


def decisions(guard: Path) -> str:
    p = guard / "never_idle.log"
    return p.read_text() if p.exists() else ""


def ended(proc, timeout: float) -> bool:
    return bool(wait_for(lambda: proc.poll() is not None, timeout))


def watching(guard: Path, s: dict) -> bool:
    def state():
        p = guard / "sentinels" / f"{s['session_id']}.json"
        return json.loads(p.read_text()).get("state") == "watching" if p.exists() else False
    return bool(wait_for(state, 10))


FRESH_BOTH = rows_at((10.0, 30.0), (10.0, 30.0))


# --- refute F2: a plain session paused on a scoped allowance --------------------------------------------------

class TestF2APlainSessionPausedOnAScopedAllowance:
    def rows(self):
        return rows_at((10.0, 30.0), (10.0, 30.0), a1_fable=100.0, a2_fable=100.0)

    def test_a_session_nothing_will_wake_is_handed_the_paused_sentinel_arm_not_a_watcher_promise(self, tmp_path):
        guard = guard_dir(tmp_path, 10.0, 30.0, rows=self.rows(), cfg_extra={"auto_resume": True})
        s = quiet_session(tmp_path, parent_model=FABLE)
        reason = decide(guard, payload(s, "Bash")) or ""
        assert (arm_command(s, "--paused") in reason, "resumed automatically" in reason) == (True, False), reason

    def test_the_watcher_does_not_fork_a_session_the_gate_still_refuses(self, tmp_path):
        guard = guard_dir(tmp_path, 10.0, 30.0, rows=self.rows(), cfg_extra={"auto_resume": True})
        log = tmp_path / "fake_probe_claude" / "claude_calls.jsonl"      # the watcher's claude_bin records its argv
        s = quiet_session(tmp_path, parent_model=FABLE)
        first = decide(guard, payload(s, "Bash"))
        forked = wait_for(lambda: any("--resume" in line for line in (log.read_text().splitlines() if log.exists() else [])), 12)
        still_refused = decide(guard, payload(s, "Bash")) is not None
        assert first is not None and still_refused
        assert not forked, f"forked while the gate refuses the same call: {log.read_text()}"


# --- refute F3: the resume of a run that may still be running -------------------------------------------------

class TestF3TheResumeOfARunThatMayStillBeRunning:
    def test_the_resume_of_a_run_that_is_still_running_is_refused(self, tmp_path):
        guard = guard_dir(tmp_path, 10.0, 30.0, rows=FRESH_BOTH, cfg_extra={"workflow_live_window_seconds": 2})
        s = new_session(tmp_path)
        run = add_run(s, "wf_long", [{"id": "a0", "model": OPUS}], status=None)
        time.sleep(2.5)                                                              # the agent's tool call runs on
        fake_live_sentinel(guard, s)
        resume = {"scriptPath": run["script_path"], "resumeFromRunId": "wf_long"}
        reason = decide(guard, payload(s, "Workflow", resume)) or ""
        assert ("wf_long" in reason, "may still be running" in reason) == (True, True), reason + decisions(guard)

    def test_control_the_resume_is_allowed_once_the_run_has_been_quiet_past_the_stale_window(self, tmp_path):
        guard = guard_dir(tmp_path, 10.0, 30.0, rows=FRESH_BOTH,
                          cfg_extra={"workflow_live_window_seconds": 1, "sentinel_stale_run_seconds": 2})
        s = new_session(tmp_path)
        run = add_run(s, "wf_long", [{"id": "a0", "model": OPUS}], status=None)
        time.sleep(2.5)
        fake_live_sentinel(guard, s)
        resume = {"scriptPath": run["script_path"], "resumeFromRunId": "wf_long"}
        assert decide(guard, payload(s, "Workflow", resume)) is None, decisions(guard)


# --- refute F4: an allowance death is recorded once, on the account that made the call --------------------------

def fable_rows():
    return rows_at((10.0, 30.0), (10.0, 30.0), a1_fable=100.0, a2_fable=40.0)


def scope_deaths(guard: Path) -> dict:
    return json.loads((guard / "scope_deaths.json").read_text())


class TestF4TheResumeOnTheAccountTheSentinelSwitchedTo:
    def test_the_resume_is_allowed_on_the_account_the_sentinel_switched_to(self, tmp_path):
        guard = guard_dir(tmp_path, 10.0, 30.0, rows=fable_rows())
        s = new_session(tmp_path)
        proc = start_sentinel(guard, s)
        assert watching(guard, s)
        run = working_fable_run(s, "wf_f", [time.time() - 20, time.time() - 10])
        assert ended(proc, 25), output_of(proc)
        fake_live_sentinel(guard, s)                                                # the turn re-armed
        resume = {"scriptPath": run["script_path"], "resumeFromRunId": "wf_f"}
        reason = decide(guard, payload(s, "Workflow", resume))
        assert reason is None, f"{reason}\n\nscope_deaths.json: {json.dumps(scope_deaths(guard), indent=1)}"

    def test_the_deaths_are_recorded_on_the_account_that_made_the_calls_only(self, tmp_path):
        guard = guard_dir(tmp_path, 10.0, 30.0, rows=fable_rows())
        s = new_session(tmp_path)
        proc = start_sentinel(guard, s)
        assert watching(guard, s)
        run = working_fable_run(s, "wf_f", [time.time() - 20, time.time() - 10])
        assert ended(proc, 25), output_of(proc)
        fake_live_sentinel(guard, s)
        decide(guard, payload(s, "Workflow", {"scriptPath": run["script_path"], "resumeFromRunId": "wf_f"}))
        assert sorted(scope_deaths(guard)) == ["1"], json.dumps(scope_deaths(guard), indent=1)

    def test_control_deaths_whose_org_is_within_the_tail_are_recorded_on_the_right_account_only(self, tmp_path):
        guard = guard_dir(tmp_path, 10.0, 30.0, rows=fable_rows())
        s = new_session(tmp_path)
        proc = start_sentinel(guard, s)
        assert watching(guard, s)
        run = working_fable_run(s, "wf_f", [time.time() - 20, time.time() - 10], pad_bytes=100)
        assert ended(proc, 25), output_of(proc)
        fake_live_sentinel(guard, s)
        resume = {"scriptPath": run["script_path"], "resumeFromRunId": "wf_f"}
        assert decide(guard, payload(s, "Workflow", resume)) is None, decisions(guard)


class TestF4ADeathWithNoOrgIsRecordedOnTheAccountActiveAtItsTime:
    def test_after_a_guard_switch_the_gate_records_the_deaths_on_the_account_switched_from(self, tmp_path):
        guard = guard_dir(tmp_path, 10.0, 30.0, rows=fable_rows())
        s = new_session(tmp_path)
        run = working_fable_run(s, "wf_o", [time.time() - 20, time.time() - 10], org=None)   # an older CLI: no org
        helper = subprocess.run([sys.executable, str(SWITCH), "--to", "2", "--reason", "test", "--models", FABLE],
                                env=env_for(guard), capture_output=True, text=True, timeout=60)
        assert json.loads((guard / "cswap" / "sequence.json").read_text())["activeAccountNumber"] == 2, helper.stderr
        fake_live_sentinel(guard, s)
        reason = decide(guard, payload(s, "Workflow", {"scriptPath": run["script_path"], "resumeFromRunId": "wf_o"}))
        assert (reason, sorted(scope_deaths(guard))) == (None, ["1"]), reason


# --- tests F1: the weekly band is one batch --------------------------------------------------------------------

def account_2_at_0711(tmp_path: Path) -> Path:
    """The active account as account 2 was at 2026-10-11 07:11: five-hour 0 %, weekly 59 %, Fable weekly 87 %
    38 h before its reset; the other account exhausted (no switch target)."""
    rows = rows_at((0.0, 59.0), (100.0, 40.0), a1_fable=87.0, a2_fable=74.0, a2_five_reset_in=2.6 * HOUR)
    return guard_dir(tmp_path, five=0.0, seven=59.0, rows=rows, cfg_extra=dict(NO_RESERVE, max_agents_in_flight=4))


def first_four_calls(guard: Path, s: dict) -> list:
    return [decide(guard, payload(s, "Bash", tool_use_id=f"toolu_n{i}")) is None for i in range(4)]


class TestARunLetThroughWithABatchRunsThatBatch:
    def test_control_room_py_gives_one_agent_in_the_band(self, tmp_path):
        guard = account_2_at_0711(tmp_path)
        out = subprocess.run([sys.executable, str(ROOM), "--batch", "--models", FABLE], env=env_for(guard),
                             capture_output=True, text=True, timeout=60)
        assert out.stdout.splitlines()[0].strip() == "1", out.stdout + out.stderr

    def test_a_run_resumed_in_the_band_gets_one_batch_not_the_global_cap(self, tmp_path):
        guard = account_2_at_0711(tmp_path)
        s = new_session(tmp_path)
        add_run(s, "wf_gen-40", [{"id": f"g{i}", "model": FABLE, "died": "usage_limit_reached"} for i in range(3)])
        fake_live_sentinel(guard, s)
        resume = {"scriptPath": "/x.js", "resumeFromRunId": "wf_gen-40", "args": {"batch": 1}}
        assert decide(guard, payload(s, "Workflow", resume, tool_use_id="toolu_wf")) is None, decisions(guard)
        assert "allow-weekly-to-line" in decisions(guard)
        resumed_fan_out(s, "wf_gen-40", 4)
        assert first_four_calls(guard, s) == [True, False, False, False], decisions(guard)

    def test_the_band_caps_the_run_even_when_the_call_names_no_batch(self, tmp_path):
        guard = account_2_at_0711(tmp_path)
        s = new_session(tmp_path)
        add_run(s, "wf_gen-40", [{"id": f"g{i}", "model": FABLE, "died": "usage_limit_reached"} for i in range(3)])
        fake_live_sentinel(guard, s)
        resume = {"scriptPath": "/x.js", "resumeFromRunId": "wf_gen-40"}
        assert decide(guard, payload(s, "Workflow", resume, tool_use_id="toolu_wf")) is None, decisions(guard)
        resumed_fan_out(s, "wf_gen-40", 4)
        assert first_four_calls(guard, s) == [True, False, False, False], decisions(guard)

    def test_an_explicit_args_batch_caps_the_run_outside_the_band_too(self, tmp_path):
        guard = guard_dir(tmp_path, 10.0, 30.0, rows=FRESH_BOTH, cfg_extra={"max_agents_in_flight": 4})
        s = new_session(tmp_path)
        add_run(s, "wf_gen-41", [{"id": f"g{i}", "model": FABLE, "died": "usage_limit_reached"} for i in range(3)])
        fake_live_sentinel(guard, s)
        resume = {"scriptPath": "/x.js", "resumeFromRunId": "wf_gen-41", "args": {"batch": 2}}
        assert decide(guard, payload(s, "Workflow", resume, tool_use_id="toolu_wf")) is None, decisions(guard)
        resumed_fan_out(s, "wf_gen-41", 4)
        assert first_four_calls(guard, s) == [True, True, False, False], decisions(guard)

    def test_control_without_a_batch_the_global_cap_holds(self, tmp_path):
        guard = guard_dir(tmp_path, 10.0, 30.0, rows=FRESH_BOTH, cfg_extra={"max_agents_in_flight": 3})
        s = new_session(tmp_path)
        add_run(s, "wf_gen-42", [{"id": f"g{i}", "model": FABLE, "died": "usage_limit_reached"} for i in range(3)])
        fake_live_sentinel(guard, s)
        resume = {"scriptPath": "/x.js", "resumeFromRunId": "wf_gen-42"}
        assert decide(guard, payload(s, "Workflow", resume, tool_use_id="toolu_wf")) is None, decisions(guard)
        resumed_fan_out(s, "wf_gen-42", 4)
        assert first_four_calls(guard, s) == [True, True, True, False], decisions(guard)


# --- tests F2: a failed guard switch is retried after guard_switch_retry_seconds --------------------------------

def over_the_line_with_a_target(tmp_path: Path, **cfg_extra) -> tuple:
    guard = guard_dir(tmp_path, five=91.0, rows={"1": cswap_row(91.0, 30.0), "2": cswap_row(5.0, 20.0)},
                      cfg_extra=cfg_extra)
    (tmp_path / "fake_cswap_bin" / "fake_cswap_control.json").write_text(json.dumps({"fail": True}))
    return guard, tmp_path / "fake_cswap_bin" / "cswap_calls.jsonl"


def switch_runs(log: Path) -> int:
    return len([c for c in cswap_calls(log) if c[:1] == ["switch"]])


class TestAFailedSwitchIsRetriedAfterTheRetryWait:
    def test_a_failing_cswap_switch_is_not_run_again_on_every_call(self, tmp_path):
        guard, log = over_the_line_with_a_target(tmp_path)
        s = new_session(tmp_path)
        for _ in range(5):
            decide(guard, payload(s, "Bash"))
            time.sleep(1.0)                               # the detached helper has finished meanwhile
        assert switch_runs(log) == 1, f"{switch_runs(log)} cswap switch runs within ~5 s"

    def test_it_is_retried_once_the_retry_wait_has_passed(self, tmp_path):
        guard, log = over_the_line_with_a_target(tmp_path, guard_switch_retry_seconds=2)
        s = new_session(tmp_path)
        decide(guard, payload(s, "Bash"))
        assert wait_for(lambda: switch_runs(log) == 1, 10)
        time.sleep(3.0)
        decide(guard, payload(s, "Bash"))
        assert wait_for(lambda: switch_runs(log) == 2, 10), switch_runs(log)

    def test_control_a_successful_switch_is_not_repeated_inside_the_cooldown(self, tmp_path):
        guard = guard_dir(tmp_path, five=91.0, rows={"1": cswap_row(91.0, 30.0), "2": cswap_row(5.0, 20.0)})
        log = tmp_path / "fake_cswap_bin" / "cswap_calls.jsonl"
        s = new_session(tmp_path)
        for _ in range(3):
            decide(guard, payload(s, "Bash"))
            time.sleep(1.0)
            seq = guard / "cswap" / "sequence.json"
            doc = json.loads(seq.read_text())
            doc["activeAccountNumber"] = 1                # as if the switch had not landed in cswap's view
            seq.write_text(json.dumps(doc))
        assert switch_runs(log) == 1


# --- verification round 3, N1 and N2: two paths only that round's probes pinned (verify_r3_mutants) -------------

class TestF4AnOrgBeyondTheTailNamesTheAccount:
    """N1: transcripts.last_org - a death whose credential_org sits beyond the 64 KB tail, on account 2's org,
    while account 1 is active and no switch is known: recorded on account 2 (the org), not on account 1."""

    def test_a_death_on_account_2s_org_beyond_the_tail_is_recorded_on_account_2(self, tmp_path):
        guard = guard_dir(tmp_path, 10.0, 30.0, rows=rows_at((10.0, 30.0), (10.0, 30.0), a1_fable=40.0, a2_fable=40.0))
        s = new_session(tmp_path)
        run = working_fable_run(s, "wf_o2", [time.time() - 20, time.time() - 10], org="org-2")
        fake_live_sentinel(guard, s)
        reason = decide(guard, payload(s, "Workflow", {"scriptPath": run["script_path"], "resumeFromRunId": "wf_o2"}))
        assert (reason, sorted(scope_deaths(guard))) == (None, ["2"]), f"{reason}\n{json.dumps(scope_deaths(guard), indent=1)}"


class TestANewLaunchInTheBandRunsOneBatch:
    """N2: a NEW Workflow launch (no resumeFromRunId) let through in the weekly band - its run (bound by
    workflow_claim_seconds, run_batches.json run_id null) runs one agent at a time."""

    def test_a_new_launch_in_the_band_runs_one_agent_at_a_time(self, tmp_path):
        guard = account_2_at_0711(tmp_path)
        s = new_session(tmp_path)
        script = Path(s["session_dir"]) / "flow-new.js"
        script.write_text("export const meta = {name: 'gen'}\nagent('g', {model: 'claude-fable-5-1'})\n")
        fake_live_sentinel(guard, s)
        assert decide(guard, payload(s, "Workflow", {"scriptPath": str(script)}, tool_use_id="toolu_wf")) is None, \
            decisions(guard)
        assert "allow-weekly-to-line" in decisions(guard), decisions(guard)
        add_run(s, "wf_new", [{"id": f"n{i}", "model": FABLE, "tool_use_ids": [f"toolu_n{i}"], "started_ago": -1.0}
                              for i in range(4)], status=None)
        assert first_four_calls(guard, s) == [True, False, False, False], decisions(guard)
