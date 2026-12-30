"""Builders for the never-idle rework tests (round 1 of verification; not a test module).

Sessions with several workflow runs in Claude Code 2.1.292's shapes: journals with cache
keys, agent transcripts that start with the `model` attachment (written before the agent's
first turn - so an agent that died on a limit before any real turn still names its model),
run records with a scriptPath, and the parent transcript. Fakes stay at the boundaries
(cswap's and claude's CLIs, through never_idle_lab).
"""
from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path

from never_idle_lab import (  # noqa: F401 - re-exported
    FABLE,
    NI,
    OPUS,
    append_entries,
    assistant_entry,
    cswap_row,
    iso,
    limit_entry,
    make_fake_cswap,
    make_probe_claude,
    org_entry,
    write_config,
    write_cswap,
)

HOUR = 3600.0
WF_SCRIPT_PINNING_FABLE = ("export const meta = {name: 'x', phases: [{title: 'Build'}, {title: 'Critic', "
                           "model: 'fable'}]}\nawait agent('critic', {model: 'fable'})\n")


def model_attachment(model: str, t: float) -> dict:
    return {"type": "attachment", "timestamp": iso(t),
            "attachment": {"type": "model", "identity": {"modelId": model, "marketingName": "x"}}}


def agent_entries(started_at: float, model: str, tool_use_ids=(), real_turn: bool = True, org: str | None = None,
                  died: str | None = None, died_at: float | None = None) -> list:
    """An agent transcript: prompt, the model attachment, (credential_org), a real turn per tool
    call (or none: died before its first turn), then optionally the limit death."""
    out = [{"type": "user", "timestamp": iso(started_at), "message": {"role": "user", "content": "task"}},
           model_attachment(model, started_at + 0.1)]
    if org:
        out.append(org_entry(org, started_at + 0.2))
    if real_turn:
        out.append(assistant_entry(model, started_at + 1))
        for i, tid in enumerate(tool_use_ids):
            e = assistant_entry(model, started_at + 2 + i)
            e["message"]["content"] = [{"type": "tool_use", "id": tid, "name": "Bash", "input": {"command": "ls"}}]
            out.append(e)
    if died:
        out.append(limit_entry(died_at if died_at is not None else started_at + 5, api_error=died,
                               resets_at=time.time() + 2 * HOUR))
    return out


def write_jsonl(path: Path, entries: list) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(e) + "\n" for e in entries))


def new_session(tmp_path: Path, session_id: str = "sess-r", parent_model: str = OPUS) -> dict:
    proj = tmp_path / "projects" / "-rework"
    proj.mkdir(parents=True, exist_ok=True)
    main = proj / f"{session_id}.jsonl"
    append_entries(main, {"type": "user", "timestamp": iso(time.time() - 120)},
                   assistant_entry(parent_model, time.time() - 60))
    sdir = proj / session_id
    sdir.mkdir(exist_ok=True)
    return {"session_id": session_id, "main_transcript": str(main), "session_dir": str(sdir)}


def add_run(s: dict, run_id: str, agents: list, status: str | None = "failed", script: str = "",
            started_ago: float = 900.0) -> dict:
    """A workflow run of session s. agents: dicts with keys
      id, model, done (a result line: cached), died (an apiError or None), real_turn (default True),
      started_ago (default started_ago - 10 * index), org, tool_use_ids.
    The record (status) is written last, so a terminal record is newer than every file of the run;
    a sentinel started after this call sees it as an end from before its arm."""
    sdir = Path(s["session_dir"])
    rdir = sdir / "subagents" / "workflows" / run_id
    rdir.mkdir(parents=True, exist_ok=True)
    now = time.time()
    journal = [{"type": "launched"}]
    for i, a in enumerate(agents):
        t0 = now - float(a.get("started_ago", started_ago - 10 * i))
        write_jsonl(rdir / f"agent-{a['id']}.jsonl",
                    agent_entries(t0, a["model"], a.get("tool_use_ids", ()), a.get("real_turn", True), a.get("org"),
                                  a.get("died"), a.get("died_at")))
        journal.append({"type": "started", "key": f"v2:{run_id}:{a['id']}", "agentId": a["id"],
                        "label": a["id"], "phase": "P"})
    for a in agents:
        if a.get("done"):
            journal.append({"type": "result", "key": f"v2:{run_id}:{a['id']}", "agentId": a["id"],
                            "result": {"ok": True}})
        elif a.get("died"):
            journal.append({"type": "failed", "key": f"v2:{run_id}:{a['id']}", "agentId": a["id"]})
    write_jsonl(rdir / "journal.jsonl", journal)
    scripts = sdir / "workflows" / "scripts"
    scripts.mkdir(parents=True, exist_ok=True)
    script_path = scripts / f"flow-{run_id}.js"
    script_path.write_text(script or "export const meta = {name: 'flow'}\n")
    record = None
    if status is not None:
        record = sdir / "workflows" / f"{run_id}.json"
        record.write_text(json.dumps({"runId": run_id, "status": status, "startTime": (now - started_ago) * 1000,
                                      "scriptPath": str(script_path), "error": "You've hit your session limit"}))
    return {"run_id": run_id, "run_dir": rdir, "record": record, "script_path": str(script_path)}


