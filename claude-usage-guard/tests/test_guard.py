"""Behavioral tests for claude-usage-guard.

Each test runs the real entrypoints as subprocesses (the way Claude Code
invokes them), pointed at a temp guard dir via CLAUDE_USAGE_GUARD_DIR,
and asserts on observable outputs: stdout JSON, exit codes, files.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent.parent
GATE = HERE / "gate.py"
STATUSLINE = HERE / "statusline.py"
INSTALL = HERE / "install.py"
WATCHER = HERE / "resume_watcher.py"

FAKE_CLAUDE_SRC = """#!/usr/bin/env python3
import sys, os, json, pathlib
log = pathlib.Path(__file__).parent / "claude_calls.jsonl"
with open(log, "a") as f:
    f.write(json.dumps({"argv": sys.argv[1:], "cwd": os.getcwd()}) + "\\n")
"""


def make_fake_claude(tmp_path: Path, src: str = FAKE_CLAUDE_SRC) -> tuple[Path, Path]:
    """Create an executable fake `claude` that records its invocations."""
    bin_path = tmp_path / "fake_claude"
    bin_path.write_text(src)
    bin_path.chmod(0o755)
    return bin_path, tmp_path / "claude_calls.jsonl"


def read_calls(log_path: Path) -> list[dict]:
    if not log_path.exists():
        return []
    return [json.loads(l) for l in log_path.read_text().splitlines()]


def run(script: Path, stdin: str, guard_dir: Path, *args: str):
    # cswap state is read from <guard dir>/cswap in tests (absent unless a test
    # writes fixtures there) — never from the owner's real ~/.claude-swap-backup.
    env = dict(os.environ, CLAUDE_USAGE_GUARD_DIR=str(guard_dir),
               CLAUDE_USAGE_GUARD_CSWAP_DIR=str(guard_dir / "cswap"))
    return subprocess.run(
        [sys.executable, str(script), *args],
        input=stdin,
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
    )


def write_state(guard_dir: Path, windows: dict, captured_at: float | None = None):
    guard_dir.mkdir(parents=True, exist_ok=True)
    (guard_dir / "state.json").write_text(
        json.dumps(
            {"captured_at": captured_at or time.time(), "windows": windows}
        )
    )


def gate_decision(proc: subprocess.CompletedProcess) -> str | None:
    """None = allow (no output); otherwise the deny reason."""
    assert proc.returncode == 0, proc.stderr
    out = proc.stdout.strip()
    if not out:
        return None
    payload = json.loads(out)
    hso = payload["hookSpecificOutput"]
    assert hso["hookEventName"] == "PreToolUse"
    assert hso["permissionDecision"] == "deny"
    return hso["permissionDecisionReason"]


PRETOOLUSE_STDIN = json.dumps({"tool_name": "Bash", "tool_input": {"command": "ls"}})


class TestGate:
    def test_allows_under_threshold(self, tmp_path):
        write_state(tmp_path, {"five_hour": {"used_percentage": 50.0}})
        assert gate_decision(run(GATE, PRETOOLUSE_STDIN, tmp_path)) is None

    def test_denies_at_threshold_with_reset_info(self, tmp_path):
        resets = time.time() + 1800
        write_state(
            tmp_path,
            {"five_hour": {"used_percentage": 93.2, "resets_at": resets}},
        )
        reason = gate_decision(run(GATE, PRETOOLUSE_STDIN, tmp_path))
        assert reason is not None
        assert "five_hour" in reason
        assert "93.2%" in reason
        assert "resets at" in reason

    def test_any_window_over_pauses(self, tmp_path):
        write_state(
            tmp_path,
            {
                "five_hour": {"used_percentage": 10.0},
                "seven_day": {"used_percentage": 97.0, "resets_at": time.time() + 86400},
            },
        )
        reason = gate_decision(run(GATE, PRETOOLUSE_STDIN, tmp_path))
        assert reason is not None
        assert "seven_day" in reason

    def test_allows_after_reset_time_passed(self, tmp_path):
        write_state(
            tmp_path,
            {"five_hour": {"used_percentage": 99.0, "resets_at": time.time() - 60}},
        )
        assert gate_decision(run(GATE, PRETOOLUSE_STDIN, tmp_path)) is None

    def test_stale_state_ignored(self, tmp_path):
        write_state(
            tmp_path,
            {"five_hour": {"used_percentage": 99.0}},
            captured_at=time.time() - 25 * 3600,
        )
        assert gate_decision(run(GATE, PRETOOLUSE_STDIN, tmp_path)) is None

    def test_missing_state_fails_open_by_default(self, tmp_path):
        assert gate_decision(run(GATE, PRETOOLUSE_STDIN, tmp_path)) is None

    def test_missing_state_fail_closed(self, tmp_path):
        tmp_path.mkdir(parents=True, exist_ok=True)
        (tmp_path / "config.json").write_text(json.dumps({"fail_mode": "closed"}))
        reason = gate_decision(run(GATE, PRETOOLUSE_STDIN, tmp_path))
        assert reason is not None
        assert "no usage data" in reason

    def test_pause_file_forces_pause(self, tmp_path):
        write_state(tmp_path, {"five_hour": {"used_percentage": 1.0}})
        (tmp_path / "pause").touch()
        reason = gate_decision(run(GATE, PRETOOLUSE_STDIN, tmp_path))
        assert reason is not None
        assert "manually paused" in reason

    def test_off_file_disables_guard(self, tmp_path):
        write_state(
            tmp_path,
            {"five_hour": {"used_percentage": 99.0, "resets_at": time.time() + 3600}},
        )
        (tmp_path / "off").touch()
        assert gate_decision(run(GATE, PRETOOLUSE_STDIN, tmp_path)) is None

    def test_allow_tools_bypass_while_paused(self, tmp_path):
        write_state(
            tmp_path,
            {"five_hour": {"used_percentage": 99.0, "resets_at": time.time() + 3600}},
        )
        (tmp_path / "config.json").write_text(
            json.dumps({"allow_tools": ["ScheduleWakeup"]})
        )
        stdin = json.dumps({"tool_name": "ScheduleWakeup", "tool_input": {}})
        assert gate_decision(run(GATE, stdin, tmp_path)) is None
        # other tools still paused
        assert gate_decision(run(GATE, PRETOOLUSE_STDIN, tmp_path)) is not None

    def test_schedulewakeup_allowed_by_default_while_paused(self, tmp_path):
        write_state(
            tmp_path,
            {"five_hour": {"used_percentage": 99.0, "resets_at": time.time() + 3600}},
        )
        stdin = json.dumps({"tool_name": "ScheduleWakeup", "tool_input": {"delaySeconds": 600}})
        assert gate_decision(run(GATE, stdin, tmp_path)) is None
        assert gate_decision(run(GATE, PRETOOLUSE_STDIN, tmp_path)) is not None

    # --- the alarm sleeper (user-authorised 2026-09-21) ---------------------
    # In the VS Code extension neither ScheduleWakeup nor session cron jobs
    # fire; the one thing that provably re-invokes the session is a
    # background Bash command ending. So a paused session may run exactly one
    # shape of command — a marked python sleep of at most 5 h — to wake
    # itself after the reset. Nothing else unlocks.
    ALARM = '# usage-guard-alarm\npython3 -c "import time; time.sleep(590); print(\'alarm\')"'

    def _paused_state(self, tmp_path):
        write_state(tmp_path, {"five_hour": {"used_percentage": 99.0, "resets_at": time.time() + 3600}})

    def test_alarm_sleeper_allowed_while_paused(self, tmp_path):
        self._paused_state(tmp_path)
        stdin = json.dumps({"tool_name": "Bash", "tool_input": {"command": self.ALARM}})
        assert gate_decision(run(GATE, stdin, tmp_path)) is None
        # a background command is not killed by the Bash timeout (measured: a
        # 15-minute sleep completed), so one alarm may sleep through a whole
        # pause — up to five hours, the length of the session window.
        for n in (600, 3600, 18000):
            bare = json.dumps({"tool_name": "Bash", "tool_input": {"command": '# usage-guard-alarm\npython3 -c "import time; time.sleep(%d)"' % n}})
            assert gate_decision(run(GATE, bare, tmp_path)) is None, n

    def test_alarm_marker_does_not_unlock_other_commands(self, tmp_path):
        self._paused_state(tmp_path)
        for cmd in ('# usage-guard-alarm\nrm -rf /tmp/x',
                    '# usage-guard-alarm\npython3 -c "import time; time.sleep(590); import os; os.system(\'ls\')"',
                    'python3 -c "import time; time.sleep(590)"',
                    '# usage-guard-alarm\npython3 -c "import time; time.sleep(590)"; ls',
                    '# usage-guard-alarm\npython3 -c "import time; time.sleep(18001)"',
                    '# usage-guard-alarm\npython3 -c "import time; time.sleep(99999)"'):
            stdin = json.dumps({"tool_name": "Bash", "tool_input": {"command": cmd}})
            assert gate_decision(run(GATE, stdin, tmp_path)) is not None, cmd

    def test_alarm_allow_false_denies_the_sleeper(self, tmp_path):
        self._paused_state(tmp_path)
        (tmp_path / "config.json").write_text(json.dumps({"alarm_allow": False}))
        stdin = json.dumps({"tool_name": "Bash", "tool_input": {"command": self.ALARM}})
        assert gate_decision(run(GATE, stdin, tmp_path)) is not None

    def test_alarm_marks_the_session_self_scheduled(self, tmp_path):
        self._paused_state(tmp_path)
        (tmp_path / "paused_sessions.json").write_text(json.dumps({"sess-alarm": {
            "cwd": str(tmp_path), "permission_mode": "auto", "denied_at": time.time() - 60,
            "first_denied_at": time.time() - 60, "resets_at": time.time() + 3600}}))
        stdin = json.dumps({"tool_name": "Bash", "tool_input": {"command": self.ALARM}, "session_id": "sess-alarm",
                            "cwd": str(tmp_path), "transcript_path": str(tmp_path / "sess-alarm.jsonl")})
        assert gate_decision(run(GATE, stdin, tmp_path)) is None
        reg = json.loads((tmp_path / "paused_sessions.json").read_text())
        assert reg["sess-alarm"]["self_scheduled"] is True
        assert reg["sess-alarm"]["self_scheduled_tool"] == "Bash-alarm"

    def test_custom_threshold(self, tmp_path):
        write_state(tmp_path, {"five_hour": {"used_percentage": 85.0}})
        (tmp_path / "config.json").write_text(json.dumps({"threshold": 0.80}))
        assert gate_decision(run(GATE, PRETOOLUSE_STDIN, tmp_path)) is not None

    def test_garbage_stdin_still_allows(self, tmp_path):
        proc = run(GATE, "not json", tmp_path)
        assert proc.returncode == 0
        assert proc.stdout.strip() == ""


class TestAutoResume:
    def test_watcher_resumes_after_reset_passed(self, tmp_path):
        """Recorded session whose reset time already passed -> immediate resume."""
        bin_path, calls_log = make_fake_claude(tmp_path)
        work_dir = tmp_path / "work"
        work_dir.mkdir()
        guard = tmp_path / "guard"
        guard.mkdir()
        (guard / "config.json").write_text(
            json.dumps(
                {
                    "claude_bin": str(bin_path),
                    "resume_delay_seconds": 0,
                    "watcher_poll_seconds": 1,
                    "resume_prompt": "RESUME-NOW",
                }
            )
        )
        (guard / "paused_sessions.json").write_text(
            json.dumps(
                {
                    "sess-123": {
                        "cwd": str(work_dir),
                        "permission_mode": "bypassPermissions",
                        "denied_at": time.time() - 300,
                        "resets_at": time.time() - 60,
                    }
                }
            )
        )
        proc = run(WATCHER, "", guard, "--foreground")
        assert proc.returncode == 0, proc.stderr
        deadline = time.time() + 10
        while not read_calls(calls_log) and time.time() < deadline:
            time.sleep(0.2)
        calls = read_calls(calls_log)
        assert len(calls) == 1
        argv = calls[0]["argv"]
        assert argv[:2] == ["--resume", "sess-123"]
        assert "-p" in argv and "RESUME-NOW" in argv
        assert argv[argv.index("--permission-mode") + 1] == "bypassPermissions"
        assert calls[0]["cwd"] == str(work_dir)
        assert json.loads((guard / "paused_sessions.json").read_text()) == {}
        assert not (guard / "watcher.pid").exists()

    def test_watcher_does_not_resume_on_manual_pause(self, tmp_path):
        bin_path, calls_log = make_fake_claude(tmp_path)
        guard = tmp_path / "guard"
        guard.mkdir()
        (guard / "config.json").write_text(json.dumps({"claude_bin": str(bin_path)}))
        (guard / "paused_sessions.json").write_text(
            json.dumps({"s1": {"cwd": str(tmp_path), "resets_at": time.time() - 5}})
        )
        (guard / "pause").touch()
        proc = run(WATCHER, "", guard, "--foreground")
        assert proc.returncode == 0
        assert read_calls(calls_log) == []
        assert "s1" in json.loads((guard / "paused_sessions.json").read_text())

    def test_gate_deny_without_session_id_records_nothing(self, tmp_path):
        write_state(
            tmp_path,
            {"five_hour": {"used_percentage": 95.0, "resets_at": time.time() + 3600}},
        )
        assert gate_decision(run(GATE, PRETOOLUSE_STDIN, tmp_path)) is not None
        assert not (tmp_path / "paused_sessions.json").exists()

    def test_gate_autoresume_disabled_uses_wait_message(self, tmp_path):
        write_state(
            tmp_path,
            {"five_hour": {"used_percentage": 95.0, "resets_at": time.time() + 3600}},
        )
        (tmp_path / "config.json").write_text(json.dumps({"auto_resume": False}))
        stdin = json.dumps(
            {"tool_name": "Bash", "session_id": "sess-x", "cwd": str(tmp_path)}
        )
        reason = gate_decision(run(GATE, stdin, tmp_path))
        assert "guard lifts automatically" in reason
        assert not (tmp_path / "paused_sessions.json").exists()

    def test_end_to_end_gate_spawns_watcher_which_resumes(self, tmp_path):
        """Full cycle: deny -> registry -> detached watcher -> resume call."""
        bin_path, calls_log = make_fake_claude(tmp_path)
        guard = tmp_path / "guard"
        guard.mkdir()
        (guard / "config.json").write_text(
            json.dumps(
                {
                    "claude_bin": str(bin_path),
                    "resume_delay_seconds": 0,
                    "watcher_poll_seconds": 1,
                }
            )
        )
        write_state(
            guard,
            {"five_hour": {"used_percentage": 95.0, "resets_at": time.time() + 2}},
        )
        stdin = json.dumps(
            {
                "tool_name": "Bash",
                "session_id": "sess-e2e",
                "cwd": str(tmp_path),
                "permission_mode": "acceptEdits",
            }
        )
        reason = gate_decision(run(GATE, stdin, guard))
        assert reason is not None
        assert "auto-resume watcher is running" in reason
        recorded = json.loads((guard / "paused_sessions.json").read_text())
        assert "sess-e2e" in recorded
        deadline = time.time() + 20
        while not read_calls(calls_log) and time.time() < deadline:
            time.sleep(0.3)
        calls = read_calls(calls_log)
        assert len(calls) == 1, (guard / "watcher.log").read_text() if (guard / "watcher.log").exists() else "no watcher.log"
        assert calls[0]["argv"][:2] == ["--resume", "sess-e2e"]
        assert json.loads((guard / "paused_sessions.json").read_text()) == {}


PROBE = HERE / "usage_probe.py"

FAKE_CLAUDE_STREAM_SRC = """#!/usr/bin/env python3
import sys, os, json, pathlib
log = pathlib.Path(__file__).parent / "claude_calls.jsonl"
with open(log, "a") as f:
    f.write(json.dumps({"argv": sys.argv[1:], "cwd": os.getcwd()}) + "\\n")
