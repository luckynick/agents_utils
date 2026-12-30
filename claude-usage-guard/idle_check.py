#!/usr/bin/env python3
"""claude-usage-guard: the outside check - when the never-idle chain still breaks, the owner
is told. It never starts, resumes, switches or kills anything.

Run every 5 minutes by launchd (install_never_idle.py --with-check writes the agent; the
parent loads it). For every sentinel registry entry it reports:

  * dead sentinel, work pending - the sentinel's process is gone or its heartbeat is stale
    while its session has a workflow run in flight: nothing will wake the session when that
    run ends (VS Code reloaded, the CLI crashed, the Mac slept through a kill);
  * dead sentinel, work left undone - the same dead sentinel, and since its last heartbeat a
    run of the session ended (its record was written) or the session's own turn died on a usage
    limit, and the session has had no working turn since (judged by the entries: the
    notification turn died, or none came within sentinel_completed_grace_seconds) - the
    2026-10-11 06:11 shape (verify round 1, refute F3: once the run ended, this check went quiet);
  * long wait - a sentinel has had a reason to wake but no room for more than
    idle_check_wait_hours (6): the weekly allowances may be spent; worth a look;
  * a wake-up that went nowhere - the sentinel exited (woke the session) more than 15 minutes
    ago, a run of that session is still not running again, and the session's transcript has
    no working assistant entry since the exit (an API-error entry is a dead turn, not
    activity): the wake-up turn died or never came (room evaporated between the probe and
    the turn, or the session process had not picked up a switch yet - the chain's residual);
  * a blind probe - a sentinel's probe worked (exit 0) but the parser found no rate-limit event in
    the CLI's output (probe_blind.json, cleared by the next readable probe): a CLI output change
    the probe's parser must follow (verification round 3, N3).

A macOS notification (osascript) per new problem, repeated every idle_check_repeat_hours (6);
with --healthcheck-url URL it also pings URL/fail when there is a problem and URL when there
is none (a dead-man's switch for this check itself, as the server keeper does).
Exit 0 nothing to report, 1 a problem was found.

Python 3.9: launchd runs /usr/bin/python3 3.9.6.
"""
from __future__ import annotations

import json
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import never_idle  # noqa: E402
import sentinels  # noqa: E402
import transcripts  # noqa: E402
from guard_common import RUN_FINISHED_STATUSES, guard_dir, live_workflow_runs, load_config  # noqa: E402

STATE_FILE = "idle_check_state.json"
WAIT_HOURS = 6.0
REPEAT_HOURS = 6.0
DEAD_WAKE_MINUTES = 15.0
BLIND_PROBE_HOURS = 24.0          # a blind probe last seen this long ago is no longer reported


def _ended_unseen(sdir: str, since: float, cfg: dict, now: float) -> tuple | None:
    """(run id, record time) of a run of the session whose record was written after `since` and
    after which the session has had no working turn: its notification turn died, or none came
    within sentinel_completed_grace_seconds. None when there is none."""
    parent = transcripts.parent_transcript(sdir)
    grace = never_idle.number(cfg, "sentinel_completed_grace_seconds")
    try:
        records = sorted((Path(sdir) / "workflows").glob("*.json"))
    except OSError:
        records = []
    for rec in records:
        try:
            mtime = rec.stat().st_mtime
            status = json.loads(rec.read_text()).get("status")
        except (OSError, ValueError, AttributeError):
            continue
        if status not in RUN_FINISHED_STATUSES or mtime <= since:
            continue
        fate = transcripts.turn_after(parent, mtime)
        if fate == "died" or (fate is None and now - mtime >= grace):
            return rec.stem, mtime
    return None


def _died_after(sdir: str, since: float) -> float | None:
    """When the session's own last turn died on a usage limit after `since`, else None."""
    entries = transcripts.read_tail(transcripts.parent_transcript(sdir), 65536)
    last = next((x for x in reversed(entries) if x.get("type") == "assistant"), None)
    t = transcripts.entry_time(last) if last else None
    return t if last is not None and transcripts.is_limit_error(last) and isinstance(t, float) and t > since else None


