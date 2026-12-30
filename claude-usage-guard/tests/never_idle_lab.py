"""Shared builders for the never-idle tests (not a test module).

Everything runs the real entrypoints as subprocesses against a scratch guard dir
(CLAUDE_USAGE_GUARD_DIR) and a scratch cswap dir (CLAUDE_USAGE_GUARD_CSWAP_DIR, cswap's
state files in their real shape). The only fakes are at the system boundaries: the
`cswap` CLI (records argv, rewrites sequence.json on `switch N --json`, can undo a
switch like a fighting daemon), the `claude` CLI (the probe's stream-json output) and
`ps`/`pgrep` for the installer.

The gate and the watcher under test are the scratch working copies while the build is
in progress (run records 20261011_never_idle scratch, an overlay whose
other modules are symlinks to this package) and this package's own files once
install_never_idle.py --swap has moved them in.
"""
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from test_guard import (  # noqa: F401 - re-exported for the never-idle test modules
    FAKE_CLAUDE_STREAM_SRC,
    TID,
    cswap_row,
    gate_decision,
    iso,
    make_fake_claude,
    make_session,
    read_calls,
    write_agent_transcript,
    write_cswap,
    write_run_record,
    write_state,
)

PACKAGE = Path(__file__).resolve().parent.parent
REPO = PACKAGE.parent
SCRATCH = PACKAGE / "scratch"
UNDER_TEST = SCRATCH if (SCRATCH / "gate.py").is_file() else PACKAGE
GATE = UNDER_TEST / "gate.py"
WATCHER = UNDER_TEST / "resume_watcher.py"
SENTINEL = PACKAGE / "run_sentinel.py"
ROOM = PACKAGE / "room.py"
SWITCH = PACKAGE / "guard_switch.py"
INSTALL = PACKAGE / "install_never_idle.py"
DRILL = PACKAGE / "never_idle_drill.py"

DESCRIPTION = "usage-guard sentinel: when it completes, Read its output file and do what it says"
FABLE = "claude-fable-5-1"
OPUS = "claude-opus-5-5"

# A never-idle guard config for tests: the live config's lines (~/.claude/usage-guard/config.json:
# workflow_threshold 0.88, lead 120 s), fast polls, no detached watcher, no probe spawns.
NI = {
    "never_idle": True,
    "workflow_threshold": 0.88,
    "workflow_pause_lead_seconds": 120,
    "auto_resume": False,
    "attribution_retries": 0,
    "workflow_probe_stale_seconds": 0,
    "sentinel_poll_seconds": 1,
    "sentinel_pickup_seconds": 1,
    "sentinel_probe_backoff_seconds": 2,
    "sentinel_arm_grace_seconds": 0.2,
    "sentinel_quiet_seconds": 1,
    "sentinel_arm_hold_seconds": 0,       # its own test (test_never_idle_r1_sentinel.py) sets it
    "sentinel_backstop": False,           # its own tests (test_never_idle_r1_backstop.py) turn it on
    "guard_switch_cooldown_seconds": 180,
    "guard_switch_fight_seconds": 4,
    "guard_switch_fight_hold_seconds": 1800,
}
LEGACY = {"auto_resume": False, "attribution_retries": 0, "workflow_probe_stale_seconds": 0}
# The replays of 2026-10-11 pin mechanisms of a guard with no weekly reserve (the Fable-scope switch onto an
# account at 83 % weekly, the 80-88 % one-batch band); the owner's 75 % reserve (2026-10-19) closes that band
# for autonomous work and has its own tests (TestWeeklyReserve*), so those replays run with it off.
NO_RESERVE = {"weekly_reserve": 0}


def env_for(guard: Path, extra: dict | None = None) -> dict:
    env = dict(os.environ, CLAUDE_USAGE_GUARD_DIR=str(guard), CLAUDE_USAGE_GUARD_CSWAP_DIR=str(guard / "cswap"))
    env.update(extra or {})
    return env