def guard_dir(tmp_path: Path, five: float = 10.0, seven: float = 30.0, rows: dict | None = None,
              active: str = "1", settings: dict | None = None, cfg_extra: dict | None = None,
              probe_five: float = 5.0, last_switch_at: float | None = None) -> Path:
    """A scratch guard dir: the probe snapshot of the active account, cswap's files (when rows),
    a fake cswap and a fake claude probe."""
    guard = tmp_path / "guard"
    cswap_bin, _ = make_fake_cswap(tmp_path, guard / "cswap")
    probe_bin, _ = make_probe_claude(tmp_path, five=probe_five, seven=seven)
    write_config(guard, dict(NI, cswap_bin=str(cswap_bin), claude_bin=str(probe_bin), **(cfg_extra or {})))
    snapshot(guard, five, seven, account=active)
    if rows is not None:
        write_cswap(guard, active, rows, settings=settings if settings is not None else {"threshold": 97.0},
                    last_switch_at=last_switch_at)
    return guard


def snapshot(guard: Path, five: float, seven: float = 30.0, account: str = "1") -> None:
    guard.mkdir(parents=True, exist_ok=True)
    (guard / "state.json").write_text(json.dumps({
        "captured_at": time.time(), "source": "probe", "cswap_account": account,
        "windows": {"five_hour": {"used_percentage": five, "resets_at": time.time() + 3 * HOUR},
                    "seven_day": {"used_percentage": seven, "resets_at": time.time() + 4 * 24 * HOUR}}}))


def fake_live_sentinel(guard: Path, s: dict) -> subprocess.Popen:
    """A registry entry for session s whose pid is a live process with a fresh heartbeat (the
    gate's view of an armed sentinel), without a real sentinel that could wake meanwhile."""
    proc = subprocess.Popen(["sleep", "120"])
    (guard / "sentinels").mkdir(parents=True, exist_ok=True)
    (guard / "sentinels" / f"{s['session_id']}.json").write_text(json.dumps(
        {"pid": proc.pid, "session_id": s["session_id"], "session_dir": s["session_dir"], "state": "watching",
         "heartbeat_at": time.time() + 600, "started_at": time.time() - 60}))
    return proc


def tool_result(tool_use_id: str, t: float, is_error: bool, text: str) -> dict:
    """The parent's tool_result entry for a tool call (a user entry, as the CLI writes it)."""
    return {"type": "user", "timestamp": iso(t), "message": {"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": tool_use_id, "is_error": is_error, "content": text}]}}


def rows_at(a1: tuple, a2: tuple, a1_fable: float | None = None, a2_fable: float | None = None,
            fable_reset_in: float = 38 * HOUR, age: float = 30.0, a1_five_reset_in: float = 3 * HOUR,
            a2_five_reset_in: float = 3 * HOUR) -> dict:
    """cswap rows for two accounts: (five, seven) each, an optional Fable weekly per account."""
    def row(five_seven, fable, five_reset_in, org):
        r = cswap_row(five_seven[0], five_seven[1], age=age, five_reset_in=five_reset_in,
                      seven_reset_in=fable_reset_in, scoped=[("Fable", fable)] if fable is not None else (),
                      organizationUuid=org)
        return r
    return {"1": row(a1, a1_fable, a1_five_reset_in, "org-1"), "2": row(a2, a2_fable, a2_five_reset_in, "org-2")}
