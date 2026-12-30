"""Pre-existing guard bugs fixed with the never-idle build (fix-bug protocol: each test
here failed against the unchanged scratch copies before the fix).

RC5  - at the hard ceiling the gate refused FINISHED results (StructuredOutput) of agents
       that were already running, and of calls it could not attribute: 56-77 minutes of
       agent work lost three times on 2026-10-10/11 (forensics section 6, RC5). Denying the
       call never saved an API call - the model had already produced it.
RC14 - the pause text promised "an auto-resume watcher ... will resume this session"
       to sessions the watcher then skipped (self-scheduled, workflows recorded), so a
       session believed something would wake it and nothing did.
must-fix 1 (critic) - resume_watcher forked a session that had armed a usage-guard
       sentinel: the sentinel wakes the session in place, so a headless fork would run in
       parallel with it (the 2026-09-20 fork edited the same files as the live session).
"""
from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from never_idle_lab import (
    LEGACY,
    NI,
    TID,
    WATCHER,
    decide,
    make_fake_claude,
    make_session,
    payload,
    quiet_session,
    read_calls,
    run,
    wait_for,
    write_agent_transcript,
    write_config,
    write_state,
)

MODES = [pytest.param(LEGACY, id="legacy"), pytest.param(NI, id="never-idle")]


def hard_guard(tmp_path: Path, cfg: dict) -> Path:
    guard = tmp_path / "guard"
    write_config(guard, cfg)
    write_state(guard, {"five_hour": {"used_percentage": 98.0, "resets_at": time.time() + 3600}})
    (guard / "pause_episode.json").write_text(json.dumps(
        {"started_at": time.time() - 100, "window": "five_hour", "resets_at": time.time() + 3600}))
    return guard


class TestHardCeilingKeepsFinishedResults:
    @pytest.mark.parametrize("cfg", MODES)
    def test_result_of_an_agent_running_before_the_pause_is_kept(self, tmp_path, cfg):
        guard = hard_guard(tmp_path, cfg)
        s = make_session(tmp_path)
        write_agent_transcript(s["run_dir"] / "agent-a1.jsonl", time.time() - 200, [TID, "toolu_so"])
        assert decide(guard, payload(s, "StructuredOutput", {"result": "x"}, tool_use_id="toolu_so")) is None

    @pytest.mark.parametrize("cfg", MODES)
    def test_other_tools_of_that_agent_are_still_denied(self, tmp_path, cfg):
        guard = hard_guard(tmp_path, cfg)
        s = make_session(tmp_path)
        write_agent_transcript(s["run_dir"] / "agent-a1.jsonl", time.time() - 200, [TID, "toolu_so"])
        assert decide(guard, payload(s, "Bash", tool_use_id=TID)) is not None

    @pytest.mark.parametrize("cfg", MODES)
    def test_unattributed_result_is_kept(self, tmp_path, cfg):
        guard = hard_guard(tmp_path, cfg)
        s = make_session(tmp_path)
        assert decide(guard, payload(s, "StructuredOutput", {"result": "x"}, tool_use_id="toolu_nowhere")) is None

    @pytest.mark.parametrize("cfg", MODES)
    def test_result_of_an_agent_started_after_the_pause_is_refused(self, tmp_path, cfg):
        guard = hard_guard(tmp_path, cfg)
        s = make_session(tmp_path)
        write_agent_transcript(s["run_dir"] / "agent-a2.jsonl", time.time() - 10, ["toolu_late"])
        assert decide(guard, payload(s, "StructuredOutput", {"result": "x"}, tool_use_id="toolu_late")) is not None

    @pytest.mark.parametrize("cfg", MODES)
    def test_session_without_subagents_gets_no_structured_output_bypass(self, tmp_path, cfg):
        guard = hard_guard(tmp_path, cfg)
        s = quiet_session(tmp_path)
        assert decide(guard, payload(s, "StructuredOutput", {"result": "x"})) is not None


def over_guard(tmp_path: Path, cfg: dict) -> Path:
    guard = tmp_path / "guard"
    write_config(guard, dict(cfg, auto_resume=True, claude_bin="/bin/false"))
    write_state(guard, {"five_hour": {"used_percentage": 96.0, "resets_at": time.time() + 3600}})
    return guard


PROMISE = "resumed automatically"