print('{"type":"system","subtype":"init"}')
print('{"type":"rate_limit_event","rate_limit_info":{"status":"allowed","resetsAt":9999999999,"rateLimitType":"five_hour","overageStatus":"rejected","isUsingOverage":false,"unifiedWindows":{"five_hour":{"utilization":0.42,"resetsAt":9999999999},"seven_day":{"utilization":0.65,"resetsAt":9999999999}}}}')
print('{"type":"result","subtype":"success"}')
"""

# Older CLI builds: one window per event, fields flat on rate_limit_info.
FAKE_CLAUDE_LEGACY_STREAM_SRC = """#!/usr/bin/env python3
import sys, os, json, pathlib
log = pathlib.Path(__file__).parent / "claude_calls.jsonl"
with open(log, "a") as f:
    f.write(json.dumps({"argv": sys.argv[1:], "cwd": os.getcwd()}) + "\\n")
print('{"type":"system","subtype":"init"}')
print('{"type":"rate_limit_event","rate_limit_info":{"status":"allowed","rateLimitType":"five_hour","utilization":0.42,"resetsAt":9999999999}}')
print('{"type":"rate_limit_event","rate_limit_info":{"status":"allowed_warning","rateLimitType":"seven_day","utilization":0.65,"resetsAt":9999999999}}')
print('{"type":"result","subtype":"success"}')
"""


class TestUsageProbe:
    def _configure(self, guard: Path, bin_path: Path):
        guard.mkdir(parents=True, exist_ok=True)
        (guard / "config.json").write_text(json.dumps({"claude_bin": str(bin_path)}))

    def test_probe_writes_state_from_stream_events(self, tmp_path):
        bin_path, calls_log = make_fake_claude(tmp_path, FAKE_CLAUDE_STREAM_SRC)
        guard = tmp_path / "guard"
        self._configure(guard, bin_path)
        proc = run(PROBE, "", guard)
        assert proc.returncode == 0, proc.stderr
        assert "five_hour: 42.0%" in proc.stdout
        state = json.loads((guard / "state.json").read_text())
        assert state["source"] == "probe"
        assert state["windows"]["five_hour"]["used_percentage"] == 42.0
        assert state["windows"]["seven_day"]["used_percentage"] == 65.0
        assert state["windows"]["seven_day"]["resets_at"] == 9999999999
        argv = read_calls(calls_log)[0]["argv"]
        assert "-p" in argv and "--output-format" in argv

    def test_probe_merges_with_existing_windows(self, tmp_path):
        bin_path, _ = make_fake_claude(tmp_path, FAKE_CLAUDE_STREAM_SRC)
        guard = tmp_path / "guard"
        self._configure(guard, bin_path)
        write_state(guard, {"seven_day_opus": {"used_percentage": 12.0}})
        assert run(PROBE, "", guard).returncode == 0
        windows = json.loads((guard / "state.json").read_text())["windows"]
        assert windows["seven_day_opus"]["used_percentage"] == 12.0
        assert windows["five_hour"]["used_percentage"] == 42.0

    def test_probe_reads_legacy_flat_events(self, tmp_path):
        bin_path, _ = make_fake_claude(tmp_path, FAKE_CLAUDE_LEGACY_STREAM_SRC)
        guard = tmp_path / "guard"
        self._configure(guard, bin_path)
        proc = run(PROBE, "", guard)
        assert proc.returncode == 0, proc.stderr
        windows = json.loads((guard / "state.json").read_text())["windows"]
        assert windows["five_hour"]["used_percentage"] == 42.0
        assert windows["seven_day"]["used_percentage"] == 65.0
        assert windows["seven_day"]["resets_at"] == 9999999999

    def test_probe_failure_leaves_state_untouched(self, tmp_path):
        bin_path, _ = make_fake_claude(tmp_path)  # emits no stream events
        guard = tmp_path / "guard"
        self._configure(guard, bin_path)
        write_state(guard, {"five_hour": {"used_percentage": 33.0}})
        before = (guard / "state.json").read_text()
        proc = run(PROBE, "", guard)
        assert proc.returncode == 1
        assert "no rate_limit_event" in proc.stderr
        assert (guard / "state.json").read_text() == before


STATUSLINE_PAYLOAD = {
    "session_id": "s1",
    "model": {"display_name": "Fable 5"},
    "context_window": {"used": 50_000, "total": 200_000},
    "rate_limits": {
        "five_hour": {"used_percentage": 43.2, "resets_at": time.time() + 3600},
        "seven_day": {"used_percentage": 62.8, "resets_at": time.time() + 86400},
    },
}


class TestStatusline:
    def test_writes_state_and_prints_summary(self, tmp_path):
        proc = run(STATUSLINE, json.dumps(STATUSLINE_PAYLOAD), tmp_path)
        assert proc.returncode == 0, proc.stderr
        line = proc.stdout.strip()
        assert "5h 43%" in line
        assert "7d 63%" in line
        assert "Fable 5" in line
        assert "ctx 25%" in line
        state = json.loads((tmp_path / "state.json").read_text())
        assert state["windows"]["five_hour"]["used_percentage"] == 43.2
        assert state["session_id"] == "s1"

    def test_no_rate_limits_does_not_clobber_state(self, tmp_path):
        write_state(tmp_path, {"five_hour": {"used_percentage": 91.0}})
        before = (tmp_path / "state.json").read_text()
        proc = run(STATUSLINE, json.dumps({"model": {"display_name": "X"}}), tmp_path)
        assert proc.returncode == 0
        assert "usage n/a" in proc.stdout
        assert (tmp_path / "state.json").read_text() == before

    def test_paused_marker_when_over(self, tmp_path):
        payload = dict(STATUSLINE_PAYLOAD)
        payload["rate_limits"] = {
            "five_hour": {"used_percentage": 95.0, "resets_at": time.time() + 600}
        }
        proc = run(STATUSLINE, json.dumps(payload), tmp_path)
        assert "PAUSED" in proc.stdout

    def test_chained_statusline_output_prepended(self, tmp_path):
        tmp_path.mkdir(parents=True, exist_ok=True)
        (tmp_path / "config.json").write_text(
            json.dumps({"chain_statusline": "echo BASELINE"})
        )
        proc = run(STATUSLINE, json.dumps(STATUSLINE_PAYLOAD), tmp_path)
        line = proc.stdout.strip()
        assert line.startswith("BASELINE | ")
        assert "5h 43%" in line

    def test_garbage_stdin_still_prints_a_line(self, tmp_path):
        proc = run(STATUSLINE, "not json", tmp_path)
        assert proc.returncode == 0
        assert proc.stdout.strip() != ""


class TestInstall:
    def _settings(self, tmp_path) -> Path:
        return tmp_path / "settings" / "settings.json"

    def run_install(self, tmp_path, *args):
        return run(
            INSTALL,
            "",
            tmp_path / "guard",
            "--settings",
            str(self._settings(tmp_path)),
            *args,
        )

    def test_fresh_install(self, tmp_path):
        proc = self.run_install(tmp_path)
        assert proc.returncode == 0, proc.stderr
        settings = json.loads(self._settings(tmp_path).read_text())
        assert "statusline.py" in settings["statusLine"]["command"]
        gate_hooks = settings["hooks"]["PreToolUse"]
        assert len(gate_hooks) == 1
        assert "gate.py" in gate_hooks[0]["hooks"][0]["command"]
        cfg = json.loads((tmp_path / "guard" / "config.json").read_text())
        assert cfg["threshold"] == 0.90

    def test_idempotent(self, tmp_path):
        self.run_install(tmp_path)
        self.run_install(tmp_path)
        settings = json.loads(self._settings(tmp_path).read_text())
        assert len(settings["hooks"]["PreToolUse"]) == 1

    def test_preserves_existing_hooks_and_statusline(self, tmp_path):
        p = self._settings(tmp_path)
        p.parent.mkdir(parents=True)
        p.write_text(
            json.dumps(
                {
                    "statusLine": {"type": "command", "command": "echo old"},
                    "hooks": {
                        "PreToolUse": [
                            {
                                "matcher": "",
                                "hooks": [{"type": "command", "command": "other.js"}],
                            }
                        ]
                    },
                }
            )
        )
        self.run_install(tmp_path)
        settings = json.loads(p.read_text())
        cmds = [
            h["command"]
            for e in settings["hooks"]["PreToolUse"]
            for h in e["hooks"]
        ]
        assert any("other.js" in c for c in cmds)
        assert any("gate.py" in c for c in cmds)
        cfg = json.loads((tmp_path / "guard" / "config.json").read_text())
        assert cfg["chain_statusline"] == "echo old"

    def test_threshold_flag(self, tmp_path):
        self.run_install(tmp_path, "--threshold", "0.85")
        cfg = json.loads((tmp_path / "guard" / "config.json").read_text())
        assert cfg["threshold"] == 0.85

    def test_uninstall_restores_chain(self, tmp_path):
        p = self._settings(tmp_path)
        p.parent.mkdir(parents=True)
        p.write_text(
            json.dumps({"statusLine": {"type": "command", "command": "echo old"}})
        )
        self.run_install(tmp_path)
        self.run_install(tmp_path, "--uninstall")
        settings = json.loads(p.read_text())
        assert settings["statusLine"]["command"] == "echo old"
        assert settings["hooks"]["PreToolUse"] == []


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v"]))


# ---------------------------------------------------------------------------
# Workflow awareness: subagents, in-flight runs, launch headroom, resume.
# ---------------------------------------------------------------------------

def make_session(tmp_path: Path, session_id: str = "sess-1", run_id: str = "wf_abc123",
                 agents_started: int = 3, agents_done: int = 1, live: bool = True,
                 with_script: bool = True, agents_failed: int = 0) -> dict:
    """Lay out a Claude Code session directory with one workflow run:
    transcripts dir / <session>.jsonl, <session>/subagents/workflows/<run>/,
    and the saved script under <session>/workflows/scripts/."""
    proj = tmp_path / "projects" / "-some-project"
    session_dir = proj / session_id
    run_dir = session_dir / "subagents" / "workflows" / run_id
    run_dir.mkdir(parents=True)
    (proj / f"{session_id}.jsonl").write_text('{"type":"user"}\n')
    lines = ['{"type":"launched"}']
    for i in range(agents_started):
        lines.append(json.dumps({"type": "started", "agentId": f"a{i}", "label": f"agent {i}", "phase": "P"}))
        (run_dir / f"agent-a{i}.meta.json").write_text("{}")
        (run_dir / f"agent-a{i}.jsonl").write_text('{"type":"assistant"}\n')
    for i in range(agents_done):
        lines.append(json.dumps({"type": "result", "agentId": f"a{i}", "value": {"ok": True}}))
    for i in range(agents_done, agents_done + agents_failed):
        lines.append(json.dumps({"type": "failed", "key": "v2:x", "agentId": f"a{i}"}))
    (run_dir / "journal.jsonl").write_text("\n".join(lines) + "\n")
    script = None
    if with_script:
        sdir = session_dir / "workflows" / "scripts"
        sdir.mkdir(parents=True)
        script = sdir / f"my-flow-{run_id}.js"
        script.write_text("export const meta = {name:'my-flow'}\n")
    if not live:
        old = time.time() - 4 * 3600
        for p in [run_dir, *run_dir.iterdir()]:
            os.utime(p, (old, old))
    return {
        "session_id": session_id,
        "run_id": run_id,
        "main_transcript": str(proj / f"{session_id}.jsonl"),
        "subagent_transcript": str(run_dir / "agent-a2.jsonl"),
        "plain_subagent_transcript": str(session_dir / "subagents" / "agent-zz.jsonl"),
        "run_dir": run_dir,
        "script": str(script) if script else None,
    }


def over_state(guard: Path):
    write_state(guard, {"five_hour": {"used_percentage": 96.0, "resets_at": time.time() + 3600}})


class TestWorkflowLaunchHeadroom:
    def _launch(self, guard: Path, pct: float, tool_input: dict, cfg: dict | None = None):
        write_state(guard, {"five_hour": {"used_percentage": pct, "resets_at": time.time() + 3600}})
        if cfg is not None:
            (guard / "config.json").write_text(json.dumps(cfg))
        stdin = json.dumps({"tool_name": "Workflow", "tool_input": tool_input, "session_id": "s"})
        return gate_decision(run(GATE, stdin, guard))

    def test_launch_refused_without_headroom_but_other_tools_work(self, tmp_path):
        # threshold 0.90 default, headroom 0.10 (room for one phase, since a
        # paused fan-out now finishes its in-flight agents) -> refused at >= 80%
        reason = self._launch(tmp_path, 85.0, {"script": "export const meta = {}"})
        assert reason is not None
        assert "headroom" in reason
        assert "85.0%" in reason
        assert "80%" in reason
        assert gate_decision(run(GATE, PRETOOLUSE_STDIN, tmp_path)) is None
        assert not (tmp_path / "paused_sessions.json").exists()
        assert not (tmp_path / "watcher.pid").exists()

    def test_launch_allowed_with_headroom(self, tmp_path):
        assert self._launch(tmp_path, 60.0, {"script": "x"}) is None
        assert self._launch(tmp_path, 72.0, {"script": "x"}) is None

    def test_resume_allowed_without_headroom(self, tmp_path):
        assert self._launch(tmp_path, 80.0, {"scriptPath": "/x.js", "resumeFromRunId": "wf_1"}) is None

    def test_headroom_disabled(self, tmp_path):
        assert self._launch(tmp_path, 85.0, {"script": "x"}, {"workflow_min_headroom": 0}) is None

    def test_headroom_follows_custom_threshold(self, tmp_path):
        # threshold 0.95, headroom 0.10 -> refused at >= 85%
        cfg = {"threshold": 0.95, "workflow_min_headroom": 0.10}
        assert self._launch(tmp_path, 84.0, {"script": "x"}, cfg) is None
        assert self._launch(tmp_path, 86.0, {"script": "x"}, cfg) is not None

    def test_over_threshold_still_pauses_not_headroom_message(self, tmp_path):
        reason = self._launch(tmp_path, 96.0, {"script": "x"})
        assert "PAUSED" in reason
        assert "headroom" not in reason


class TestWorkflowSubagentPause:
    def test_subagent_gets_placeholder_protocol_and_run_is_recorded(self, tmp_path):
        guard = tmp_path / "guard"
        guard.mkdir()
        over_state(guard)
        (guard / "config.json").write_text(json.dumps({"claude_bin": "/bin/false", "auto_resume": True}))
        s = make_session(tmp_path)
        stdin = json.dumps({
            "tool_name": "Bash", "tool_input": {"command": "ls"},
            "session_id": s["session_id"], "cwd": str(tmp_path),
            "transcript_path": s["subagent_transcript"], "permission_mode": "acceptEdits",
        })
        reason = gate_decision(run(GATE, stdin, guard))
        assert reason is not None
        assert "PAUSED" in reason
        assert f"workflow subagent (run {s['run_id']})" in reason
        assert "PAUSED_BY_USAGE_GUARD" in reason
        assert "do not fabricate" in reason
        recorded = json.loads((guard / "paused_sessions.json").read_text())
        entry = recorded[s["session_id"]]
        assert entry["permission_mode"] == "acceptEdits"
        w = entry["workflows"][s["run_id"]]
        assert w["script_path"] == s["script"]
        assert w["transcript_dir"] == str(s["run_dir"])
        assert w["agents_started"] == 3
        assert w["agents_done"] == 1

    def test_subagent_session_id_taken_from_transcript_dir_not_payload(self, tmp_path):
        """A subagent payload might carry its own id; the registry must hold
        the PARENT session id, which is what `claude --resume` needs."""
        guard = tmp_path / "guard"
        guard.mkdir()
        over_state(guard)
        (guard / "config.json").write_text(json.dumps({"claude_bin": "/bin/false"}))
        s = make_session(tmp_path, session_id="parent-9")
        stdin = json.dumps({
            "tool_name": "Bash", "tool_input": {}, "session_id": "child-1",
            "cwd": str(tmp_path), "transcript_path": s["subagent_transcript"],
        })
        assert gate_decision(run(GATE, stdin, guard)) is not None
        recorded = json.loads((guard / "paused_sessions.json").read_text())
        assert "parent-9" in recorded
        assert "child-1" not in recorded

    def test_subagent_structured_output_allowed_while_paused(self, tmp_path):
        guard = tmp_path / "guard"
        guard.mkdir()
        over_state(guard)
        s = make_session(tmp_path)
        stdin = json.dumps({
            "tool_name": "StructuredOutput", "tool_input": {"status": "paused"},
            "session_id": s["session_id"], "transcript_path": s["subagent_transcript"],
        })
        assert gate_decision(run(GATE, stdin, guard)) is None
        # a session with nothing in flight does not get that bypass
        proj = tmp_path / "projects" / "-quiet"
        proj.mkdir(parents=True)
        (proj / "sess-q.jsonl").write_text("{}\n")
        stdin = json.dumps({
            "tool_name": "StructuredOutput", "tool_input": {},
            "session_id": "sess-q", "transcript_path": str(proj / "sess-q.jsonl"),
        })
        assert gate_decision(run(GATE, stdin, guard)) is not None

    def test_plain_agent_subagent_gets_subagent_message(self, tmp_path):
        guard = tmp_path / "guard"
        guard.mkdir()
        over_state(guard)
        (guard / "config.json").write_text(json.dumps({"auto_resume": False}))
        s = make_session(tmp_path)
        stdin = json.dumps({
            "tool_name": "Read", "tool_input": {}, "session_id": s["session_id"],
            "transcript_path": s["plain_subagent_transcript"],
        })
        reason = gate_decision(run(GATE, stdin, guard))
        assert "You are a subagent" in reason
        assert "workflow subagent" not in reason
        assert "PAUSED_BY_USAGE_GUARD" in reason

    def test_manual_pause_uses_subagent_protocol(self, tmp_path):
        guard = tmp_path / "guard"
        guard.mkdir()
        (guard / "pause").touch()
        s = make_session(tmp_path)
        stdin = json.dumps({
            "tool_name": "Bash", "tool_input": {}, "session_id": s["session_id"],
            "transcript_path": s["subagent_transcript"],
        })
        reason = gate_decision(run(GATE, stdin, guard))
        assert "manually paused" in reason
        assert "PAUSED_BY_USAGE_GUARD" in reason

    def test_subagent_not_paused_is_untouched(self, tmp_path):
        guard = tmp_path / "guard"
        guard.mkdir()
        write_state(guard, {"five_hour": {"used_percentage": 20.0}})
        s = make_session(tmp_path)
        stdin = json.dumps({
            "tool_name": "Bash", "tool_input": {}, "session_id": s["session_id"],
            "transcript_path": s["subagent_transcript"],
        })
        assert gate_decision(run(GATE, stdin, guard)) is None


class TestMainSessionWorkflowAddendum:
    def _deny_main(self, tmp_path, s, cfg=None):
        guard = tmp_path / "guard"
        guard.mkdir(exist_ok=True)
        over_state(guard)
        (guard / "config.json").write_text(json.dumps(cfg or {"auto_resume": False}))
        stdin = json.dumps({
            "tool_name": "Bash", "tool_input": {"command": "ls"},
            "session_id": s["session_id"], "cwd": str(tmp_path),
            "transcript_path": s["main_transcript"],
        })
        return guard, gate_decision(run(GATE, stdin, guard))

    def test_live_run_named_with_resume_instruction(self, tmp_path):
        s = make_session(tmp_path)
        guard, reason = self._deny_main(tmp_path, s)
        assert s["run_id"] in reason
        assert "1 of 3 agents completed" in reason
        assert s["script"] in reason
        assert "resumeFromRunId" in reason
        assert "PAUSED_BY_USAGE_GUARD" in reason

    def test_live_run_recorded_for_the_watcher(self, tmp_path):
        s = make_session(tmp_path)
        guard, _ = self._deny_main(tmp_path, s, {"auto_resume": True, "claude_bin": "/bin/false"})
        recorded = json.loads((guard / "paused_sessions.json").read_text())
        assert recorded[s["session_id"]]["workflows"][s["run_id"]]["script_path"] == s["script"]

    def test_finished_or_stale_runs_are_not_mentioned(self, tmp_path):
        s = make_session(tmp_path, live=False)
        _, reason = self._deny_main(tmp_path, s)
        assert "Workflow run" not in reason
        assert s["run_id"] not in reason

    def test_no_workflows_plain_message(self, tmp_path):
        proj = tmp_path / "projects" / "-p"
        proj.mkdir(parents=True)
        (proj / "sess-2.jsonl").write_text("{}\n")
        s = {"session_id": "sess-2", "main_transcript": str(proj / "sess-2.jsonl")}
        _, reason = self._deny_main(tmp_path, s)
        assert "PAUSED" in reason
        assert "Workflow run" not in reason

    def test_repeated_denials_merge_into_one_entry(self, tmp_path):
        s = make_session(tmp_path)
        guard = tmp_path / "guard"
        guard.mkdir()
        over_state(guard)
        (guard / "config.json").write_text(json.dumps({"auto_resume": True, "claude_bin": "/bin/false"}))
        for tp in (s["main_transcript"], s["subagent_transcript"], s["main_transcript"]):
            stdin = json.dumps({"tool_name": "Bash", "tool_input": {}, "session_id": s["session_id"],
                                "cwd": str(tmp_path), "transcript_path": tp})
            assert gate_decision(run(GATE, stdin, guard)) is not None
        recorded = json.loads((guard / "paused_sessions.json").read_text())
        assert list(recorded) == [s["session_id"]]
        entry = recorded[s["session_id"]]
        assert entry["first_denied_at"] <= entry["denied_at"]
        assert list(entry["workflows"]) == [s["run_id"]]

    def test_unreadable_transcript_path_falls_back_to_plain_deny(self, tmp_path):
        guard = tmp_path / "guard"
        guard.mkdir()
        over_state(guard)
        (guard / "config.json").write_text(json.dumps({"auto_resume": False}))
        stdin = json.dumps({"tool_name": "Bash", "tool_input": {}, "session_id": "x",
                            "transcript_path": 12345})
        proc = run(GATE, stdin, guard)
        assert proc.returncode == 0
        assert "PAUSED" in gate_decision(proc)


class TestWorkflowResume:
    def test_resume_prompt_names_interrupted_runs(self, tmp_path):
        bin_path, calls_log = make_fake_claude(tmp_path)
        guard = tmp_path / "guard"
        guard.mkdir()
        (guard / "config.json").write_text(json.dumps({
            "claude_bin": str(bin_path), "resume_delay_seconds": 0,
            "watcher_poll_seconds": 1, "resume_prompt": "BASE-PROMPT",
            "auto_resume_with_workflows": "fork",   # the default skips such sessions
        }))
        (guard / "paused_sessions.json").write_text(json.dumps({
            "sess-w": {
                "cwd": str(tmp_path), "resets_at": time.time() - 60,
                "workflows": {"wf_77": {"script_path": "/s/flow-wf_77.js",
                                        "transcript_dir": "/t/wf_77",
                                        "agents_started": 5, "agents_done": 2}},
            }
        }))
        assert run(WATCHER, "", guard, "--foreground").returncode == 0
        deadline = time.time() + 10
        while not read_calls(calls_log) and time.time() < deadline:
            time.sleep(0.2)
        argv = read_calls(calls_log)[0]["argv"]
        prompt = argv[argv.index("-p") + 1]
        assert prompt.startswith("BASE-PROMPT")
        assert "wf_77" in prompt
        assert "/s/flow-wf_77.js" in prompt
        assert "2 of 5 agents" in prompt
        assert "resumeFromRunId" in prompt
        assert "PAUSED_BY_USAGE_GUARD" in prompt

    def test_resume_prompt_plain_without_workflows(self, tmp_path):
        bin_path, calls_log = make_fake_claude(tmp_path)
        guard = tmp_path / "guard"
        guard.mkdir()
        (guard / "config.json").write_text(json.dumps({
            "claude_bin": str(bin_path), "resume_delay_seconds": 0,
            "watcher_poll_seconds": 1, "resume_prompt": "BASE-PROMPT",
        }))
        (guard / "paused_sessions.json").write_text(json.dumps({
            "sess-p": {"cwd": str(tmp_path), "resets_at": time.time() - 60}
        }))
        assert run(WATCHER, "", guard, "--foreground").returncode == 0
        deadline = time.time() + 10
        while not read_calls(calls_log) and time.time() < deadline:
            time.sleep(0.2)
        argv = read_calls(calls_log)[0]["argv"]
        assert argv[argv.index("-p") + 1] == "BASE-PROMPT"


class TestPayloadDiagnostics:
    def test_debug_payload_logs_metadata_without_tool_input(self, tmp_path):
        guard = tmp_path / "guard"
        guard.mkdir()
        write_state(guard, {"five_hour": {"used_percentage": 10.0}})
        (guard / "config.json").write_text(json.dumps({"debug_payload": True}))
        s = make_session(tmp_path)
        stdin = json.dumps({
            "hook_event_name": "PreToolUse", "tool_name": "Bash",
            "tool_input": {"command": "secret-command"},
            "session_id": s["session_id"], "transcript_path": s["subagent_transcript"],
        })
        assert gate_decision(run(GATE, stdin, guard)) is None
        rec = json.loads((guard / "hook_payloads.jsonl").read_text().splitlines()[-1])
        assert rec["tool_name"] == "Bash"
        assert rec["is_workflow_subagent"] is True
        assert rec["run_id"] == s["run_id"]
        assert "secret-command" not in json.dumps(rec)

    def test_debug_off_writes_nothing(self, tmp_path):
        write_state(tmp_path, {"five_hour": {"used_percentage": 10.0}})
        assert gate_decision(run(GATE, PRETOOLUSE_STDIN, tmp_path)) is None
        assert not (tmp_path / "hook_payloads.jsonl").exists()


class TestSubagentCallsCarryParentTranscript:
    """Observed on Claude Code 2.1.278: a workflow subagent's PreToolUse
    payload has the PARENT's transcript_path, so the gate only knows that
    the session has subagents in flight. The pause protocol must work from
    that alone."""

    def _paused_main_call(self, tmp_path, s, tool_name="Bash"):
        guard = tmp_path / "guard"
        guard.mkdir(exist_ok=True)
        over_state(guard)
        (guard / "config.json").write_text(json.dumps({"auto_resume": False}))
        stdin = json.dumps({
            "tool_name": tool_name, "tool_input": {"command": "ls"},
            "session_id": s["session_id"], "cwd": str(tmp_path),
            "transcript_path": s["main_transcript"],
        })
        return gate_decision(run(GATE, stdin, guard))

    def test_workflow_in_flight_message_addresses_both_roles(self, tmp_path):
        s = make_session(tmp_path)
        reason = self._paused_main_call(tmp_path, s)
        assert "IF YOU ARE A SUBAGENT" in reason
        assert "IF YOU ARE THE PARENT SESSION" in reason
        assert "PAUSED_BY_USAGE_GUARD" in reason
        assert s["run_id"] in reason
        assert "resumeFromRunId" in reason

    def test_workflow_in_flight_allows_structured_output_on_parent_path(self, tmp_path):
        s = make_session(tmp_path)
        assert self._paused_main_call(tmp_path, s, "StructuredOutput") is None
        assert self._paused_main_call(tmp_path, s, "Bash") is not None

    def test_plain_agent_subagent_activity_detected_from_transcripts(self, tmp_path):
        proj = tmp_path / "projects" / "-p"
        sdir = proj / "sess-a" / "subagents"
        sdir.mkdir(parents=True)
        (proj / "sess-a.jsonl").write_text("{}\n")
        (sdir / "agent-q1.jsonl").write_text('{"type":"assistant"}\n')  # fresh mtime
        s = {"session_id": "sess-a", "main_transcript": str(proj / "sess-a.jsonl")}
        reason = self._paused_main_call(tmp_path, s)
        assert "IF YOU ARE A SUBAGENT" in reason
        assert "Workflow run" not in reason
        assert self._paused_main_call(tmp_path, s, "StructuredOutput") is None

    def test_stale_subagent_transcripts_do_not_count(self, tmp_path):
        proj = tmp_path / "projects" / "-p"
        sdir = proj / "sess-b" / "subagents"
        sdir.mkdir(parents=True)
        (proj / "sess-b.jsonl").write_text("{}\n")
        old_t = sdir / "agent-old.jsonl"
        old_t.write_text("{}\n")
        past = time.time() - 4 * 3600
        os.utime(old_t, (past, past))
        s = {"session_id": "sess-b", "main_transcript": str(proj / "sess-b.jsonl")}
        reason = self._paused_main_call(tmp_path, s)
        assert "IF YOU ARE A SUBAGENT" not in reason
        assert self._paused_main_call(tmp_path, s, "StructuredOutput") is not None


class TestFailedAgentsAreNotDone:
    """A journal line {"type":"failed","agentId":...} (API limit, error) is not a
    completed agent: only "result" lines carry a real value. Seen live: a run
    with 1 result + 10 failed was reported as "2 of 3 agents had completed"."""

    def _pause_main(self, tmp_path, s, cfg):
        guard = tmp_path / "guard"
        guard.mkdir(exist_ok=True)
        over_state(guard)
        (guard / "config.json").write_text(json.dumps(cfg))
        stdin = json.dumps({
            "tool_name": "Bash", "tool_input": {"command": "ls"},
            "session_id": s["session_id"], "cwd": str(tmp_path),
            "transcript_path": s["main_transcript"],
        })
        return guard, gate_decision(run(GATE, stdin, guard))

    def test_pause_message_counts_only_result_lines(self, tmp_path):
        s = make_session(tmp_path, agents_started=3, agents_done=1, agents_failed=2)
        _, reason = self._pause_main(tmp_path, s, {"auto_resume": False})
        assert "1 of 3 agents completed" in reason

    def test_registry_counts_only_result_lines(self, tmp_path):
        s = make_session(tmp_path, agents_started=3, agents_done=1, agents_failed=2)
        guard, _ = self._pause_main(tmp_path, s, {"auto_resume": True, "claude_bin": "/bin/false"})
        w = json.loads((guard / "paused_sessions.json").read_text())[s["session_id"]]["workflows"][s["run_id"]]
        assert w["agents_done"] == 1
        assert w["agents_started"] == 3

    def test_all_failed_run_reports_zero_done(self, tmp_path):
        s = make_session(tmp_path, agents_started=2, agents_done=0, agents_failed=2)
        _, reason = self._pause_main(tmp_path, s, {"auto_resume": False})
        assert "0 of 2 agents completed" in reason


class TestWatcherSkipsSessionsWithWorkflows:
    def _guard(self, tmp_path, extra=None):
        bin_path, calls_log = make_fake_claude(tmp_path)
        guard = tmp_path / "guard"
        guard.mkdir()
        cfg = {"claude_bin": str(bin_path), "resume_delay_seconds": 0, "watcher_poll_seconds": 1}
        cfg.update(extra or {})
        (guard / "config.json").write_text(json.dumps(cfg))
        return guard, calls_log

    def _sessions(self, tmp_path, guard):
        (guard / "paused_sessions.json").write_text(json.dumps({
            "with-wf": {"cwd": str(tmp_path), "resets_at": time.time() - 60,
                        "workflows": {"wf_1": {"script_path": "/s.js", "transcript_dir": "/t"}}},
            "plain": {"cwd": str(tmp_path), "resets_at": time.time() - 60},
        }))

    def test_default_skips_workflow_session_and_resumes_the_plain_one(self, tmp_path):
        guard, calls_log = self._guard(tmp_path)
        self._sessions(tmp_path, guard)
        assert run(WATCHER, "", guard, "--foreground").returncode == 0
        deadline = time.time() + 10
        while not read_calls(calls_log) and time.time() < deadline:
            time.sleep(0.2)
        resumed = [c["argv"][1] for c in read_calls(calls_log)]
        assert resumed == ["plain"]
        assert json.loads((guard / "paused_sessions.json").read_text()) == {}

    def test_skip_reason_is_logged(self, tmp_path):
        guard, calls_log = self._guard(tmp_path)
        self._sessions(tmp_path, guard)
        proc = run(WATCHER, "", guard, "--foreground")
        assert "not forking session with-wf" in proc.stdout
        assert "wf_1" in proc.stdout

    def test_fork_mode_resumes_both(self, tmp_path):
        guard, calls_log = self._guard(tmp_path, {"auto_resume_with_workflows": "fork"})
        self._sessions(tmp_path, guard)
        assert run(WATCHER, "", guard, "--foreground").returncode == 0
        deadline = time.time() + 10
        while len(read_calls(calls_log)) < 2 and time.time() < deadline:
            time.sleep(0.2)
        assert sorted(c["argv"][1] for c in read_calls(calls_log)) == ["plain", "with-wf"]


class TestWorkflowStaleProbe:
    def _setup(self, tmp_path, snapshot_age_s, live_run=True, cfg_extra=None):
        bin_path, calls_log = make_fake_claude(tmp_path, FAKE_CLAUDE_STREAM_SRC)
        guard = tmp_path / "guard"
        guard.mkdir()
        cfg = {"claude_bin": str(bin_path), "auto_resume": False}
        cfg.update(cfg_extra or {})
        (guard / "config.json").write_text(json.dumps(cfg))
        write_state(guard, {"five_hour": {"used_percentage": 30.0}}, captured_at=time.time() - snapshot_age_s)
        s = make_session(tmp_path) if live_run else None
        if s is None:
            proj = tmp_path / "projects" / "-p"
            proj.mkdir(parents=True)
            (proj / "sess-n.jsonl").write_text("{}\n")
            s = {"session_id": "sess-n", "main_transcript": str(proj / "sess-n.jsonl")}
        stdin = json.dumps({"tool_name": "Bash", "tool_input": {}, "session_id": s["session_id"],
                            "cwd": str(tmp_path), "transcript_path": s["main_transcript"]})
        return guard, calls_log, stdin

    def _wait_probe(self, calls_log, expect: bool):
        deadline = time.time() + (8 if expect else 2)
        while not read_calls(calls_log) and time.time() < deadline:
            time.sleep(0.2)
        return read_calls(calls_log)

    def test_stale_snapshot_with_live_run_spawns_one_probe_and_refreshes_state(self, tmp_path):
        guard, calls_log, stdin = self._setup(tmp_path, snapshot_age_s=900)
        assert gate_decision(run(GATE, stdin, guard)) is None      # not paused, call allowed
        calls = self._wait_probe(calls_log, True)
        assert len(calls) == 1
        assert "--output-format" in calls[0]["argv"]
        deadline = time.time() + 8
        while json.loads((guard / "state.json").read_text()).get("source") != "probe" and time.time() < deadline:
            time.sleep(0.2)
        state = json.loads((guard / "state.json").read_text())
        assert state["source"] == "probe"
        assert state["windows"]["five_hour"]["used_percentage"] == 42.0
        # a second call right after does not spawn again (rate-limited by the stamp)
        assert gate_decision(run(GATE, stdin, guard)) is None
        time.sleep(1.0)
        assert len(read_calls(calls_log)) == 1
        spawns = (guard / "probe_spawns.log").read_text().splitlines()
        assert len(spawns) == 1 and "probe spawned" in spawns[0]

    def test_probe_output_lines_are_timestamped(self, tmp_path):
        bin_path, _ = make_fake_claude(tmp_path, FAKE_CLAUDE_STREAM_SRC)
        guard = tmp_path / "guard"
        guard.mkdir()
        (guard / "config.json").write_text(json.dumps({"claude_bin": str(bin_path)}))
        proc = run(PROBE, "", guard)
        assert proc.returncode == 0, proc.stderr
        line = proc.stdout.strip().splitlines()[0]
        assert line.startswith("[20") and "five_hour: 42.0%" in line

    def test_fresh_snapshot_does_not_spawn(self, tmp_path):
        guard, calls_log, stdin = self._setup(tmp_path, snapshot_age_s=60)
        assert gate_decision(run(GATE, stdin, guard)) is None
        assert self._wait_probe(calls_log, False) == []

    def test_no_live_run_does_not_spawn(self, tmp_path):
        guard, calls_log, stdin = self._setup(tmp_path, snapshot_age_s=900, live_run=False)
        assert gate_decision(run(GATE, stdin, guard)) is None
        assert self._wait_probe(calls_log, False) == []

    def test_disabled_by_config(self, tmp_path):
        guard, calls_log, stdin = self._setup(tmp_path, 900, cfg_extra={"workflow_probe_stale_seconds": 0})
        assert gate_decision(run(GATE, stdin, guard)) is None
        assert self._wait_probe(calls_log, False) == []


# ---------------------------------------------------------------------------
# Burst protection: a workflow fan-out can burn the margin between the pause
# threshold and the hard limit faster than any probe cadence (2026-09-20:
# 61% -> 72% -> 102% in 30 min; twelve refuters died at the API limit while
# the gate still judged on a 72% snapshot). While a workflow is in flight the
# gate must (a) pause on the PROJECTED reading at the observed burn rate,
# (b) use a lower threshold, (c) probe faster, and (d) log what the probe saw.
# ---------------------------------------------------------------------------

def write_state_at(guard_dir: Path, pct: float, captured_at: float, resets_at: float | None = None):
    """Write a snapshot through the guard's own writer so history is kept."""
    env = dict(os.environ, CLAUDE_USAGE_GUARD_DIR=str(guard_dir))
    code = (
        "import sys, json; sys.path.insert(0, %r); import guard_common as g; "
        "g.write_state_atomic({'captured_at': %r, 'source': 'test', 'windows': {'five_hour': "
        "{'used_percentage': %r, 'resets_at': %r}}})"
    ) % (str(HERE), captured_at, pct, resets_at if resets_at is not None else time.time() + 7200)
    subprocess.run([sys.executable, "-c", code], check=True, env=env, timeout=30)


