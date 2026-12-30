#!/usr/bin/env python3
"""claude-usage-guard: statusline wrapper.

Configured as the Claude Code `statusLine` command. Claude Code pipes a
JSON payload on stdin that (for Pro/Max accounts, Claude Code >= 2.1.80)
includes `rate_limits` — the same 5h/7d utilization shown by /usage.
This is the ONLY place interactive Claude Code exposes those numbers, so
this wrapper persists them to a state file that gate.py (a PreToolUse
hook) reads to pause the agent loop at the configured threshold.

Stdout (first line) is rendered as the status line. If the user already
had a statusline command, set `chain_statusline` in config.json and its
output is shown with the usage summary appended.
"""
from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from guard_common import (  # noqa: E402
    OFF_FILE,
    PAUSE_FILE,
    extract_windows,
    guard_dir,
    load_config,
    overloaded_windows,
    write_state_atomic,
)

_SHORT = {"five_hour": "5h", "seven_day": "7d", "seven_day_opus": "7d-opus"}


def build_status_text(payload: dict, windows: dict, cfg: dict, paused: bool) -> str:
    parts = []
    model = payload.get("model")
    if isinstance(model, dict):
        model = model.get("display_name") or model.get("id")
    if isinstance(model, str) and model:
        parts.append(model)
    ctx = payload.get("context_window")
    if isinstance(ctx, dict):
        used, total = ctx.get("used"), ctx.get("total")
        if isinstance(used, (int, float)) and isinstance(total, (int, float)) and total:
            parts.append(f"ctx {100 * used / total:.0f}%")
    if windows:
        usage = " ".join(
            f"{_SHORT.get(name, name)} {info['used_percentage']:.0f}%"
            for name, info in sorted(windows.items())
        )
        parts.append(usage)
    else:
        parts.append("usage n/a")
    if paused:
        parts.append("PAUSED ⛔")
    return " | ".join(parts)


def main() -> int:
    raw = sys.stdin.read()
    try:
        payload = json.loads(raw)
    except ValueError:
        payload = {}

    # Debug drop: always record the last raw invocation so "statusline never
    # runs" vs "runs but payload has no rate_limits" is diagnosable at a
    # glance (cat statusline_last.json).
    try:
        d = guard_dir()
        d.mkdir(parents=True, exist_ok=True)
        (d / "statusline_last.json").write_text(
            json.dumps({"invoked_at": time.time(), "payload": payload}, indent=2)
        )
    except OSError:
        pass

    cfg = load_config()
    windows = extract_windows(payload.get("rate_limits"))

    now = time.time()
    if windows:
        state = {
            "captured_at": now,
            "session_id": payload.get("session_id"),
            "windows": windows,
        }
        try:
            write_state_atomic(state)
        except OSError as exc:
            print(f"usage-guard: state write failed: {exc}", file=sys.stderr)
    else:
        state = {"captured_at": now, "windows": windows}

    d = guard_dir()
    paused = bool(
        (d / PAUSE_FILE).exists()
        or (not (d / OFF_FILE).exists() and overloaded_windows(state, cfg, now))
    )

    text = build_status_text(payload, windows, cfg, paused)

    chain = cfg.get("chain_statusline")
    if chain:
        try:
            proc = subprocess.run(
                chain, shell=True, input=raw, capture_output=True, text=True, timeout=5
            )
            chained = proc.stdout.strip().splitlines()
            if chained:
                text = f"{chained[0]} | {text}"
        except (OSError, subprocess.TimeoutExpired) as exc:
            print(f"usage-guard: chained statusline failed: {exc}", file=sys.stderr)

    print(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