def run(script: Path, stdin: str, guard: Path, *args: str, timeout: float = 30, extra_env: dict | None = None):
    return subprocess.run([sys.executable, str(script), *args], input=stdin, capture_output=True, text=True,
                          env=env_for(guard, extra_env), timeout=timeout)


def write_config(guard: Path, cfg: dict) -> None:
    guard.mkdir(parents=True, exist_ok=True)
    (guard / "config.json").write_text(json.dumps(cfg))


# --- fake system boundaries ---------------------------------------------------

FAKE_CSWAP_SRC = '''#!/usr/bin/env python3
import json, pathlib, subprocess, sys, time
HERE = pathlib.Path(__file__).resolve().parent
CSWAP_DIR = pathlib.Path(%(cswap_dir)r)
with open(HERE / "cswap_calls.jsonl", "a") as f:
    f.write(json.dumps({"argv": sys.argv[1:], "t": time.time()}) + "\\n")
control_path = HERE / "fake_cswap_control.json"
control = json.loads(control_path.read_text()) if control_path.exists() else {}
args = sys.argv[1:]
if args[:1] == ["switch"] and len(args) > 1 and args[1].isdigit():
    if control.get("fail") or str(control.get("fail_to")) == args[1]:
        print(json.dumps({"schemaVersion": 1, "error": {"code": "lock-timeout", "message": "simulated"}}))
        sys.exit(1)
    seq_path = CSWAP_DIR / "sequence.json"
    seq = json.loads(seq_path.read_text())
    old = seq.get("activeAccountNumber")
    seq["activeAccountNumber"] = int(args[1])
    seq_path.write_text(json.dumps(seq))
    moved = str(old) != args[1]
    print(json.dumps({"schemaVersion": 1, "switched": moved,
                      "from": {"number": old, "email": "from@example.com"},
                      "to": {"number": int(args[1]), "email": "to@example.com"},
                      "strategy": "direct", "reason": "switched" if moved else "already-active",
                      "message": "x", "warnings": []}))
    undo = control.get("undo_after")
    if undo is not None and moved:
        code = ("import json, pathlib, sys, time; time.sleep(float(sys.argv[1])); p = pathlib.Path(sys.argv[2]); "
                "s = json.loads(p.read_text()); s['activeAccountNumber'] = int(sys.argv[3]); p.write_text(json.dumps(s))")
        subprocess.Popen([sys.executable, "-c", code, str(undo), str(seq_path), str(old)], start_new_session=True,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
sys.exit(0)
'''


def make_fake_cswap(tmp_path: Path, cswap_dir: Path, control: dict | None = None) -> tuple[Path, Path]:
    """An executable fake `cswap` bound to cswap_dir. Returns (bin, calls log)."""
    d = tmp_path / "fake_cswap_bin"
    d.mkdir(exist_ok=True)
    bin_path = d / "cswap"
    bin_path.write_text(FAKE_CSWAP_SRC % {"cswap_dir": str(cswap_dir)})
    bin_path.chmod(0o755)
    if control is not None:
        (d / "fake_cswap_control.json").write_text(json.dumps(control))
    return bin_path, d / "cswap_calls.jsonl"


def cswap_calls(log: Path) -> list[list[str]]:
    if not log.exists():
        return []
    return [json.loads(line)["argv"] for line in log.read_text().splitlines()]


FAKE_PROBE_SRC = '''#!/usr/bin/env python3
import json, os, pathlib, sys
HERE = pathlib.Path(__file__).resolve().parent
with open(HERE / "claude_calls.jsonl", "a") as f:
    f.write(json.dumps({"argv": sys.argv[1:], "cwd": os.getcwd()}) + "\\n")
if %(fail)r:
    print('{"type":"result","subtype":"error","is_error":true}')
    sys.exit(1)
print('{"type":"system","subtype":"init"}')
print(json.dumps({"type": "rate_limit_event", "rate_limit_info": {"status": "allowed", "unifiedWindows": {
    "five_hour": {"utilization": %(five)r, "resetsAt": %(five_reset)r},
    "seven_day": {"utilization": %(seven)r, "resetsAt": %(seven_reset)r}}}}))
print('{"type":"result","subtype":"success"}')
'''