class TestBurstProtection:
    def _main_call(self, tmp_path, s, tool_name="Bash"):
        stdin = json.dumps({"tool_name": tool_name, "tool_input": {"command": "ls"},
                            "session_id": s["session_id"], "cwd": str(tmp_path),
                            "transcript_path": s["main_transcript"]})
        return gate_decision(run(GATE, stdin, tmp_path / "guard"))

    def _guard(self, tmp_path, cfg):
        guard = tmp_path / "guard"
        guard.mkdir(exist_ok=True)
        (guard / "config.json").write_text(json.dumps(cfg))
        return guard

    def test_snapshot_history_is_kept_by_the_writer(self, tmp_path):
        guard = self._guard(tmp_path, {})
        now = time.time()
        write_state_at(guard, 40.0, now - 600)
        write_state_at(guard, 52.0, now)
        lines = (guard / "state_history.jsonl").read_text().splitlines()
        assert len(lines) == 2
        assert json.loads(lines[-1])["windows"]["five_hour"]["used_percentage"] == 52.0

    def test_projected_reading_pauses_with_workflow_in_flight(self, tmp_path):
        # 70% now, +12 points over the last 10 min = 1.2 %/min; lead 600 s -> projected 82% >= 80% threshold
        guard = self._guard(tmp_path, {"threshold": 0.90, "workflow_threshold": 0.80,
                                       "workflow_pause_lead_seconds": 600, "auto_resume": False,
                                       "workflow_probe_stale_seconds": 0})
        now = time.time()
        write_state_at(guard, 58.0, now - 600)
        write_state_at(guard, 70.0, now)
        s = make_session(tmp_path)
        reason = self._main_call(tmp_path, s)
        assert reason is not None
        assert "projected" in reason
        assert "70.0%" in reason

    def test_same_numbers_without_workflow_do_not_pause(self, tmp_path):
        guard = self._guard(tmp_path, {"threshold": 0.90, "workflow_threshold": 0.80,
                                       "workflow_pause_lead_seconds": 600, "auto_resume": False})
        now = time.time()
        write_state_at(guard, 58.0, now - 600)
        write_state_at(guard, 70.0, now)
        proj = tmp_path / "projects" / "-p"
        proj.mkdir(parents=True)
        (proj / "sess-q.jsonl").write_text("{}\n")
        s = {"session_id": "sess-q", "main_transcript": str(proj / "sess-q.jsonl")}
        assert self._main_call(tmp_path, s) is None

    def test_flat_usage_with_workflow_uses_lower_threshold_only(self, tmp_path):
        guard = self._guard(tmp_path, {"threshold": 0.90, "workflow_threshold": 0.80,
                                       "workflow_pause_lead_seconds": 600, "auto_resume": False,
                                       "workflow_probe_stale_seconds": 0})
        now = time.time()
        write_state_at(guard, 78.0, now - 600)
        write_state_at(guard, 78.0, now)
        s = make_session(tmp_path)
        assert self._main_call(tmp_path, s) is None          # 78 < 80, no burn
        write_state_at(guard, 81.0, now + 1)
        assert self._main_call(tmp_path, s) is not None      # 81 >= 80 with a workflow in flight

    def test_reset_between_snapshots_does_not_produce_a_negative_or_stale_rate(self, tmp_path):
        guard = self._guard(tmp_path, {"threshold": 0.90, "workflow_threshold": 0.80,
                                       "workflow_pause_lead_seconds": 600, "auto_resume": False,
                                       "workflow_probe_stale_seconds": 0})
        now = time.time()
        write_state_at(guard, 95.0, now - 600, resets_at=now - 300)   # old window, already reset
        write_state_at(guard, 30.0, now, resets_at=now + 7000)        # new window
        s = make_session(tmp_path)
        assert self._main_call(tmp_path, s) is None

    def test_gate_spawned_probe_output_is_logged(self, tmp_path):
        bin_path, calls_log = make_fake_claude(tmp_path, FAKE_CLAUDE_STREAM_SRC)
        guard = self._guard(tmp_path, {"claude_bin": str(bin_path), "auto_resume": False,
                                       "workflow_probe_stale_seconds": 60})
        write_state(guard, {"five_hour": {"used_percentage": 30.0}}, captured_at=time.time() - 900)
        s = make_session(tmp_path)
        assert self._main_call(tmp_path, s) is None
        deadline = time.time() + 8
        while not (guard / "probe.log").exists() and time.time() < deadline:
            time.sleep(0.2)
        deadline = time.time() + 8
        while time.time() < deadline and "five_hour: 42.0%" not in (guard / "probe.log").read_text():
            time.sleep(0.2)
        text = (guard / "probe.log").read_text()
        assert "five_hour: 42.0%" in text
        assert "[gate]" in text

    def test_default_in_flight_probe_interval_is_two_minutes(self, tmp_path):
        env = dict(os.environ, CLAUDE_USAGE_GUARD_DIR=str(tmp_path))
        code = "import sys; sys.path.insert(0, %r); import guard_common as g; print(g.DEFAULT_CONFIG['workflow_probe_stale_seconds'], g.DEFAULT_CONFIG['workflow_threshold'], g.DEFAULT_CONFIG['workflow_pause_lead_seconds'])" % str(HERE)
        out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=env).stdout.split()
        assert out == ["120", "0.85", "480"]