class TestWatcherPromiseOnlyWhenTheWatcherForks:
    @pytest.mark.parametrize("cfg", MODES)
    def test_self_scheduled_session_is_not_promised_a_fork(self, tmp_path, cfg):
        guard = over_guard(tmp_path, cfg)
        s = quiet_session(tmp_path)
        assert decide(guard, payload(s, "Bash")) is not None
        assert decide(guard, payload(s, "ScheduleWakeup", {"delaySeconds": 900})) is None
        assert PROMISE not in decide(guard, payload(s, "Bash"))

    @pytest.mark.parametrize("cfg", MODES)
    def test_session_whose_runs_were_recorded_is_not_promised_a_fork_after_they_ended(self, tmp_path, cfg):
        guard = over_guard(tmp_path, cfg)
        s = quiet_session(tmp_path)
        (guard / "paused_sessions.json").write_text(json.dumps({s["session_id"]: {
            "cwd": str(tmp_path), "denied_at": time.time() - 600, "first_denied_at": time.time() - 600,
            "resets_at": time.time() + 3600,
            "workflows": {"wf_gone": {"script_path": "/s.js", "transcript_dir": "/t", "agents_started": 2,
                                      "agents_done": 0}}}}))
        assert PROMISE not in decide(guard, payload(s, "Bash"))

    @pytest.mark.parametrize("cfg", MODES)
    def test_session_with_a_sentinel_is_not_promised_a_fork(self, tmp_path, cfg):
        guard = over_guard(tmp_path, cfg)
        s = quiet_session(tmp_path)
        (guard / "sentinels").mkdir()
        (guard / "sentinels" / f"{s['session_id']}.json").write_text(json.dumps(
            {"pid": 999999, "session_id": s["session_id"], "state": "exited", "heartbeat_at": time.time() - 900}))
        assert PROMISE not in decide(guard, payload(s, "Bash"))

    def test_plain_session_is_still_promised_the_fork_it_gets(self, tmp_path):
        guard = over_guard(tmp_path, LEGACY)
        s = quiet_session(tmp_path)
        assert PROMISE in decide(guard, payload(s, "Bash"))

    def test_with_never_idle_a_plain_session_is_handed_the_paused_sentinel_arm_instead(self, tmp_path):
        """Fix round 3 (refute F2 of verification round 2): the watcher's predicate cannot see a model's
        scoped allowance, so with never_idle the sentinel (judging per scope) wakes a paused session; this
        test asserted the watcher's promise for the never-idle mode too, which locked that bug in."""
        guard = over_guard(tmp_path, NI)
        s = quiet_session(tmp_path)
        reason = decide(guard, payload(s, "Bash")) or ""
        assert (PROMISE in reason, "--paused" in reason) == (False, True), reason


class TestWatcherNeverForksASentinelSession:
    def _guard(self, tmp_path):
        bin_path, calls_log = make_fake_claude(tmp_path)
        guard = tmp_path / "guard"
        write_config(guard, {"claude_bin": str(bin_path), "resume_delay_seconds": 0, "watcher_poll_seconds": 1})
        (guard / "paused_sessions.json").write_text(json.dumps({
            "sess-armed": {"cwd": str(tmp_path), "resets_at": time.time() - 60},
            "sess-plain": {"cwd": str(tmp_path), "resets_at": time.time() - 60},
        }))
        (guard / "sentinels").mkdir()
        (guard / "sentinels" / "sess-armed.json").write_text(json.dumps(
            {"pid": 999999, "session_id": "sess-armed", "state": "exited", "heartbeat_at": time.time() - 900}))
        return guard, calls_log

    def test_sentinel_session_is_skipped_and_the_reason_logged(self, tmp_path):
        guard, calls_log = self._guard(tmp_path)
        proc = run(WATCHER, "", guard, "--foreground")
        assert proc.returncode == 0, proc.stderr
        assert wait_for(lambda: read_calls(calls_log), 10)        # the detached fork logs its call
        time.sleep(0.5)                                           # room for a wrong second fork to log too
        assert [c["argv"][1] for c in read_calls(calls_log)] == ["sess-plain"]
        assert "not forking session sess-armed" in proc.stdout
        assert "sentinel" in proc.stdout

    def test_skipped_sentinel_session_leaves_the_registry(self, tmp_path):
        guard, _ = self._guard(tmp_path)
        assert run(WATCHER, "", guard, "--foreground").returncode == 0
        assert json.loads((guard / "paused_sessions.json").read_text()) == {}