def make_probe_claude(tmp_path: Path, five: float = 5.0, seven: float = 20.0, fail: bool = False,
                      name: str = "fake_probe_claude") -> tuple[Path, Path]:
    """A fake `claude` whose stream-json reports five_hour/seven_day at the given percentages."""
    d = tmp_path / name
    d.mkdir(exist_ok=True)
    bin_path = d / "claude"
    now = time.time()
    bin_path.write_text(FAKE_PROBE_SRC % {"fail": fail, "five": five / 100.0, "seven": seven / 100.0,
                                          "five_reset": now + 4 * 3600, "seven_reset": now + 5 * 86400})
    bin_path.chmod(0o755)
    return bin_path, d / "claude_calls.jsonl"


# --- transcripts in the real shape ----------------------------------------------

def assistant_entry(model: str, t: float, text: str = "ok") -> dict:
    return {"type": "assistant", "timestamp": iso(t), "isSidechain": False,
            "message": {"model": model, "role": "assistant", "type": "message",
                        "content": [{"type": "text", "text": text}]}}


def limit_entry(t: float, api_error: str = "usage_limit_reached", rate_limit_type: str = "five_hour",
                resets_at: float | None = None, disabled_reason: str = "org_level_disabled") -> dict:
    """An API limit death as the CLI writes it (2.1.292): a synthetic assistant entry."""
    text = {"usage_limit_reached": "You've hit your session limit",
            "model_requires_usage_credits": "You've hit your monthly spend limit. Switch to another model"}[api_error]
    entry = {"type": "assistant", "timestamp": iso(t), "isApiErrorMessage": True, "apiError": api_error,
             "error": "rate_limit", "apiErrorStatus": 429,
             "message": {"model": "<synthetic>", "role": "assistant", "type": "message",
                         "content": [{"type": "text", "text": text}]}}
    if api_error == "usage_limit_reached":
        entry["apiErrorParams"] = {"rate_limit_info": {
            "status": "rejected", "resetsAt": resets_at, "rateLimitType": rate_limit_type,
            "overageStatus": "rejected", "overageDisabledReason": disabled_reason, "isUsingOverage": False}}
    return entry


def org_entry(org: str, t: float) -> dict:
    return {"type": "attachment", "timestamp": iso(t), "attachment": {"type": "credential_org", "organizationUuid": org}}


def append_entries(path: Path, *entries: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a") as f:
        for e in entries:
            f.write(json.dumps(e) + "\n")


def agent_transcript(path: Path, started_at: float, model: str, tool_use_ids=(), tail: tuple = ()) -> None:
    """An agent transcript: the user prompt, one assistant turn on `model` per tool call, then `tail` entries."""
    lines = [{"type": "user", "timestamp": iso(started_at), "message": {"role": "user", "content": "task"}},
             assistant_entry(model, started_at + 1)]
    for i, tid in enumerate(tool_use_ids):
        e = assistant_entry(model, started_at + 2 + i)
        e["message"]["content"] = [{"type": "tool_use", "id": tid, "name": "Bash", "input": {"command": "ls"}}]
        lines.append(e)
    lines.extend(tail)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(x) + "\n" for x in lines))


def session(tmp_path: Path, parent_model: str = OPUS, **kw) -> dict:
    """make_session() plus a parent transcript whose last assistant turn ran on parent_model."""
    s = make_session(tmp_path, **kw)
    append_entries(Path(s["main_transcript"]), assistant_entry(parent_model, time.time() - 30))
    s["session_dir"] = str(Path(s["main_transcript"]).with_suffix(""))
    return s