# ---------------------------------------------------------------------------
# Boundary pause: attribute a call to the agent whose transcript holds its
# tool_use_id, let agents that were already running when the pause line was
# reached finish (their results get cached), deny agents started after it
# without a placeholder (so they fail and re-run on resume), and stop
# everything at a hard ceiling.
# ---------------------------------------------------------------------------

TID = "toolu_01AaaaBbbbCcccDdddEeeeFf"


def iso(t: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(t)) + ".%03dZ" % int((t % 1) * 1000)


def write_agent_transcript(path: Path, started_at: float, tool_use_ids=(), pad_bytes: int = 0,
                           first_line: str | None = None) -> None:
    """A transcript in the real shape: first entry is the user prompt with an
    ISO timestamp; tool calls are tool_use blocks inside assistant entries."""
    lines = [first_line if first_line is not None else json.dumps(
        {"type": "user", "timestamp": iso(started_at), "message": {"role": "user", "content": "task"}})]
    if pad_bytes:
        lines.append(json.dumps({"type": "assistant", "timestamp": iso(started_at + 1),
                                 "message": {"role": "assistant", "content": [{"type": "text", "text": "x" * pad_bytes}]}}))
    for i, tid in enumerate(tool_use_ids):
        lines.append(json.dumps({"type": "assistant", "timestamp": iso(started_at + 2 + i),
                                 "message": {"role": "assistant", "content": [
                                     {"type": "tool_use", "id": tid, "name": "Bash", "input": {"command": "ls"}}]}}))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n")


