"""Builders for the never-idle fix-round-3 tests (verification round 2; not a test module).

Shapes from the round-2 refuter's and verifier's scratch tests (run records
20261011_never_idle scratch/refute/test_refute_r2.py, verify_r2_replay/test_verify_r2_probes.py).
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

from never_idle_lab import FABLE, assistant_entry, limit_entry
from never_idle_r1_lab import agent_entries, iso, write_jsonl


def working_fable_run(s: dict, run_id: str, deaths_at: list, org: str | None = "org-1", pad_bytes: int = 70000) -> dict:
    """A failed run whose Fable agents worked - their credential_org attachment (None: an older CLI that
    wrote none) at the head of a transcript longer than a 64 KB tail, the real shape - and then died on
    the weekly Fable allowance (model_requires_usage_credits). The record is written last."""
    sdir = Path(s["session_dir"])
    rdir = sdir / "subagents" / "workflows" / run_id
    rdir.mkdir(parents=True, exist_ok=True)
    now = time.time()
    journal = [{"type": "launched"}]
    for i, at in enumerate(deaths_at):
        aid = f"g{i}"
        t0 = now - 900 + 10 * i
        head = agent_entries(t0, FABLE, (), True, org)
        big = {"type": "user", "timestamp": iso(t0 + 2), "message": {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": f"toolu_{aid}", "content": "x" * pad_bytes}]}}
        work = [assistant_entry(FABLE, t0 + 3 + k) for k in range(3)]
        write_jsonl(rdir / f"agent-{aid}.jsonl", head + [big] + work + [limit_entry(at, "model_requires_usage_credits")])
        journal.append({"type": "started", "key": f"v2:{run_id}:{aid}", "agentId": aid, "label": aid, "phase": "P"})
    for i in range(len(deaths_at)):
        journal.append({"type": "failed", "key": f"v2:{run_id}:g{i}", "agentId": f"g{i}"})
    write_jsonl(rdir / "journal.jsonl", journal)
    scripts = sdir / "workflows" / "scripts"
    scripts.mkdir(parents=True, exist_ok=True)
    script = scripts / f"flow-{run_id}.js"
    script.write_text("export const meta = {name: 'flow'}\n")
    record = sdir / "workflows" / f"{run_id}.json"
    record.write_text(json.dumps({"runId": run_id, "status": "failed", "startTime": (now - 900) * 1000,
                                  "scriptPath": str(script), "error": "You've hit your monthly spend limit"}))
    return {"run_id": run_id, "script_path": str(script)}


def resumed_fan_out(s: dict, run_id: str, n: int) -> None:
    """The resumed incarnation of run_id: n Fable agents started together (an unbatched phase), each with
    one tool call, written after the run's old record."""
    rdir = Path(s["session_dir"]) / "subagents" / "workflows" / run_id
    t0 = time.time() + 5.0
    lines = []
    for i in range(n):
        path = rdir / f"agent-n{i}.jsonl"
        write_jsonl(path, agent_entries(t0, FABLE, [f"toolu_n{i}"]))
        os.utime(path, (t0, t0))
        lines.append({"type": "started", "key": f"v2:{run_id}:new{i}", "agentId": f"n{i}", "label": f"gen n{i}",
                      "phase": "P"})
    with open(rdir / "journal.jsonl", "a") as f:
        for line in lines:
            f.write(json.dumps(line) + "\n")
    os.utime(rdir / "journal.jsonl", (t0, t0))
