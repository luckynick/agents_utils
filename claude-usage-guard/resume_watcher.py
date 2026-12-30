#!/usr/bin/env python3
"""claude-usage-guard: auto-resume watcher.

A tiny detached process (not an agent — costs zero tokens) started by
gate.py when it pauses a session. It waits until the rate-limit window
has passed — either the recorded `resets_at` (+ configurable buffer) or
a fresh statusline snapshot showing utilization back under threshold,
whichever comes first — then resumes every recorded paused session:

    claude --resume <session_id> -p "<resume_prompt>"

(when the pause interrupted workflow runs, the prompt also names them and
says to continue with resumeFromRunId rather than relaunching), run in
the session's original cwd with its original permission mode.
The resumed run continues the conversation headlessly; its output is
appended to ~/.claude/usage-guard/watcher.log.

A session is never forked when it scheduled its own wake-up, had workflow runs in
flight, or ever armed a usage-guard sentinel (run_sentinel.py wakes it in place; a
headless fork would run in parallel with it) - sentinels.watcher_skip_reason, the same
rules the gate uses before it promises a fork.

Single-instance via watcher.pid. A manual `pause` file means "paused
until further notice", so the watcher exits without resuming; an `off`
file disables the guard, so the watcher resumes immediately.

Usage: resume_watcher.py [--foreground]
  Without --foreground the process daemonizes (detaches from the
  spawning hook) and logs to watcher.log.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from guard_common import (  # noqa: E402
    DEFAULT_CONFIG,
    OFF_FILE,
    PAUSE_FILE,
    WATCHER_LOG_FILE,
    WATCHER_PID_FILE,
    build_resume_prompt,
    guard_dir,
    load_config,
    load_paused_sessions,
    load_state,
    overloaded_windows,
    save_paused_sessions,
    watcher_alive,
)
import cswap_accounts  # noqa: E402
from sentinels import watcher_skip_reason  # noqa: E402


def log(msg: str) -> None:
    stamp = time.strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{stamp}] {msg}", flush=True)


def resume_session(session_id: str, info: dict, cfg: dict) -> bool:
    """Spawn `claude --resume <id> -p <prompt>` for one paused session."""
    cmd = [cfg.get("claude_bin", "claude"), "--resume", session_id, "-p",
           build_resume_prompt(cfg, info)]
    mode = info.get("permission_mode")
    if mode and mode not in ("default", "plan"):
        cmd += ["--permission-mode", mode]
    cmd += list(cfg.get("resume_extra_args", []))
    cwd = info.get("cwd") or os.getcwd()
    if not Path(cwd).is_dir():
        cwd = os.getcwd()
    log(f"resuming session {session_id} in {cwd}: {' '.join(cmd)}")
    try:
        logf = open(guard_dir() / WATCHER_LOG_FILE, "a")
        proc = subprocess.Popen(
            cmd, cwd=cwd, stdin=subprocess.DEVNULL, stdout=logf, stderr=logf,
            start_new_session=True,
        )
        log(f"resume spawned for {session_id} (pid {proc.pid})")
        return True
    except OSError as exc:
        log(f"resume FAILED for {session_id}: {exc}")
        return False


def window_still_over(cfg: dict, sessions: dict) -> tuple[bool, float]:
    """Return (still_over, seconds_to_wait_before_next_check).

    With two accounts under `cswap auto` the question is whether the GATE
    would let the session work now, not whether the old account has reset:
    a snapshot that predates cswap's last switch is judged on cswap's reading
    of the account active now, and an over-the-line account below the hard
    ceiling does not keep sessions waiting while another account has room
    (the gate allows calls then, and cswap switches within its interval).
    Waiting for the old account's reset instead is what left a session idle
    for 15 hours on 2026-09-24."""
    now = time.time()
    poll = float(cfg.get("watcher_poll_seconds", 30))
    buffer = float(cfg.get("resume_delay_seconds", 30))

    state = load_state()
    view = None
    try:
        view = cswap_accounts.load_view(cfg, now)
    except Exception as exc:  # noqa: BLE001 - cswap awareness never blocks
        log(f"cswap read failed: {exc}")
    eval_state = state
    if view is not None and view.superseded(state):
        eval_state = view.active_state(now) or state
    over = overloaded_windows(eval_state, cfg, now)
    if over and view is not None:
        try:
            hard_pct = float(cfg.get("hard_ceiling", DEFAULT_CONFIG["hard_ceiling"])) * 100.0
        except (TypeError, ValueError):
            hard_pct = float(DEFAULT_CONFIG["hard_ceiling"]) * 100.0
        standby = view.standby(now) if not any(p >= hard_pct for _, p, _ in over) else None
        if standby is not None:
            log(f"cswap standby account {standby.number} ({standby.readings()}) has room while account "
                f"{view.active} is over the line; the gate lets calls through, so not waiting for its reset")
            return False, 0.0

    # Earliest reset among live utilization data and recorded sessions.
    resets = [r for _, _, r in over if r is not None]
    resets += [
        s["resets_at"] for s in sessions.values()
        if isinstance(s.get("resets_at"), (int, float))
    ]

    if over:
        wait = poll
        if resets:
            wait = min(max(min(resets) + buffer - now, 1.0), poll)
        return True, wait

    # No live over-threshold data. If the recorded reset time hasn't
    # passed yet and we have no fresh snapshot proving recovery, keep
    # waiting until resets_at + buffer.
    if state is None and resets:
        earliest = min(resets)
        if now < earliest + buffer:
            return True, min(max(earliest + buffer - now, 1.0), poll)
    return False, 0.0


def run(cfg: dict) -> int:
    d = guard_dir()
    pid_path = d / WATCHER_PID_FILE
    if watcher_alive():
        log("another watcher is already running; exiting")
        return 0
    d.mkdir(parents=True, exist_ok=True)
    pid_path.write_text(str(os.getpid()))
    log(f"watcher started (pid {os.getpid()})")

    try:
        while True:
            cfg = load_config()  # pick up config edits while waiting
            sessions = load_paused_sessions()
            if not sessions:
                log("no paused sessions; exiting")
                return 0
            if (d / PAUSE_FILE).exists():
                log("manual pause file present — not auto-resuming; exiting")
                return 0
            if (d / OFF_FILE).exists():
                log("guard disabled (off file) — resuming immediately")
                still_over = False
            else:
                still_over, wait = window_still_over(cfg, sessions)
            if still_over:
                time.sleep(wait)
                continue

            remaining = {}
            for sid, info in sessions.items():
                # One rule set with the gate's promise (sentinels.watcher_skip_reason):
                # a session with a usage-guard sentinel, a self-scheduled wake-up or
                # workflow runs is never forked.
                skip = watcher_skip_reason(sid, info, cfg)
                if skip:
                    log(f"not forking session {sid}: {skip}")
                    continue
                if not resume_session(sid, info, cfg):
                    remaining[sid] = info
            save_paused_sessions(remaining)
            if remaining:
                log(f"{len(remaining)} resume(s) failed; will not retry")
            log("done")
            return 0
    finally:
        try:
            if pid_path.read_text().strip() == str(os.getpid()):
                pid_path.unlink()
        except OSError:
            pass


def daemonize() -> None:
    """Detach: fork twice, redirect stdio to the watcher log."""
    if os.fork() > 0:
        os._exit(0)
    os.setsid()
    if os.fork() > 0:
        os._exit(0)
    d = guard_dir()
    d.mkdir(parents=True, exist_ok=True)
    logf = open(d / WATCHER_LOG_FILE, "a")
    os.dup2(logf.fileno(), sys.stdout.fileno())
    os.dup2(logf.fileno(), sys.stderr.fileno())
    devnull = open(os.devnull)
    os.dup2(devnull.fileno(), sys.stdin.fileno())


def main() -> int:
    foreground = "--foreground" in sys.argv[1:]
    if not foreground:
        daemonize()
    return run(load_config())


if __name__ == "__main__":
    sys.exit(main())