def write_run_record(session_dir: Path, run_id: str, status: str) -> Path:
    """<session dir>/workflows/<run id>.json — the authoritative run status."""
    d = session_dir / "workflows"
    d.mkdir(parents=True, exist_ok=True)
    p = d / f"{run_id}.json"
    p.write_text(json.dumps({"runId": run_id, "status": status, "startTime": time.time() - 600,
                             "script": "export const meta = {}", "agentCount": 3}))
    return p


def session_dir_of(s: dict) -> Path:
    return Path(s["main_transcript"]).with_suffix("")


def guard_common(guard: Path):
    """Import the module in-process, pointed at a temp guard dir."""
    os.environ["CLAUDE_USAGE_GUARD_DIR"] = str(guard)
    os.environ["CLAUDE_USAGE_GUARD_CSWAP_DIR"] = str(guard / "cswap")
    if str(HERE) not in sys.path:
        sys.path.insert(0, str(HERE))
    import guard_common as gc
    return gc


class TestAttribution:
    def _payload(self, s, tool_use_id=TID, tool_name="Bash"):
        return {"tool_name": tool_name, "tool_input": {"command": "ls"}, "session_id": s["session_id"],
                "cwd": "/", "transcript_path": s["main_transcript"], "tool_use_id": tool_use_id}

    def test_call_attributed_to_workflow_agent_transcript(self, tmp_path):
        gc = guard_common(tmp_path / "guard")
        s = make_session(tmp_path)
        t0 = time.time() - 300
        write_agent_transcript(s["run_dir"] / "agent-a1.jsonl", t0, ["toolu_other", TID])
        write_agent_transcript(s["run_dir"] / "agent-a0.jsonl", t0 - 50, ["toolu_x"])
        cfg = dict(gc.DEFAULT_CONFIG)
        ctx = gc.workflow_context(self._payload(s), cfg, time.time())
        res = gc.attribute_call(self._payload(s), ctx, cfg, time.time())
        assert res is not None
        assert res["kind"] == "workflow"
        assert res["run_id"] == s["run_id"]
        assert res["agent_file"] == str(s["run_dir"] / "agent-a1.jsonl")
        assert abs(res["started_at"] - t0) < 0.01

    def test_call_attributed_to_plain_subagent_transcript(self, tmp_path):
        gc = guard_common(tmp_path / "guard")
        s = make_session(tmp_path)
        t0 = time.time() - 120
        plain = Path(s["plain_subagent_transcript"])
        write_agent_transcript(plain, t0, [TID])
        cfg = dict(gc.DEFAULT_CONFIG)
        ctx = gc.workflow_context(self._payload(s), cfg, time.time())
        res = gc.attribute_call(self._payload(s), ctx, cfg, time.time())
        assert res["kind"] == "plain"
        assert res["run_id"] is None
        assert res["agent_file"] == str(plain)
        assert abs(res["started_at"] - t0) < 0.01

    def test_stale_plain_subagent_transcript_is_not_searched(self, tmp_path):
        gc = guard_common(tmp_path / "guard")
        s = make_session(tmp_path)
        plain = Path(s["plain_subagent_transcript"])
        write_agent_transcript(plain, time.time() - 5 * 3600, [TID])
        past = time.time() - 4 * 3600
        os.utime(plain, (past, past))
        cfg = dict(gc.DEFAULT_CONFIG, attribution_retries=0)
        ctx = gc.workflow_context(self._payload(s), cfg, time.time())
        assert gc.attribute_call(self._payload(s), ctx, cfg, time.time()) is None

    def test_id_in_parent_transcript_is_parent(self, tmp_path):
        gc = guard_common(tmp_path / "guard")
        s = make_session(tmp_path)
        write_agent_transcript(Path(s["main_transcript"]), time.time() - 900, ["toolu_a", TID])
        cfg = dict(gc.DEFAULT_CONFIG)
        ctx = gc.workflow_context(self._payload(s), cfg, time.time())
        res = gc.attribute_call(self._payload(s), ctx, cfg, time.time())
        assert res["kind"] == "parent"

    def test_agent_transcripts_win_over_parent(self, tmp_path):
        gc = guard_common(tmp_path / "guard")
        s = make_session(tmp_path)
        write_agent_transcript(Path(s["main_transcript"]), time.time() - 900, [TID])
        write_agent_transcript(s["run_dir"] / "agent-a2.jsonl", time.time() - 100, [TID])
        cfg = dict(gc.DEFAULT_CONFIG)
        ctx = gc.workflow_context(self._payload(s), cfg, time.time())
        assert gc.attribute_call(self._payload(s), ctx, cfg, time.time())["kind"] == "workflow"

    def test_miss_retries_then_returns_none(self, tmp_path):
        gc = guard_common(tmp_path / "guard")
        s = make_session(tmp_path)
        cfg = dict(gc.DEFAULT_CONFIG, attribution_retries=2, attribution_retry_sleep=0.1)
        ctx = gc.workflow_context(self._payload(s), cfg, time.time())
        t = time.time()
        assert gc.attribute_call(self._payload(s), ctx, cfg, time.time()) is None
        assert time.time() - t >= 0.2   # two retries x 0.1 s

    def test_block_written_during_retry_window_is_found(self, tmp_path):
        import threading
        gc = guard_common(tmp_path / "guard")
        s = make_session(tmp_path)
        cfg = dict(gc.DEFAULT_CONFIG, attribution_retries=6, attribution_retry_sleep=0.1)
        ctx = gc.workflow_context(self._payload(s), cfg, time.time())
        target = s["run_dir"] / "agent-a1.jsonl"

        def late_write():
            time.sleep(0.25)
            write_agent_transcript(target, time.time() - 30, [TID])

        threading.Thread(target=late_write).start()
        res = gc.attribute_call(self._payload(s), ctx, cfg, time.time())
        assert res is not None and res["agent_file"] == str(target)
        assert res["attempts"] > 1

    def test_no_retry_when_disabled(self, tmp_path):
        gc = guard_common(tmp_path / "guard")
        s = make_session(tmp_path)
        cfg = dict(gc.DEFAULT_CONFIG, attribution_retries=0, attribution_retry_sleep=1.0)
        ctx = gc.workflow_context(self._payload(s), cfg, time.time())
        t = time.time()
        assert gc.attribute_call(self._payload(s), ctx, cfg, time.time()) is None
        assert time.time() - t < 0.5

    def test_only_the_tail_of_each_transcript_is_read(self, tmp_path):
        gc = guard_common(tmp_path / "guard")
        s = make_session(tmp_path)
        # id near the START of a file bigger than the tail -> not seen
        write_agent_transcript(s["run_dir"] / "agent-a1.jsonl", time.time() - 100, [TID])
        with open(s["run_dir"] / "agent-a1.jsonl", "a") as f:
            f.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "y" * 20000}]}}) + "\n")
        cfg = dict(gc.DEFAULT_CONFIG, attribution_retries=0, attribution_tail_bytes=4096)
        ctx = gc.workflow_context(self._payload(s), cfg, time.time())
        assert gc.attribute_call(self._payload(s), ctx, cfg, time.time()) is None
        # id at the END of a big file -> seen
        write_agent_transcript(s["run_dir"] / "agent-a2.jsonl", time.time() - 100, [TID], pad_bytes=20000)
        assert gc.attribute_call(self._payload(s), ctx, cfg, time.time())["agent_file"] == str(s["run_dir"] / "agent-a2.jsonl")

    def test_started_at_falls_back_to_file_time_when_first_entry_unparseable(self, tmp_path):
        gc = guard_common(tmp_path / "guard")
        s = make_session(tmp_path)
        target = s["run_dir"] / "agent-a1.jsonl"
        write_agent_transcript(target, time.time(), [TID], first_line="not json at all")
        past = time.time() - 777
        os.utime(target, (past, past))
        cfg = dict(gc.DEFAULT_CONFIG)
        ctx = gc.workflow_context(self._payload(s), cfg, time.time())
        res = gc.attribute_call(self._payload(s), ctx, cfg, time.time())
        assert res["kind"] == "workflow"
        assert res["started_at"] <= past + 1.0

    def test_missing_tool_use_id_is_none_without_searching(self, tmp_path):
        gc = guard_common(tmp_path / "guard")
        s = make_session(tmp_path)
        cfg = dict(gc.DEFAULT_CONFIG, attribution_retries=5, attribution_retry_sleep=1.0)
        p = self._payload(s, tool_use_id=None)
        del p["tool_use_id"]
        ctx = gc.workflow_context(p, cfg, time.time())
        t = time.time()
        assert gc.attribute_call(p, ctx, cfg, time.time()) is None
        assert time.time() - t < 0.5

    def test_defaults(self, tmp_path):
        gc = guard_common(tmp_path / "guard")
        assert gc.DEFAULT_CONFIG["attribution_tail_bytes"] == 262144
        assert gc.DEFAULT_CONFIG["attribution_retries"] == 2
        assert gc.DEFAULT_CONFIG["attribution_retry_sleep"] == 0.15


class TestAttributionLog:
    def _call(self, guard, s, tool_use_id=TID, tool_name="Bash"):
        stdin = json.dumps({"tool_name": tool_name, "tool_input": {"command": "ls"}, "session_id": s["session_id"],
                            "cwd": "/", "transcript_path": s["main_transcript"], "tool_use_id": tool_use_id})
        return gate_decision(run(GATE, stdin, guard))

    def test_gate_logs_hit_and_miss_lines_while_subagents_in_flight(self, tmp_path):
        guard = tmp_path / "guard"
        guard.mkdir()
        write_state(guard, {"five_hour": {"used_percentage": 20.0}})
        (guard / "config.json").write_text(json.dumps({"attribution_retries": 0, "workflow_probe_stale_seconds": 0}))
        s = make_session(tmp_path)
        t0 = time.time() - 300
        write_agent_transcript(s["run_dir"] / "agent-a1.jsonl", t0, [TID])
        assert self._call(guard, s) is None
        assert self._call(guard, s, tool_use_id="toolu_nowhere", tool_name="Read") is None
        lines = (guard / "attribution.log").read_text().splitlines()
        assert len(lines) == 2
        hit, miss = lines
        assert "Bash" in hit and TID in hit and " hit " in hit and "workflow" in hit
        assert "agent-a1.jsonl" in hit
        logged_started_at = float(hit.split("agent-a1.jsonl")[1].split()[0])
        assert abs(logged_started_at - t0) < 0.002          # transcript timestamps carry milliseconds
        assert "attempts=1" in hit and "decision=allow" in hit
        assert "Read" in miss and "toolu_nowhere" in miss and " miss " in miss

    def test_no_log_line_without_subagent_activity(self, tmp_path):
        guard = tmp_path / "guard"
        guard.mkdir()
        write_state(guard, {"five_hour": {"used_percentage": 20.0}})
        proj = tmp_path / "projects" / "-p"
        proj.mkdir(parents=True)
        (proj / "sess-q.jsonl").write_text("{}\n")
        s = {"session_id": "sess-q", "main_transcript": str(proj / "sess-q.jsonl")}
        assert self._call(guard, s) is None
        assert not (guard / "attribution.log").exists()

    def test_log_is_bounded(self, tmp_path):
        guard = tmp_path / "guard"
        guard.mkdir()
        write_state(guard, {"five_hour": {"used_percentage": 20.0}})
        (guard / "config.json").write_text(json.dumps({"attribution_retries": 0, "workflow_probe_stale_seconds": 0}))
        (guard / "attribution.log").write_text(("old line " * 12 + "\n") * 6000)   # ~650 KB
        s = make_session(tmp_path)
        write_agent_transcript(s["run_dir"] / "agent-a1.jsonl", time.time() - 300, [TID])
        assert self._call(guard, s) is None
        assert (guard / "attribution.log").stat().st_size <= 512 * 1024
        assert TID in (guard / "attribution.log").read_text().splitlines()[-1]


def boundary_guard(tmp_path: Path, pct: float, cfg_extra: dict | None = None) -> Path:
    guard = tmp_path / "guard"
    guard.mkdir(exist_ok=True)
    cfg = {"auto_resume": False, "workflow_probe_stale_seconds": 0, "attribution_retries": 0}
    cfg.update(cfg_extra or {})
    (guard / "config.json").write_text(json.dumps(cfg))
    write_state(guard, {"five_hour": {"used_percentage": pct, "resets_at": time.time() + 3600}})
    return guard


def write_episode(guard: Path, started_at: float, resets_at: float | None = None, window: str = "five_hour") -> None:
    (guard / "pause_episode.json").write_text(json.dumps(
        {"started_at": started_at, "window": window, "resets_at": resets_at if resets_at is not None else time.time() + 3600}))