def problems(cfg: dict, now: float) -> list:
    out = []
    blind = sentinels.load_blind_probe()
    first = (blind or {}).get("first_at")
    if isinstance(first, (int, float)) and now - float((blind or {}).get("last_at") or first) < BLIND_PROBE_HOURS * 3600:
        # verification round 3, N3: the parser cannot read the CLI's usage output any more; sentinels
        # wake on cswap's reading meanwhile, and a wake-up turn may die
        out.append((f"probe-blind:{int(first)}",
                     f"the usage probe cannot read the CLI's output since "
                     f"{time.strftime('%a %H:%M', time.localtime(first))} ({int(blind.get('count') or 1)} probe(s): "
                     f"{blind.get('detail') or 'exit 0, no rate-limit event'}) - the sentinels wake sessions without "
                     "it; tell Claude to fix usage_probe.parse_rate_limit_events"))
    for e in sentinels.all_entries():
        sid, sdir = e.get("session_id"), e.get("session_dir")
        state = e.get("state")
        if state in sentinels.LIVE_STATES and not sentinels.entry_alive(e, cfg, now):
            live = live_workflow_runs(Path(str(sdir)), cfg, now) if sdir else []
            hb = e.get("heartbeat_at") if isinstance(e.get("heartbeat_at"), (int, float)) else 0.0
            if live:
                out.append((f"dead:{sid}:{e.get('pid')}",
                            f"session {sid}: its sentinel (pid {e.get('pid')}) is gone while run "
                            f"{live[0]['run_id']} is in flight - nothing will wake the session when the run ends; "
                            "open the session and arm a new sentinel"))
            elif sdir:
                ended = _ended_unseen(str(sdir), float(hb), cfg, now)
                died = None if ended else _died_after(str(sdir), float(hb))
                if ended:
                    out.append((f"dead-ended:{sid}:{ended[0]}:{int(ended[1])}",
                                f"session {sid}: its sentinel (pid {e.get('pid')}) is gone, run {ended[0]} ended at "
                                f"{time.strftime('%H:%M', time.localtime(ended[1]))} and the session has had no "
                                "working turn since - nothing will wake it; open the session"))
                elif died:
                    out.append((f"dead-died:{sid}:{int(died)}",
                                f"session {sid}: its sentinel (pid {e.get('pid')}) is gone and the session's turn "
                                f"died on a usage limit at {time.strftime('%H:%M', time.localtime(died))} - nothing "
                                "will wake it; open the session"))
        since = e.get("waiting_since")
        if state in ("waiting", "switching", "probing") and sentinels.entry_alive(e, cfg, now) \
                and isinstance(since, (int, float)) and now - since > WAIT_HOURS * 3600:
            out.append((f"wait:{sid}:{int(since)}",
                        f"session {sid}: its sentinel has waited {(now - since) / 3600:.1f} h for room "
                        f"({e.get('note') or 'no account has room'}); python3 claude-usage-guard/room.py shows why"))
        exited = e.get("exited_at")
        if state == "exited" and isinstance(exited, (int, float)) and now - exited > DEAD_WAKE_MINUTES * 60 and sdir:
            # Judged by the entries, not the file time: a wake-up turn that died writes its
            # API-error entry too (RC2).
            worked = transcripts.turn_after(transcripts.parent_transcript(sdir), float(exited)) == "usable"
            live = live_workflow_runs(Path(str(sdir)), cfg, now)
            if not worked and not live:
                out.append((f"woke:{sid}:{int(exited)}",
                            f"session {sid}: its sentinel woke it at "
                            f"{time.strftime('%H:%M', time.localtime(exited))} but the session has had no working "
                            "turn since - the wake-up turn died or never came; open the session"))
    return out


def notify(text: str) -> None:
    script = f'display notification "{text[:220]}" with title "claude-usage-guard"'.replace("\n", " ")
    try:
        subprocess.run(["osascript", "-e", script], capture_output=True, timeout=15)
    except (OSError, subprocess.TimeoutExpired):
        pass


def ping(url: str | None, failed: bool) -> None:
    if not url:
        return
    try:
        urllib.request.urlopen(url.rstrip("/") + ("/fail" if failed else ""), timeout=10).read()
    except Exception:  # noqa: BLE001 - the check must not crash on a network hiccup
        pass


def main(argv: list) -> int:
    url = argv[argv.index("--healthcheck-url") + 1] if "--healthcheck-url" in argv else None
    cfg = load_config()
    now = time.time()
    found = problems(cfg, now)
    state_path = guard_dir() / STATE_FILE
    try:
        seen = json.loads(state_path.read_text())
    except (OSError, ValueError):
        seen = {}
    fresh = {}
    for key, text in found:
        last = seen.get(key)
        if not isinstance(last, (int, float)) or now - last > REPEAT_HOURS * 3600:
            notify(text)
            print(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {text}")
            fresh[key] = now
        else:
            fresh[key] = last
    try:
        state_path.write_text(json.dumps(fresh))
    except OSError:
        pass
    ping(url, bool(found))
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