def quiet_session(tmp_path: Path, session_id: str = "sess-q", parent_model: str = OPUS) -> dict:
    """A session with no subagents and no workflow runs."""
    proj = tmp_path / "projects" / "-quiet"
    proj.mkdir(parents=True, exist_ok=True)
    main = proj / f"{session_id}.jsonl"
    append_entries(main, {"type": "user", "timestamp": iso(time.time() - 60)}, assistant_entry(parent_model, time.time() - 30))
    return {"session_id": session_id, "main_transcript": str(main), "session_dir": str(proj / session_id)}


def payload(s: dict, tool_name: str, tool_input: dict | None = None, tool_use_id: str | None = None,
            agent_id: str | None = None) -> str:
    """A PreToolUse payload in the CLI's shape: a subagent's call carries agent_id and agent_type,
    the parent's carries neither (hook_payloads.jsonl, 2026-09-20); both carry the parent's
    transcript_path."""
    p = {"tool_name": tool_name, "tool_input": tool_input if tool_input is not None else {"command": "ls"},
         "session_id": s["session_id"], "cwd": "/", "transcript_path": s["main_transcript"]}
    if tool_use_id is not None:
        p["tool_use_id"] = tool_use_id
    if agent_id is not None:
        p["agent_id"] = agent_id
        p["agent_type"] = "general-purpose"
    return json.dumps(p)


def arm_command(s: dict, *flags: str) -> str:
    extra = (" " + " ".join(flags)) if flags else ""
    return (f"# usage-guard-sentinel\npython3 {SENTINEL} --session {s['session_id']} "
            f"--session-dir {s['session_dir']}{extra}")


def arm_payload(s: dict, *flags: str, background: bool = True, description: str = DESCRIPTION,
                command: str | None = None) -> str:
    tool_input = {"command": command if command is not None else arm_command(s, *flags),
                  "description": description, "run_in_background": background}
    return payload(s, "Bash", tool_input)


def decide(guard: Path, stdin: str) -> str | None:
    """The gate's decision for one payload: None = allowed, else the deny reason."""
    return gate_decision(run(GATE, stdin, guard))


# --- sentinel processes -----------------------------------------------------------

_SPAWNED: list = []


def start_sentinel(guard: Path, s: dict, *args: str, extra_env: dict | None = None) -> subprocess.Popen:
    """Start the real run_sentinel.py the way the Bash tool would (stdout is the output file)."""
    out = open(guard / f"sentinel-{len(_SPAWNED)}.out", "w")
    proc = subprocess.Popen([sys.executable, str(SENTINEL), "--session", s["session_id"],
                             "--session-dir", s["session_dir"], *args],
                            stdout=out, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                            env=env_for(guard, extra_env))
    proc.output_path = Path(out.name)
    _SPAWNED.append(proc)
    return proc


def output_of(proc) -> str:
    return proc.output_path.read_text()


def wait_for(predicate, timeout: float = 10.0, step: float = 0.1):
    deadline = time.time() + timeout
    value = predicate()
    while not value and time.time() < deadline:
        time.sleep(step)
        value = predicate()
    return value


def registry_entry(guard: Path, session_id: str) -> dict:
    p = guard / "sentinels" / f"{session_id}.json"
    return json.loads(p.read_text()) if p.exists() else {}


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


@pytest.fixture
def reap(tmp_path):
    """Stop every sentinel and switch helper a test started (and any pid a registry under
    its tmp_path names), so nothing outlives the test."""
    yield
    for proc in list(_SPAWNED):
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
        _SPAWNED.remove(proc)
    for entry in tmp_path.rglob("sentinels/*.json"):
        try:
            pid = int(json.loads(entry.read_text()).get("pid") or 0)
        except (ValueError, OSError):
            continue
        if pid > 1 and pid != os.getpid() and _pid_alive(pid):
            os.kill(pid, signal.SIGTERM)
    for state in tmp_path.rglob("switch_state.json"):
        try:
            pid = int(json.loads(state.read_text()).get("helper_pid") or 0)
        except (ValueError, OSError):
            continue
        if pid > 1 and _pid_alive(pid):
            os.kill(pid, signal.SIGTERM)