def attributed_call(guard: Path, s: dict, tool_use_id: str = TID, tool_name: str = "Bash"):
    stdin = json.dumps({"tool_name": tool_name, "tool_input": {"command": "ls"}, "session_id": s["session_id"],
                        "cwd": "/", "transcript_path": s["main_transcript"], "tool_use_id": tool_use_id})
    return gate_decision(run(GATE, stdin, guard))


class TestPauseEpisode:
    def test_episode_persisted_when_line_reached_with_activity(self, tmp_path):
        guard = boundary_guard(tmp_path, 88.0)          # workflow line 85%, no episode yet
        s = make_session(tmp_path)
        before = time.time()
        assert attributed_call(guard, s, tool_use_id="toolu_unattributed") is not None
        ep = json.loads((guard / "pause_episode.json").read_text())
        assert before <= ep["started_at"] <= time.time()
        assert ep["window"] == "five_hour"
        assert ep["resets_at"] > time.time()

    def test_no_episode_without_subagent_activity(self, tmp_path):
        guard = boundary_guard(tmp_path, 96.0)
        proj = tmp_path / "projects" / "-p"
        proj.mkdir(parents=True)
        (proj / "sess-q.jsonl").write_text("{}\n")
        s = {"session_id": "sess-q", "main_transcript": str(proj / "sess-q.jsonl")}
        assert attributed_call(guard, s) is not None
        assert not (guard / "pause_episode.json").exists()

    def test_repeated_denials_keep_the_original_started_at(self, tmp_path):
        guard = boundary_guard(tmp_path, 88.0)
        s = make_session(tmp_path)
        assert attributed_call(guard, s, tool_use_id="toolu_u1") is not None
        first = json.loads((guard / "pause_episode.json").read_text())["started_at"]
        time.sleep(0.05)
        assert attributed_call(guard, s, tool_use_id="toolu_u2") is not None
        assert json.loads((guard / "pause_episode.json").read_text())["started_at"] == first

    def test_episode_expires_after_reset_time(self, tmp_path):
        guard = boundary_guard(tmp_path, 20.0)
        s = make_session(tmp_path)
        write_episode(guard, time.time() - 7200, resets_at=time.time() - 60)
        assert attributed_call(guard, s, tool_use_id="toolu_u") is None
        assert not (guard / "pause_episode.json").exists()

    def test_episode_expires_when_window_back_below_the_line(self, tmp_path):
        guard = boundary_guard(tmp_path, 60.0)
        s = make_session(tmp_path)
        write_episode(guard, time.time() - 100, resets_at=time.time() + 3600)
        assert attributed_call(guard, s, tool_use_id="toolu_u") is None
        assert not (guard / "pause_episode.json").exists()

    def test_expired_episode_is_replaced_when_line_reached_again(self, tmp_path):
        guard = boundary_guard(tmp_path, 88.0)
        s = make_session(tmp_path)
        write_episode(guard, time.time() - 7200, resets_at=time.time() - 60)
        assert attributed_call(guard, s, tool_use_id="toolu_u") is not None
        ep = json.loads((guard / "pause_episode.json").read_text())
        assert ep["started_at"] > time.time() - 10


class TestBoundaryPause:
    def test_agent_started_before_episode_is_allowed_to_finish(self, tmp_path):
        guard = boundary_guard(tmp_path, 88.0)
        s = make_session(tmp_path)
        write_episode(guard, time.time() - 100)
        write_agent_transcript(s["run_dir"] / "agent-a1.jsonl", time.time() - 200, [TID, "toolu_so"])
        assert attributed_call(guard, s) is None
        assert attributed_call(guard, s, tool_use_id="toolu_so", tool_name="StructuredOutput") is None
        assert not (guard / "paused_sessions.json").exists()
        log = (guard / "attribution.log").read_text()
        assert "allow-inflight" in log

    def test_agent_started_after_episode_is_denied_without_placeholder(self, tmp_path):
        guard = boundary_guard(tmp_path, 88.0)
        s = make_session(tmp_path)
        write_episode(guard, time.time() - 100)
        write_agent_transcript(s["run_dir"] / "agent-a2.jsonl", time.time() - 10, [TID, "toolu_so"])
        reason = attributed_call(guard, s)
        assert reason is not None
        assert "NEW agent" in reason
        assert "after the pause line" in reason
        assert "do NOT call StructuredOutput" in reason
        assert "end your turn" in reason
        assert "re-run" in reason
        assert "IF YOU ARE THE PARENT SESSION" not in reason
        # its StructuredOutput is denied too — a placeholder would be cached and replayed
        assert attributed_call(guard, s, tool_use_id="toolu_so", tool_name="StructuredOutput") is not None
        assert "deny-new-agent" in (guard / "attribution.log").read_text()

    def test_new_agent_denial_records_the_paused_session(self, tmp_path):
        guard = boundary_guard(tmp_path, 88.0, {"auto_resume": True, "claude_bin": "/bin/false"})
        s = make_session(tmp_path)
        write_episode(guard, time.time() - 100)
        write_agent_transcript(s["run_dir"] / "agent-a2.jsonl", time.time() - 10, [TID])
        assert attributed_call(guard, s) is not None
        recorded = json.loads((guard / "paused_sessions.json").read_text())
        assert s["run_id"] in recorded[s["session_id"]]["workflows"]

    def test_unattributed_call_keeps_role_message_and_structured_output(self, tmp_path):
        guard = boundary_guard(tmp_path, 88.0)
        s = make_session(tmp_path)
        write_episode(guard, time.time() - 100)
        reason = attributed_call(guard, s, tool_use_id="toolu_nowhere")
        assert "IF YOU ARE A SUBAGENT" in reason
        assert "IF YOU ARE THE PARENT SESSION" in reason
        assert "NEW agent" not in reason
        assert attributed_call(guard, s, tool_use_id="toolu_nowhere2", tool_name="StructuredOutput") is None

    def test_parent_call_keeps_role_message(self, tmp_path):
        guard = boundary_guard(tmp_path, 88.0)
        s = make_session(tmp_path)
        write_episode(guard, time.time() - 100)
        write_agent_transcript(Path(s["main_transcript"]), time.time() - 900, [TID])
        reason = attributed_call(guard, s)
        assert "IF YOU ARE THE PARENT SESSION" in reason
        assert "NEW agent" not in reason
        assert s["run_id"] in reason and "resumeFromRunId" in reason

    def test_first_call_at_the_line_creates_episode_and_lets_running_agents_continue(self, tmp_path):
        guard = boundary_guard(tmp_path, 88.0)
        s = make_session(tmp_path)
        write_agent_transcript(s["run_dir"] / "agent-a1.jsonl", time.time() - 200, [TID])
        assert attributed_call(guard, s) is None
        assert (guard / "pause_episode.json").exists()

    def test_hard_ceiling_denies_everything_but_allow_tools_and_finished_results(self, tmp_path):
        guard = boundary_guard(tmp_path, 98.0)
        s = make_session(tmp_path)
        write_episode(guard, time.time() - 100)
        write_agent_transcript(s["run_dir"] / "agent-a1.jsonl", time.time() - 200, [TID, "toolu_so", "toolu_sw"])
        reason = attributed_call(guard, s)
        assert reason is not None
        assert "hard ceiling" in reason and "97%" in reason
        # RC5 (2026-10-11): a finished result of an agent that was running before the
        # pause is kept - denying it saved no API call and threw away up to 77 min of work.
        assert attributed_call(guard, s, tool_use_id="toolu_so", tool_name="StructuredOutput") is None
        assert attributed_call(guard, s, tool_use_id="toolu_sw", tool_name="ScheduleWakeup") is None

    def test_hard_ceiling_is_configurable(self, tmp_path):
        guard = boundary_guard(tmp_path, 92.0, {"hard_ceiling": 0.91})
        s = make_session(tmp_path)
        write_episode(guard, time.time() - 100)
        write_agent_transcript(s["run_dir"] / "agent-a1.jsonl", time.time() - 200, [TID])
        assert "hard ceiling" in attributed_call(guard, s)

    def test_boundary_pause_disabled_restores_old_behaviour(self, tmp_path):
        guard = boundary_guard(tmp_path, 88.0, {"boundary_pause": False})
        s = make_session(tmp_path)
        write_episode(guard, time.time() - 100)
        write_agent_transcript(s["run_dir"] / "agent-a1.jsonl", time.time() - 200, [TID])
        reason = attributed_call(guard, s)
        assert reason is not None
        assert "IF YOU ARE A SUBAGENT" in reason

    def test_stale_snapshot_during_boundary_pause_still_spawns_a_probe(self, tmp_path):
        """In-flight agents keep burning during a boundary pause; the hard
        ceiling can only bind if the numbers keep being refreshed."""
        bin_path, calls_log = make_fake_claude(tmp_path, FAKE_CLAUDE_STREAM_SRC)
        guard = boundary_guard(tmp_path, 88.0, {"claude_bin": str(bin_path), "workflow_probe_stale_seconds": 60})
        write_state(guard, {"five_hour": {"used_percentage": 88.0, "resets_at": time.time() + 3600}},
                    captured_at=time.time() - 900)
        s = make_session(tmp_path)
        write_episode(guard, time.time() - 100)
        write_agent_transcript(s["run_dir"] / "agent-a1.jsonl", time.time() - 200, [TID])
        assert attributed_call(guard, s) is None
        deadline = time.time() + 8
        while not read_calls(calls_log) and time.time() < deadline:
            time.sleep(0.2)
        assert len(read_calls(calls_log)) == 1

    def test_defaults(self, tmp_path):
        gc = guard_common(tmp_path / "guard")
        assert gc.DEFAULT_CONFIG["hard_ceiling"] == 0.97
        assert gc.DEFAULT_CONFIG["boundary_pause"] is True


class TestLaunchFloor:
    def test_default_headroom_is_one_phase_not_a_run(self, tmp_path):
        gc = guard_common(tmp_path / "guard")
        assert gc.DEFAULT_CONFIG["workflow_min_headroom"] == 0.10


class TestRunRecordStatusWins:
    """<session dir>/workflows/<run id>.json is authoritative: a run whose
    record says completed/killed/failed is not in flight, however fresh its
    journal looks (seen live: wf_00000001-aaa lowered the parent's pause line
    two hours after it completed)."""

    def _call(self, tmp_path, s, pct):
        guard = boundary_guard(tmp_path, pct)
        stdin = json.dumps({"tool_name": "Bash", "tool_input": {"command": "ls"}, "session_id": s["session_id"],
                            "cwd": "/", "transcript_path": s["main_transcript"]})
        return gate_decision(run(GATE, stdin, guard))

    @pytest.mark.parametrize("status", ["completed", "killed", "failed"])
    def test_finished_record_overrides_fresh_journal(self, tmp_path, status):
        s = make_session(tmp_path)                       # fresh mtimes, no journal finish marker
        write_run_record(session_dir_of(s), s["run_id"], status)
        assert self._call(tmp_path, s, 88.0) is None      # line is 90%, not the workflow 85%
        reason = self._call(tmp_path, s, 96.0)
        assert "Workflow run" not in reason and s["run_id"] not in reason

    def test_running_record_keeps_the_run_live(self, tmp_path):
        s = make_session(tmp_path)
        write_run_record(session_dir_of(s), s["run_id"], "running")
        reason = self._call(tmp_path, s, 88.0)
        assert reason is not None and s["run_id"] in reason

    def test_no_record_keeps_the_heuristic(self, tmp_path):
        s = make_session(tmp_path)
        assert s["run_id"] in self._call(tmp_path, s, 88.0)
        s2 = make_session(tmp_path / "other", run_id="wf_old", live=False)
        assert self._call(tmp_path / "other", s2, 88.0) is None

    def test_unreadable_record_keeps_the_heuristic(self, tmp_path):
        s = make_session(tmp_path)
        p = write_run_record(session_dir_of(s), s["run_id"], "completed")
        p.write_text("{not json")
        assert s["run_id"] in self._call(tmp_path, s, 88.0)


    @pytest.mark.parametrize("status", ["completed", "killed", "failed"])
    def test_resumed_run_is_live_when_activity_is_newer_than_the_record(self, tmp_path, status):
        """resumeFromRunId re-uses the run id but does not rewrite the record
        (seen live 2026-09-21: wf_00000002-bbb said "failed" from 10:13 while
        its resumed agent wrote its transcript at 13:47, so the run was judged
        finished and none of its calls could be attributed). A terminal record
        wins only while it is at least as fresh as the run's last activity."""
        s = make_session(tmp_path)
        p = write_run_record(session_dir_of(s), s["run_id"], status)
        old = time.time() - 3600
        os.utime(p, (old, old))                          # record written long before the transcripts
        reason = self._call(tmp_path, s, 88.0)
        assert reason is not None and s["run_id"] in reason

    def test_finished_record_newer_than_activity_still_wins(self, tmp_path):
        s = make_session(tmp_path)
        p = write_run_record(session_dir_of(s), s["run_id"], "failed")
        fresh = time.time() + 5
        os.utime(p, (fresh, fresh))                      # record written after the last transcript write
        assert self._call(tmp_path, s, 88.0) is None


