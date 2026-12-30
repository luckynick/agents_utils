"""idle_check.py: when the never-idle chain still breaks, the owner is told (a macOS
notification through osascript - faked here); it never starts, resumes or switches anything."""
from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path

from never_idle_lab import PACKAGE, quiet_session, run, session, write_config, NI

IDLE_CHECK = PACKAGE / "idle_check.py"


def fake_osascript(tmp_path: Path) -> tuple:
    d = tmp_path / "fake_osascript_bin"
    d.mkdir()
    log = d / "calls.jsonl"
    (d / "osascript").write_text("#!/usr/bin/env python3\nimport json, sys\n"
                                 f"open({str(log)!r}, 'a').write(json.dumps(sys.argv[1:]) + '\\n')\n")
    (d / "osascript").chmod(0o755)
    return {"PATH": f"{d}:{os.environ['PATH']}"}, log


def notifications(log: Path) -> list:
    return [json.loads(x) for x in log.read_text().splitlines()] if log.exists() else []


def registry(guard: Path, s: dict, pid: int, state: str = "watching", heartbeat_age: float = 5.0) -> None:
    (guard / "sentinels").mkdir(parents=True, exist_ok=True)
    (guard / "sentinels" / f"{s['session_id']}.json").write_text(json.dumps(
        {"pid": pid, "session_id": s["session_id"], "session_dir": s["session_dir"], "state": state,
         "heartbeat_at": time.time() - heartbeat_age, "started_at": time.time() - 600}))


def test_dead_sentinel_with_a_run_in_flight_is_reported(tmp_path):
    guard = tmp_path / "guard"
    write_config(guard, NI)
    s = session(tmp_path)
    registry(guard, s, pid=999999)
    env, log = fake_osascript(tmp_path)
    proc = run(IDLE_CHECK, "", guard, extra_env=env)
    assert proc.returncode == 1
    assert [s["session_id"] in " ".join(call) for call in notifications(log)] == [True]


def test_a_problem_is_reported_once(tmp_path):
    guard = tmp_path / "guard"
    write_config(guard, NI)
    s = session(tmp_path)
    registry(guard, s, pid=999999)
    env, log = fake_osascript(tmp_path)
    run(IDLE_CHECK, "", guard, extra_env=env)
    run(IDLE_CHECK, "", guard, extra_env=env)
    assert len(notifications(log)) == 1


def test_a_live_sentinel_is_quiet(tmp_path):
    guard = tmp_path / "guard"
    write_config(guard, NI)
    s = session(tmp_path)
    alive = subprocess.Popen(["sleep", "30"])
    registry(guard, s, pid=alive.pid)
    env, log = fake_osascript(tmp_path)
    proc = run(IDLE_CHECK, "", guard, extra_env=env)
    alive.kill()
    assert (proc.returncode, notifications(log)) == (0, [])


def test_a_long_wait_for_room_is_reported(tmp_path):
    guard = tmp_path / "guard"
    write_config(guard, NI)
    s = quiet_session(tmp_path)
    alive = subprocess.Popen(["sleep", "30"])
    registry(guard, s, pid=alive.pid, state="waiting")
    entry = json.loads((guard / "sentinels" / f"{s['session_id']}.json").read_text())
    entry["started_at"] = time.time() - 7 * 3600
    entry["waiting_since"] = time.time() - 7 * 3600
    (guard / "sentinels" / f"{s['session_id']}.json").write_text(json.dumps(entry))
    env, log = fake_osascript(tmp_path)
    run(IDLE_CHECK, "", guard, extra_env=env)
    alive.kill()
    assert len(notifications(log)) == 1
