"""never_idle_drill.py: the drill the parent runs passes on the code under test, and its
--real-check cannot switch an account (critic must-fix 10): it runs with guard_switch off and
a fake cswap, and fails if any `cswap switch` was invoked. Here the "real" state is a fixture
(cswap files, a run copied from a session dir, a fake claude), so no real account is used."""
from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path

from never_idle_lab import (
    DRILL,
    GATE,
    OPUS,
    agent_transcript,
    cswap_row,
    limit_entry,
    make_probe_claude,
    session,
    write_cswap,
    write_run_record,
)

HOUR = 3600.0


def drill(*args: str, timeout: float = 300):
    return subprocess.run([sys.executable, str(DRILL), *args], capture_output=True, text=True, timeout=timeout)


def test_every_scenario_passes_on_the_gate_under_test(tmp_path):
    proc = drill("--scratch", str(tmp_path / "drill"), "--gate", str(GATE))
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert proc.stdout.count("PASS") == 12 and "FAIL" not in proc.stdout


def real_fixture(tmp_path: Path, a1_five: float, probe_fails: bool) -> list:
    """A stand-in for the owner's real state: cswap files (account 1 active), a session with a
    failed run whose agent died on the five-hour limit, and a fake claude for the one probe
    (which, like the real CLI on an exhausted account, yields no usage reading at 100%)."""
    fake_home = tmp_path / "real"
    write_cswap(fake_home, "1", {"1": cswap_row(a1_five, 30.0), "2": cswap_row(5.0, 20.0)},
                settings={"threshold": 97.0})
    s = session(fake_home, live=False)
    agent_transcript(s["run_dir"] / "agent-a0.jsonl", time.time() - 7200, OPUS, ["t0"],
                     tail=(limit_entry(time.time() - 7000, resets_at=time.time() + HOUR),))
    write_run_record(Path(s["session_dir"]), s["run_id"], "failed")
    claude, _ = make_probe_claude(tmp_path, five=a1_five, seven=30.0, fail=probe_fails)
    return ["--real-cswap-dir", str(fake_home / "cswap"), "--real-claude-bin", str(claude),
            "--real-session-dir", s["session_dir"], "--real-run-id", s["run_id"], "--real-wait", "6"]


def test_real_check_wakes_with_one_probe_and_switches_nothing(tmp_path):
    proc = drill("--scratch", str(tmp_path / "drill"), "--gate", str(GATE), "--only-real-check",
                 *real_fixture(tmp_path, a1_five=10.0, probe_fails=False))
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "woke with one real probe" in proc.stdout and "switch invocations: 0" in proc.stdout


def test_real_check_with_room_only_elsewhere_still_switches_nothing(tmp_path):
    proc = drill("--scratch", str(tmp_path / "drill"), "--gate", str(GATE), "--only-real-check",
                 *real_fixture(tmp_path, a1_five=100.0, probe_fails=True))
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "SKIPPED" in proc.stdout and "switch invocations: 0" in proc.stdout