class TestSelfScheduledSessions:
    """A paused session that schedules its own wake-up must not also be
    fork-resumed by the watcher (two copies of one session)."""

    def _paused_registry(self, guard, tmp_path, extra=None):
        entry = {"cwd": str(tmp_path), "permission_mode": "acceptEdits", "denied_at": time.time() - 300,
                 "first_denied_at": time.time() - 300, "resets_at": time.time() - 60}
        entry.update(extra or {})
        (guard / "paused_sessions.json").write_text(json.dumps({"sess-self": entry}))

    def test_watcher_skips_self_scheduled_session_and_logs_why(self, tmp_path):
        bin_path, calls_log = make_fake_claude(tmp_path)
        guard = tmp_path / "guard"
        guard.mkdir()
        (guard / "config.json").write_text(json.dumps({"claude_bin": str(bin_path), "resume_delay_seconds": 0,
                                                       "watcher_poll_seconds": 1}))
        self._paused_registry(guard, tmp_path, {"self_scheduled": True, "self_scheduled_at": time.time() - 200,
                                                "self_scheduled_tool": "ScheduleWakeup"})
        proc = run(WATCHER, "", guard, "--foreground")
        assert proc.returncode == 0, proc.stderr
        time.sleep(0.5)
        assert read_calls(calls_log) == []
        assert "not forking session sess-self" in proc.stdout
        assert "own wake-up" in proc.stdout and "ScheduleWakeup" in proc.stdout
        assert json.loads((guard / "paused_sessions.json").read_text()) == {}

    def test_gate_marks_session_self_scheduled_when_it_lets_schedulewakeup_through(self, tmp_path):
        guard = tmp_path / "guard"
        guard.mkdir()
        (guard / "config.json").write_text(json.dumps({"claude_bin": "/bin/false"}))
        write_state(guard, {"five_hour": {"used_percentage": 96.0, "resets_at": time.time() + 3600}})
        base = {"session_id": "sess-self", "cwd": str(tmp_path), "permission_mode": "acceptEdits"}
        assert gate_decision(run(GATE, json.dumps(dict(base, tool_name="Bash", tool_input={})), guard)) is not None
        before = json.loads((guard / "paused_sessions.json").read_text())["sess-self"]
        assert "self_scheduled" not in before
        t = time.time()
        stdin = json.dumps(dict(base, tool_name="ScheduleWakeup", tool_input={"delaySeconds": 900}))
        assert gate_decision(run(GATE, stdin, guard)) is None
        after = json.loads((guard / "paused_sessions.json").read_text())["sess-self"]
        assert after["self_scheduled"] is True
        assert t <= after["self_scheduled_at"] <= time.time()
        assert after["self_scheduled_tool"] == "ScheduleWakeup"
        for k in ("cwd", "permission_mode", "denied_at", "first_denied_at", "resets_at"):
            assert after[k] == before[k]

    def test_croncreate_marks_too_when_allowed(self, tmp_path):
        guard = tmp_path / "guard"
        guard.mkdir()
        (guard / "config.json").write_text(json.dumps({"claude_bin": "/bin/false",
                                                       "allow_tools": ["ScheduleWakeup", "CronCreate"]}))
        write_state(guard, {"five_hour": {"used_percentage": 96.0, "resets_at": time.time() + 3600}})
        base = {"session_id": "sess-cron", "cwd": str(tmp_path)}
        assert gate_decision(run(GATE, json.dumps(dict(base, tool_name="Bash", tool_input={})), guard)) is not None
        stdin = json.dumps(dict(base, tool_name="CronCreate", tool_input={"cron": "0 * * * *"}))
        assert gate_decision(run(GATE, stdin, guard)) is None
        entry = json.loads((guard / "paused_sessions.json").read_text())["sess-cron"]
        assert entry["self_scheduled"] is True and entry["self_scheduled_tool"] == "CronCreate"

    def test_schedulewakeup_from_an_unpaused_session_records_nothing(self, tmp_path):
        guard = tmp_path / "guard"
        guard.mkdir()
        write_state(guard, {"five_hour": {"used_percentage": 20.0}})
        stdin = json.dumps({"tool_name": "ScheduleWakeup", "tool_input": {}, "session_id": "sess-free", "cwd": "/"})
        assert gate_decision(run(GATE, stdin, guard)) is None
        assert not (guard / "paused_sessions.json").exists()

    def test_gate_deny_after_self_schedule_keeps_the_flag(self, tmp_path):
        guard = tmp_path / "guard"
        guard.mkdir()
        (guard / "config.json").write_text(json.dumps({"claude_bin": "/bin/false"}))
        write_state(guard, {"five_hour": {"used_percentage": 96.0, "resets_at": time.time() + 3600}})
        base = {"session_id": "sess-self", "cwd": str(tmp_path)}
        assert gate_decision(run(GATE, json.dumps(dict(base, tool_name="Bash", tool_input={})), guard)) is not None
        assert gate_decision(run(GATE, json.dumps(dict(base, tool_name="ScheduleWakeup", tool_input={})), guard)) is None
        assert gate_decision(run(GATE, json.dumps(dict(base, tool_name="Bash", tool_input={})), guard)) is not None
        assert json.loads((guard / "paused_sessions.json").read_text())["sess-self"]["self_scheduled"] is True



# --- how a paused parent session will wake (bug of 2026-09-24) ---------------
# A session paused at 23:13 with two workflows in flight was told "this session
# will be resumed automatically", but the watcher never forks a session with
# workflows in flight (resumeFromRunId is same-session), so it sat idle until the
# owner came back 12 hours later. Only a background alarm can wake such a
# session, so the parent must be told the truth and handed the exact alarm
# command the gate lets through.
import re  # noqa: E402

ALARM_IN_REASON = re.compile(
    r"# usage-guard-alarm\npython3 -c \"import time; time\.sleep\((\d+)\); print\('alarm'\)\"")


class TestPausedParentIsToldHowItWillWake:
    def _paused_parent(self, tmp_path, cfg, resets_in=3600.0):
        guard = tmp_path / "guard"
        guard.mkdir(exist_ok=True)
        (guard / "config.json").write_text(json.dumps(cfg))
        write_state(guard, {"five_hour": {"used_percentage": 96.0, "resets_at": time.time() + resets_in}})
        s = make_session(tmp_path)
        base = {"session_id": s["session_id"], "cwd": str(tmp_path), "transcript_path": s["main_transcript"]}
        reason = gate_decision(run(GATE, json.dumps(dict(base, tool_name="Bash", tool_input={"command": "ls"})), guard))
        return guard, base, reason

    AUTO = {"auto_resume": True, "claude_bin": "/bin/false"}

    def test_workflows_in_flight_parent_is_not_promised_an_automatic_resume(self, tmp_path):
        _, _, reason = self._paused_parent(tmp_path, self.AUTO)
        assert "resumed automatically" not in reason

    def test_workflows_in_flight_parent_gets_an_alarm_the_gate_accepts(self, tmp_path):
        guard, base, reason = self._paused_parent(tmp_path, self.AUTO)
        cmd = ALARM_IN_REASON.search(reason).group(0)
        assert gate_decision(run(GATE, json.dumps(dict(base, tool_name="Bash", tool_input={"command": cmd})), guard)) is None

    def test_alarm_is_to_run_in_the_background(self, tmp_path):
        _, _, reason = self._paused_parent(tmp_path, self.AUTO)
        assert "run_in_background" in reason

    def test_alarm_sleeps_until_just_after_the_reset(self, tmp_path):
        _, _, reason = self._paused_parent(tmp_path, self.AUTO, resets_in=3600.0)
        assert 3600 + 30 <= int(ALARM_IN_REASON.search(reason).group(1)) <= 3600 + 150

    def test_alarm_for_a_distant_reset_is_capped_at_one_window(self, tmp_path):
        _, _, reason = self._paused_parent(tmp_path, self.AUTO, resets_in=30000.0)
        assert int(ALARM_IN_REASON.search(reason).group(1)) == 18000

    def test_auto_resume_off_parent_gets_the_alarm_too(self, tmp_path):
        _, _, reason = self._paused_parent(tmp_path, {"auto_resume": False})
        assert ALARM_IN_REASON.search(reason) is not None

    def test_alarm_disabled_parent_gets_no_alarm_and_no_false_promise(self, tmp_path):
        _, _, reason = self._paused_parent(tmp_path, dict(self.AUTO, alarm_allow=False))
        assert (ALARM_IN_REASON.search(reason), "resumed automatically" in reason) == (None, False)

    def test_fork_mode_keeps_the_automatic_resume_and_needs_no_alarm(self, tmp_path):
        _, _, reason = self._paused_parent(tmp_path, dict(self.AUTO, auto_resume_with_workflows="fork"))
        assert ("resumed automatically" in reason, ALARM_IN_REASON.search(reason)) == (True, None)


# ---------------------------------------------------------------------------
# Two accounts, switched by `cswap auto` (claude-swap). 2026-09-24: the guard
# paused this session at 23:13 because account 2 was near its limit; cswap
# switched to account 1 (plenty of room) at 23:17; the guard never noticed and
# the session sat idle for 15 hours. With two accounts "over the limit" is a
# property of the ACTIVE account, not of the owner's capacity. The guard reads
# cswap's state files (fixtures under <guard dir>/cswap here; see run()).
# ---------------------------------------------------------------------------
from datetime import datetime, timezone  # noqa: E402


def iso_utc(t: float) -> str:
    return datetime.fromtimestamp(t, timezone.utc).isoformat()


def cswap_row(five: float, seven: float, age: float = 30.0, five_reset_in: float = 3600.0,
              seven_reset_in: float = 3 * 86400.0, scoped=(), **extra) -> dict:
    """One usage.json account row in cswap's schemaVersion-2 shape."""
    now = time.time()
    row = {
        "email": "someone@example.com", "claimId": None, "claimUntil": 0.0, "authDeadStrikes": 0,
        "consecutiveFailures": 0, "lastError": None, "backoffUntil": None, "lastAttemptAt": now - age,
        "lastGood": {
            "five_hour": {"pct": five, "resets_at": iso_utc(now + five_reset_in), "countdown": "x", "clock": "x"},
            "seven_day": {"pct": seven, "resets_at": iso_utc(now + seven_reset_in), "countdown": "x", "clock": "x"},
            "scoped": [{"name": n, "pct": p, "resets_at": iso_utc(now + seven_reset_in)} for n, p in scoped],
        },
        "fetchedAt": now - age, "nextPollAt": now + 200, "pollIntervalS": 270.0,
    }
    row.update(extra)
    return row


def write_cswap(guard: Path, active: str, rows: dict, disabled=(), last_switch_at: float | None = None,
                settings: dict | None = None, quarantine: dict | None = None) -> Path:
    """cswap's backup dir: cache/usage.json, sequence.json, autoswitch_state.json, settings.json."""
    d = guard / "cswap"
    (d / "cache").mkdir(parents=True, exist_ok=True)
    (d / "cache" / "usage.json").write_text(json.dumps({"schemaVersion": 2, "accounts": rows}))
    accounts = {n: {"email": f"acct{n}@example.com", "uuid": f"u{n}", "added": "2026-09-19T23:14:40Z"} for n in rows}
    for n in disabled:
        accounts[n]["disabled"] = True
    (d / "sequence.json").write_text(json.dumps({
        "activeAccountNumber": int(active), "lastUpdated": "2026-09-24T21:17:26Z",
        "sequence": sorted(int(n) for n in rows), "accounts": accounts}))
    (d / "autoswitch_state.json").write_text(json.dumps({
        "schemaVersion": 1, "lastSwitchAt": last_switch_at, "lastSwitchTo": active, "lastSwitchFrom": 0,
        "quarantine": quarantine or {}}))
    (d / "settings.json").write_text(json.dumps({"schemaVersion": 1, "autoswitch": settings or {}}))
    return d


def cswap_guard(tmp_path: Path, pct: float, cfg_extra: dict | None = None, resets_in: float = 3600.0,
                captured_age: float = 0.0, window: str = "five_hour") -> tuple[Path, Path]:
    """A guard dir whose snapshot has `window` at `pct`, with a FAKE claude for
    any probe the gate spawns (never the real CLI). Returns (guard, calls log)."""
    bin_path, calls_log = make_fake_claude(tmp_path, FAKE_CLAUDE_STREAM_SRC)
    guard = tmp_path / "guard"
    guard.mkdir(exist_ok=True)
    cfg = {"claude_bin": str(bin_path), "auto_resume": False, "attribution_retries": 0}
    cfg.update(cfg_extra or {})
    (guard / "config.json").write_text(json.dumps(cfg))
    write_state(guard, {window: {"used_percentage": pct, "resets_at": time.time() + resets_in}},
                captured_at=time.time() - captured_age)
    return guard, calls_log


def incident_cswap(guard: Path, **kw) -> Path:
    """The 2026-09-24 shape: account 2 active and near its limit, account 1 with room."""
    return write_cswap(guard, "2", {"2": cswap_row(93.0, 40.0), "1": cswap_row(5.0, 64.0)}, **kw)


def wait_calls(calls_log: Path, n: int = 1, timeout: float = 8.0) -> list[dict]:
    deadline = time.time() + timeout
    while len(read_calls(calls_log)) < n and time.time() < deadline:
        time.sleep(0.2)
    return read_calls(calls_log)


class TestCswapStandby:
    def test_standby_account_lets_the_call_through(self, tmp_path):
        guard, _ = cswap_guard(tmp_path, 93.0)
        incident_cswap(guard)
        assert gate_decision(run(GATE, PRETOOLUSE_STDIN, guard)) is None
        assert not (guard / "paused_sessions.json").exists()

    def test_standby_decision_is_logged_with_the_account_and_its_readings(self, tmp_path):
        guard, _ = cswap_guard(tmp_path, 93.0)
        incident_cswap(guard)
        assert gate_decision(run(GATE, PRETOOLUSE_STDIN, guard)) is None
        line = (guard / "cswap.log").read_text().splitlines()[-1]
        assert "allow-standby" in line
        assert "standby=1" in line
        assert "five_hour 5.0%" in line and "seven_day 64.0%" in line
        assert "active=2" in line and "93.0%" in line

    def test_projected_pause_with_workflow_in_flight_is_lifted_by_a_standby(self, tmp_path):
        guard, _ = cswap_guard(tmp_path, 88.0, {"workflow_probe_stale_seconds": 0})   # workflow line 85%
        incident_cswap(guard)
        s = make_session(tmp_path)
        assert attributed_call(guard, s, tool_use_id="toolu_unattributed") is None
        assert "decision=allow-standby" in (guard / "attribution.log").read_text()
        assert not (guard / "pause_episode.json").exists()

    def test_standby_must_sit_below_cswap_threshold_minus_hysteresis(self, tmp_path):
        guard, _ = cswap_guard(tmp_path, 93.0)
        write_cswap(guard, "2", {"2": cswap_row(93.0, 40.0), "1": cswap_row(82.0, 64.0)})   # 82 >= 90-10
        assert "PAUSED" in gate_decision(run(GATE, PRETOOLUSE_STDIN, guard))

    def test_cswap_settings_move_the_standby_line(self, tmp_path):
        guard, _ = cswap_guard(tmp_path, 93.0)
        write_cswap(guard, "2", {"2": cswap_row(93.0, 40.0), "1": cswap_row(82.0, 64.0)},
                    settings={"threshold": 95.0, "hysteresisPct": 5.0})                    # 82 < 95-5
        assert gate_decision(run(GATE, PRETOOLUSE_STDIN, guard)) is None

    def test_disabled_account_is_not_a_standby(self, tmp_path):
        guard, _ = cswap_guard(tmp_path, 93.0)
        incident_cswap(guard, disabled=("1",))
        assert "PAUSED" in gate_decision(run(GATE, PRETOOLUSE_STDIN, guard))

    def test_quarantined_account_is_not_a_standby(self, tmp_path):
        guard, _ = cswap_guard(tmp_path, 93.0)
        incident_cswap(guard, quarantine={"1": {"reason": "dead refresh token", "at": time.time() - 60}})
        assert "PAUSED" in gate_decision(run(GATE, PRETOOLUSE_STDIN, guard))

    @pytest.mark.parametrize("problem", [{"lastError": "http-401"}, {"backoffUntil": time.time() + 900},
                                         {"authDeadStrikes": 1}])
    def test_account_marked_unusable_by_cswap_is_not_a_standby(self, tmp_path, problem):
        guard, _ = cswap_guard(tmp_path, 93.0)
        write_cswap(guard, "2", {"2": cswap_row(93.0, 40.0), "1": cswap_row(5.0, 64.0, **problem)})
        assert "PAUSED" in gate_decision(run(GATE, PRETOOLUSE_STDIN, guard))

    @pytest.mark.parametrize("stale", ["1", "2"])
    def test_stale_cswap_readings_restore_the_plain_pause(self, tmp_path, stale):
        guard, _ = cswap_guard(tmp_path, 93.0)
        rows = {"2": cswap_row(93.0, 40.0), "1": cswap_row(5.0, 64.0)}
        rows[stale] = cswap_row(rows[stale]["lastGood"]["five_hour"]["pct"], 50.0, age=2000.0)   # > 900 s old
        write_cswap(guard, "2", rows)
        assert "PAUSED" in gate_decision(run(GATE, PRETOOLUSE_STDIN, guard))

    @pytest.mark.parametrize("model,allowed", [(None, True), ("Fable", False), ("all", False), ("Opus", True)])
    def test_model_windows_count_only_when_cswap_is_told_to_watch_them(self, tmp_path, model, allowed):
        guard, _ = cswap_guard(tmp_path, 93.0)
        write_cswap(guard, "2", {"2": cswap_row(93.0, 40.0), "1": cswap_row(5.0, 64.0, scoped=[("Fable", 97.0)])},
                    settings={"model": model})
        assert (gate_decision(run(GATE, PRETOOLUSE_STDIN, guard)) is None) is allowed

    def test_cswap_aware_false_restores_the_plain_pause(self, tmp_path):
        guard, _ = cswap_guard(tmp_path, 93.0, {"cswap_aware": False})
        incident_cswap(guard)
        assert "PAUSED" in gate_decision(run(GATE, PRETOOLUSE_STDIN, guard))

    @pytest.mark.parametrize("breakage", ["cache/usage.json", "sequence.json"])
    def test_unreadable_cswap_files_restore_the_plain_pause(self, tmp_path, breakage):
        guard, _ = cswap_guard(tmp_path, 93.0)
        d = incident_cswap(guard)
        (d / breakage).write_text("{not json")
        assert "PAUSED" in gate_decision(run(GATE, PRETOOLUSE_STDIN, guard))

    def test_unknown_usage_schema_restores_the_plain_pause(self, tmp_path):
        guard, _ = cswap_guard(tmp_path, 93.0)
        d = incident_cswap(guard)
        usage = json.loads((d / "cache" / "usage.json").read_text())
        (d / "cache" / "usage.json").write_text(json.dumps(dict(usage, schemaVersion=3)))
        assert "PAUSED" in gate_decision(run(GATE, PRETOOLUSE_STDIN, guard))

    def test_hard_ceiling_still_denies_with_a_standby(self, tmp_path):
        guard, _ = cswap_guard(tmp_path, 98.0)
        write_cswap(guard, "2", {"2": cswap_row(98.0, 40.0), "1": cswap_row(5.0, 64.0)})
        reason = gate_decision(run(GATE, PRETOOLUSE_STDIN, guard))
        assert "Hard ceiling 97% reached" in reason
        assert not (guard / "cswap.log").exists()

    def test_hard_ceiling_with_a_standby_says_so_and_wakes_soon(self, tmp_path):
        guard, _ = cswap_guard(tmp_path, 98.0, resets_in=4 * 3600)
        write_cswap(guard, "2", {"2": cswap_row(98.0, 40.0), "1": cswap_row(5.0, 64.0)})
        s = make_session(tmp_path)          # workflows in flight: only an alarm can wake the parent
        stdin = json.dumps({"tool_name": "Bash", "tool_input": {"command": "ls"}, "session_id": s["session_id"],
                            "cwd": str(tmp_path), "transcript_path": s["main_transcript"]})
        reason = gate_decision(run(GATE, stdin, guard))
        assert "standby" in reason and "account 1" in reason
        assert int(ALARM_IN_REASON.search(reason).group(1)) <= 600

    def test_standby_allow_refreshes_the_snapshot_through_the_rate_limited_probe(self, tmp_path):
        guard, calls_log = cswap_guard(tmp_path, 93.0, {"workflow_probe_stale_seconds": 60}, captured_age=300)
        incident_cswap(guard)
        assert gate_decision(run(GATE, PRETOOLUSE_STDIN, guard)) is None     # no workflow in flight
        assert len(wait_calls(calls_log)) == 1
        assert "cswap" in (guard / "probe_spawns.log").read_text()
        assert gate_decision(run(GATE, PRETOOLUSE_STDIN, guard)) is None
        time.sleep(1.0)
        assert len(read_calls(calls_log)) == 1


class TestCswapSwitchedSnapshot:
    def test_snapshot_older_than_the_last_switch_is_replaced_by_cswap_numbers(self, tmp_path):
        guard, _ = cswap_guard(tmp_path, 96.0, {"workflow_probe_stale_seconds": 0}, captured_age=600)
        write_cswap(guard, "1", {"1": cswap_row(5.0, 64.0), "2": cswap_row(96.0, 40.0)},
                    last_switch_at=time.time() - 300)
        assert gate_decision(run(GATE, PRETOOLUSE_STDIN, guard)) is None

    def test_snapshot_taken_on_another_account_is_replaced(self, tmp_path):
        guard, _ = cswap_guard(tmp_path, 96.0, {"workflow_probe_stale_seconds": 0})
        state = json.loads((guard / "state.json").read_text())
        (guard / "state.json").write_text(json.dumps(dict(state, cswap_account="2")))
        write_cswap(guard, "1", {"1": cswap_row(5.0, 64.0), "2": cswap_row(96.0, 40.0)},
                    last_switch_at=time.time() - 3600)
        assert gate_decision(run(GATE, PRETOOLUSE_STDIN, guard)) is None

    def test_snapshot_newer_than_the_switch_is_trusted(self, tmp_path):
        guard, _ = cswap_guard(tmp_path, 96.0, {"workflow_probe_stale_seconds": 0})
        write_cswap(guard, "1", {"1": cswap_row(5.0, 64.0), "2": cswap_row(96.0, 40.0)},
                    last_switch_at=time.time() - 3600)
        assert "PAUSED" in gate_decision(run(GATE, PRETOOLUSE_STDIN, guard))

    def test_switched_snapshot_triggers_a_probe_even_when_young(self, tmp_path):
        guard, calls_log = cswap_guard(tmp_path, 96.0, {"workflow_probe_stale_seconds": 60}, captured_age=20)
        write_cswap(guard, "1", {"1": cswap_row(5.0, 64.0), "2": cswap_row(96.0, 40.0)},
                    last_switch_at=time.time() - 10)
        assert gate_decision(run(GATE, PRETOOLUSE_STDIN, guard)) is None
        assert len(wait_calls(calls_log)) == 1
        assert "switched" in (guard / "probe_spawns.log").read_text()

    def test_switched_to_an_account_that_is_over_too_still_pauses(self, tmp_path):
        guard, _ = cswap_guard(tmp_path, 96.0, {"workflow_probe_stale_seconds": 0}, captured_age=600)
        write_cswap(guard, "1", {"1": cswap_row(94.0, 64.0), "2": cswap_row(96.0, 40.0)},
                    last_switch_at=time.time() - 300)
        reason = gate_decision(run(GATE, PRETOOLUSE_STDIN, guard))
        assert "PAUSED" in reason and "94.0%" in reason

    def test_switch_with_stale_cswap_readings_keeps_the_plain_pause(self, tmp_path):
        guard, _ = cswap_guard(tmp_path, 96.0, {"workflow_probe_stale_seconds": 0}, captured_age=600)
        write_cswap(guard, "1", {"1": cswap_row(5.0, 64.0, age=2000.0), "2": cswap_row(96.0, 40.0)},
                    last_switch_at=time.time() - 300)
        assert "96.0%" in gate_decision(run(GATE, PRETOOLUSE_STDIN, guard))


class TestCswapAllAccountsFull:
    def _full(self, tmp_path, other_reset_in=3600.0, active_reset_in=4 * 3600.0):
        guard, _ = cswap_guard(tmp_path, 96.0, {"workflow_probe_stale_seconds": 0}, resets_in=active_reset_in)
        write_cswap(guard, "2", {"2": cswap_row(96.0, 40.0, five_reset_in=active_reset_in),
                                 "1": cswap_row(10.0, 85.0, seven_reset_in=other_reset_in)})
        return guard

    def test_message_names_the_accounts_and_when_the_first_frees(self, tmp_path):
        guard = self._full(tmp_path)
        frees = time.strftime("%H:%M", time.localtime(time.time() + 3600))
        reason = gate_decision(run(GATE, PRETOOLUSE_STDIN, guard))
        assert "account 1" in reason and "account 2" in reason
        assert "seven_day 85.0%" in reason
        assert "account 1 frees up first" in reason
        assert frees in reason

    def test_alarm_sleeps_until_the_first_account_frees_not_the_active_reset(self, tmp_path):
        guard = self._full(tmp_path)
        s = make_session(tmp_path)
        stdin = json.dumps({"tool_name": "Bash", "tool_input": {"command": "ls"}, "session_id": s["session_id"],
                            "cwd": str(tmp_path), "transcript_path": s["main_transcript"]})
        reason = gate_decision(run(GATE, stdin, guard))
        assert 3600 + 30 <= int(ALARM_IN_REASON.search(reason).group(1)) <= 3600 + 150

    def test_alarm_for_a_distant_first_free_is_capped(self, tmp_path):
        guard = self._full(tmp_path, other_reset_in=30000.0, active_reset_in=40000.0)
        reason = gate_decision(run(GATE, PRETOOLUSE_STDIN, guard))
        assert int(ALARM_IN_REASON.search(reason).group(1)) == 18000


class TestCswapLaunchHeadroom:
    def _launch(self, tmp_path, other_five):
        guard, _ = cswap_guard(tmp_path, 85.0, {"workflow_probe_stale_seconds": 0})
        write_cswap(guard, "2", {"2": cswap_row(85.0, 40.0), "1": cswap_row(other_five, 64.0)})
        stdin = json.dumps({"tool_name": "Workflow", "tool_input": {"script": "x"}, "session_id": "s"})
        return guard, gate_decision(run(GATE, stdin, guard))

    def test_launch_is_not_refused_while_a_standby_exists(self, tmp_path):
        guard, reason = self._launch(tmp_path, 5.0)
        assert reason is None
        assert "allow-standby" in (guard / "cswap.log").read_text()

    def test_launch_is_refused_when_the_other_account_has_no_room_either(self, tmp_path):
        _, reason = self._launch(tmp_path, 82.0)
        assert "headroom" in reason


class TestCswapWatcher:
    def _watcher_guard(self, tmp_path):
        bin_path, calls_log = make_fake_claude(tmp_path)
        guard = tmp_path / "guard"
        guard.mkdir()
        (guard / "config.json").write_text(json.dumps({"claude_bin": str(bin_path), "resume_delay_seconds": 0,
                                                       "watcher_poll_seconds": 1}))
        (guard / "paused_sessions.json").write_text(json.dumps({"sess-sb": {
            "cwd": str(tmp_path), "denied_at": time.time() - 60, "resets_at": time.time() + 3600}}))
        return guard, calls_log

    def test_watcher_resumes_once_a_standby_account_exists(self, tmp_path):
        guard, calls_log = self._watcher_guard(tmp_path)
        write_state(guard, {"five_hour": {"used_percentage": 96.0, "resets_at": time.time() + 3600}})
        incident_cswap(guard)
        proc = run(WATCHER, "", guard, "--foreground")
        assert proc.returncode == 0, proc.stderr
        assert [c["argv"][:2] for c in wait_calls(calls_log)] == [["--resume", "sess-sb"]]
        assert "standby" in proc.stdout

    def test_watcher_resumes_once_cswap_has_switched(self, tmp_path):
        guard, calls_log = self._watcher_guard(tmp_path)
        write_state(guard, {"five_hour": {"used_percentage": 96.0, "resets_at": time.time() + 3600}},
                    captured_at=time.time() - 600)
        write_cswap(guard, "1", {"1": cswap_row(5.0, 64.0), "2": cswap_row(96.0, 40.0)},
                    last_switch_at=time.time() - 300)
        assert run(WATCHER, "", guard, "--foreground").returncode == 0
        assert [c["argv"][:2] for c in wait_calls(calls_log)] == [["--resume", "sess-sb"]]


class TestProbeRecordsTheCswapAccount:
    def _probe(self, tmp_path, active):
        bin_path, _ = make_fake_claude(tmp_path, FAKE_CLAUDE_STREAM_SRC)
        guard = tmp_path / "guard"
        guard.mkdir()
        (guard / "config.json").write_text(json.dumps({"claude_bin": str(bin_path)}))
        write_cswap(guard, active, {"1": cswap_row(5.0, 64.0), "2": cswap_row(50.0, 40.0)})
        return guard

    def test_probe_stamps_the_active_cswap_account(self, tmp_path):
        guard = self._probe(tmp_path, "1")
        assert run(PROBE, "", guard).returncode == 0
        assert json.loads((guard / "state.json").read_text())["cswap_account"] == "1"

    def test_probe_does_not_merge_windows_left_by_another_account(self, tmp_path):
        guard = self._probe(tmp_path, "1")
        (guard / "state.json").write_text(json.dumps({"captured_at": time.time() - 60, "cswap_account": "2",
                                                      "windows": {"seven_day_opus": {"used_percentage": 99.0}}}))
        assert run(PROBE, "", guard).returncode == 0
        assert sorted(json.loads((guard / "state.json").read_text())["windows"]) == ["five_hour", "seven_day"]

    def test_probe_still_merges_windows_of_the_same_account(self, tmp_path):
        guard = self._probe(tmp_path, "1")
        (guard / "state.json").write_text(json.dumps({"captured_at": time.time() - 60, "cswap_account": "1",
                                                      "windows": {"seven_day_opus": {"used_percentage": 12.0}}}))
        assert run(PROBE, "", guard).returncode == 0
        assert json.loads((guard / "state.json").read_text())["windows"]["seven_day_opus"]["used_percentage"] == 12.0


class TestCswapDefaults:
    def test_defaults(self, tmp_path):
        gc = guard_common(tmp_path / "guard")
        assert gc.DEFAULT_CONFIG["cswap_aware"] is True
        assert gc.DEFAULT_CONFIG["cswap_dir"] == "~/.claude-swap-backup"
        assert gc.DEFAULT_CONFIG["cswap_max_age_seconds"] == 900
