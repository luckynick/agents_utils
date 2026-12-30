"""Shared helpers for claude-usage-guard.

Zero-dependency (python3 stdlib only). Both hook entrypoints
(statusline.py, gate.py) import from here.
"""
from __future__ import annotations

import json
import os
import re
import tempfile
import time
from pathlib import Path

# the per-account shares live in a module of their own, so scopes.py takes them from there and runs beside
# an older or newer guard_common.py (the install replaces the files one by one)
from account_stops import WORKFLOW_THRESHOLD_DEFAULT, run_stop

# All guard state lives in one directory (override for tests via env).
GUARD_DIR_ENV = "CLAUDE_USAGE_GUARD_DIR"
DEFAULT_GUARD_DIR = "~/.claude/usage-guard"

STATE_FILE = "state.json"
CONFIG_FILE = "config.json"
PAUSE_FILE = "pause"  # touch to force-pause regardless of utilization
OFF_FILE = "off"      # touch to disable the guard entirely
PAUSED_SESSIONS_FILE = "paused_sessions.json"
WATCHER_PID_FILE = "watcher.pid"
WATCHER_LOG_FILE = "watcher.log"

DEFAULT_CONFIG = {
    # Pause when any monitored window reaches this fraction of its limit.
    "threshold": 0.90,
    # Which rate-limit windows to monitor. null/None = every window the
    # statusline reports (e.g. five_hour, seven_day, seven_day_opus, ...).
    "windows": None,
    # "open"  -> if no usage data is available, allow tool calls (default).
    # "closed"-> if no usage data is available, block tool calls.
    "fail_mode": "open",
    # Tool names that stay allowed while paused. ScheduleWakeup is allowed by
    # default: it is how a self-pacing session schedules its own resume after
    # the reset (a chain of wakeups), costs no usage, and without it the
    # first tick during a pause is denied and the chain dies.
    "allow_tools": ["ScheduleWakeup"],
    # Ignore state.json entirely once it is older than this many seconds.
    # Covers machines where the statusline stopped running: after a full
    # day any 5h/7d snapshot is meaningless.
    "max_state_age_seconds": 24 * 3600,
    # Optional: an existing statusline command to chain. Its output is
    # printed first, with the usage summary appended.
    "chain_statusline": None,
    # --- auto-resume ---------------------------------------------------
    # When the gate pauses a session, record it and start a detached
    # watcher that resumes the session (claude --resume <id> -p ...)
    # once the rate-limit window has passed.
    "auto_resume": True,
    # How often the watcher re-checks utilization while waiting (s).
    "watcher_poll_seconds": 30,
    # Extra buffer after resets_at before resuming (s).
    "resume_delay_seconds": 30,
    # Claude Code binary used to resume sessions.
    "claude_bin": "claude",
    # Extra CLI args appended to the resume command
    # (e.g. ["--dangerously-skip-permissions"]).
    "resume_extra_args": [],
    # --- headless usage probe (fallback capture, see usage_probe.py) ---
    # Model + prompt for the probe's minimal API call.
    "probe_model": "haiku",
    "probe_prompt": "reply with just: ok",
    # Prompt injected into the resumed session.
    "resume_prompt": (
        "usage-guard: the rate-limit window has reset and this session was "
        "auto-resumed. Re-read your last handoff summary and continue the "
        "paused task."
    ),
    # --- workflows (multi-agent orchestration) --------------------------
    # A Workflow tool call fans out many subagents and can burn a large
    # share of a window in minutes. Refuse to START a new workflow when
    # any monitored window is already within this fraction of the pause
    # threshold (e.g. threshold 0.90 and headroom 0.10 -> launches are
    # refused above 80% usage). A paused fan-out finishes its in-flight
    # agents and blocks new ones (boundary pause below), so a launch only
    # needs room for one phase, not for a whole run. Resuming an existing
    # run (resumeFromRunId) is always allowed below the threshold, because
    # completed agents are cached. 0 disables the check.
    "workflow_min_headroom": 0.10,
    # Tools a workflow subagent may still call while paused, so it can
    # return a clean placeholder result instead of nothing.
    "subagent_allow_tools": ["StructuredOutput"],
    # Marker a paused subagent puts into its placeholder result. Workflow
    # scripts can test for it and stop cleanly.
    "pause_sentinel": "PAUSED_BY_USAGE_GUARD",
    # A workflow run counts as in flight when any of its files changed
    # within this many seconds.
    "workflow_live_window_seconds": 1800,
    # What the auto-resume watcher does with a paused session that had
    # workflow runs in flight. "skip": do not fork-resume it — a Workflow
    # run can only be resumed (resumeFromRunId) from the session that
    # started it, so a headless fork could only relaunch it from scratch,
    # in parallel with the original session once someone returns to it.
    # "fork": resume it anyway (the fork will relaunch).
    "auto_resume_with_workflows": "skip",
    # While a workflow run is in flight a fan-out can move a window by
    # tens of points between two scheduled probes. If the usage snapshot
    # is older than this many seconds, the gate spawns one detached probe
    # (usage_probe.py; one cheap API call). 0 disables.
    "workflow_probe_stale_seconds": 120,
    # --- burst protection (2026-09-20: 61% -> 72% -> 102% in 30 min) ----
    # A threshold on the CURRENT reading cannot stop a fan-out: six parallel
    # agents ate the 5-point margin to the hard limit in ~3 minutes. While a
    # workflow is in flight the gate therefore (a) uses this lower pause
    # threshold and (b) pauses when the PROJECTED reading — current usage
    # plus the observed burn rate times the lead below — crosses it. A
    # paused fan-out returns placeholders and resumes from cache, so pausing
    # early is cheap; pausing late loses the whole phase.
    "workflow_threshold": WORKFLOW_THRESHOLD_DEFAULT,
    # That line per cswap account number ({"2": 0.97}, since 2026-12-06): work
    # judged on a listed account pauses at its share.
    # An account not listed, or a value that is not a number above 0 and at
    # most 1: workflow_threshold. Work whose account is unknown: the lowest of
    # workflow_threshold and every valid listed value (run_stop).
    "account_workflow_threshold": {},
    # Seconds of look-ahead for the projection (probe cadence + margin).
    "workflow_pause_lead_seconds": 480,
    # Burn rate is measured over snapshots at most this old.
    "burn_rate_lookback_seconds": 900,
    # --- boundary pause ---------------------------------------------------
    # The hook payload carries no agent id, but its tool_use_id is the id of
    # a tool_use block in exactly one transcript: the calling agent's. The
    # gate searches the last attribution_tail_bytes of every in-flight agent
    # transcript for it; on a miss it retries attribution_retries times,
    # attribution_retry_sleep seconds apart, because the block may land a
    # moment after the hook fires. Every attempt is logged (attribution.log).
    "attribution_tail_bytes": 262144,
    "attribution_retries": 2,
    "attribution_retry_sleep": 0.15,
    # While the pause line is reached but every window is still below
    # hard_ceiling, an agent that was already running when the line was
    # reached may finish (its result is cached for the resume); an agent
    # started after that moment is denied WITHOUT a placeholder so it fails
    # and re-runs on resume. Calls the gate cannot attribute keep the plain
    # pause protocol. At/above hard_ceiling everything but allow_tools is
    # denied. boundary_pause false restores the plain protocol for every call.
    "hard_ceiling": 0.97,
    "boundary_pause": True,
    # A paused session may run ONE shape of Bash command — a marked python sleep
    # of at most five hours — to re-invoke itself after the reset (in the VS Code
    # extension neither ScheduleWakeup nor session cron jobs fire; a background
    # command ending is the only thing that does). User-authorised 2026-09-21.
    "alarm_allow": True,
    # Diagnostics: append every hook payload (minus tool_input) to
    # hook_payloads.jsonl in the guard dir.
    "debug_payload": False,
    # --- two accounts switched by `cswap auto` (claude-swap) ---------------
    # With several accounts "over the limit" is a property of the ACTIVE
    # account: cswap moves to another one within its poll interval. When true
    # the guard reads cswap's state files (read-only) and does not pause while
    # another enabled account has room, re-reads a snapshot that predates a
    # switch, and times alarms to the first account that frees (see
    # cswap_accounts.py and the README's "Two accounts (cswap)" section).
    # Missing / stale / unparsable cswap files mean exactly the one-account
    # behaviour. The env var CLAUDE_USAGE_GUARD_CSWAP_DIR overrides cswap_dir.
    "cswap_aware": True,
    "cswap_dir": "~/.claude-swap-backup",
    # cswap's per-account readings (usage.json fetchedAt) older than this
    # are not trusted for any decision.
    "cswap_max_age_seconds": 900,
}

# Tools by which a session schedules its own wake-up. When the gate lets one
# through for a session that is in paused_sessions.json, the session is
# marked self_scheduled and the auto-resume watcher leaves it alone (a fork
# would run in parallel with the wake-up).
SELF_SCHEDULE_TOOLS = ("ScheduleWakeup", "CronCreate", "Bash-alarm")

# A workflow run record (<session dir>/workflows/<run id>.json) with one of
# these statuses is finished whatever its journal looks like.
RUN_FINISHED_STATUSES = frozenset({"completed", "killed", "failed"})

ATTRIBUTION_LOG_FILE = "attribution.log"
ATTRIBUTION_LOG_MAX_BYTES = 512 * 1024
ATTRIBUTION_LOG_KEEP_LINES = 1500
PAUSE_EPISODE_FILE = "pause_episode.json"

PROBE_SPAWN_STAMP_FILE = "probe_spawned_at"
STATE_HISTORY_FILE = "state_history.jsonl"
STATE_HISTORY_MAX_LINES = 2000
PROBE_LOG_FILE = "probe.log"

HOOK_PAYLOAD_LOG_FILE = "hook_payloads.jsonl"


def guard_dir() -> Path:
    return Path(os.environ.get(GUARD_DIR_ENV, DEFAULT_GUARD_DIR)).expanduser()


def load_config() -> dict:
    cfg = dict(DEFAULT_CONFIG)
    path = guard_dir() / CONFIG_FILE
    try:
        user_cfg = json.loads(path.read_text())
        if isinstance(user_cfg, dict):
            cfg.update(user_cfg)
    except (OSError, ValueError):
        pass
    return cfg


def load_state() -> dict | None:
    path = guard_dir() / STATE_FILE
    try:
        state = json.loads(path.read_text())
        return state if isinstance(state, dict) else None
    except (OSError, ValueError):
        return None


def write_state_atomic(state: dict) -> None:
    d = guard_dir()
    d.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=d, prefix=".state-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(state, f)
        os.replace(tmp, d / STATE_FILE)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    _append_history(state)


def _append_history(state: dict) -> None:
    """Keep every snapshot (for the burn rate); bounded, never raises."""
    try:
        path = guard_dir() / STATE_HISTORY_FILE
        rec = {"t": state.get("captured_at", time.time()), "windows": state.get("windows", {})}
        with open(path, "a") as f:
            f.write(json.dumps(rec) + "\n")
        if path.stat().st_size > 512 * 1024:
            lines = path.read_text().splitlines()[-STATE_HISTORY_MAX_LINES:]
            path.write_text("\n".join(lines) + "\n")
    except Exception:  # noqa: BLE001
        pass


def load_history(lookback_s: float, now: float | None = None) -> list[dict]:
    """Snapshots captured within the last lookback_s seconds, oldest first."""
    if now is None:
        now = time.time()
    out = []
    try:
        for line in (guard_dir() / STATE_HISTORY_FILE).read_text().splitlines():
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            t = rec.get("t")
            if isinstance(t, (int, float)) and now - t <= lookback_s:
                out.append(rec)
    except OSError:
        pass
    out.sort(key=lambda r: r["t"])
    return out


def burn_rate(window: str, cfg: dict, now: float | None = None) -> float:
    """Percentage points per second the window has been rising at, from the
    oldest and newest snapshots inside the lookback that belong to the SAME
    limit window (same resets_at); 0 when unknown, falling, or too close."""
    if now is None:
        now = time.time()
    lookback = float(cfg.get("burn_rate_lookback_seconds", DEFAULT_CONFIG["burn_rate_lookback_seconds"]))
    pts = []
    for rec in load_history(lookback, now):
        info = (rec.get("windows") or {}).get(window)
        if not isinstance(info, dict) or not isinstance(info.get("used_percentage"), (int, float)):
            continue
        pts.append((float(rec["t"]), float(info["used_percentage"]), info.get("resets_at")))
    if len(pts) < 2:
        return 0.0
    t1, p1, r1 = pts[-1]

    def same_window(r) -> bool:   # resets_at can jitter by a few seconds between probes
        if r is None or r1 is None:
            return r is None and r1 is None
        return abs(float(r) - float(r1)) < 120.0

    same = [q for q in pts if same_window(q[2])]
    if len(same) < 2:
        return 0.0
    t0, p0, _ = same[0]
    if t1 - t0 < 60:
        return 0.0
    return max(0.0, (p1 - p0) / (t1 - t0))


def overloaded_windows_ctx(state: dict | None, cfg: dict, ctx: dict, now: float | None = None,
                           account=None):
    """Like overloaded_windows(), but while a workflow is in flight it uses
    the run stop of `account` (run_stop: the active account's; None = unknown)
    and the PROJECTED reading (now + burn rate x lead).
    Returns [(name, pct, resets_at, projected_pct, threshold_pct)]."""
    if now is None:
        now = time.time()
    in_flight = bool(ctx.get("live_runs"))
    base = float(cfg.get("threshold", 0.90))
    thr = min(base, run_stop(cfg, account)) if in_flight else base
    thr_pct = thr * 100.0
    lead = float(cfg.get("workflow_pause_lead_seconds", DEFAULT_CONFIG["workflow_pause_lead_seconds"])) if in_flight else 0.0
    out = []
    for name, pct, resets_at in window_usage(state, cfg, now):
        projected = pct + (burn_rate(name, cfg, now) * lead if lead > 0 else 0.0)
        if pct >= thr_pct or projected >= thr_pct:
            out.append((name, pct, resets_at, projected, thr_pct))
    return out


def extract_windows(rate_limits: object) -> dict[str, dict]:
    """Normalize the statusline `rate_limits` payload.

    Expected shape (Claude Code >= 2.1.80):
        {"five_hour": {"used_percentage": 43.2, "resets_at": 1738425600},
         "seven_day": {...}, ...}

    `used_percentage` is on a 0-100 scale. Unknown window names are kept
    as-is so new windows are monitored automatically. Malformed entries
    are dropped rather than guessed at.
    """
    windows: dict[str, dict] = {}
    if not isinstance(rate_limits, dict):
        return windows
    for name, info in rate_limits.items():
        if not isinstance(info, dict):
            continue
        pct = info.get("used_percentage")
        if not isinstance(pct, (int, float)):
            continue
        entry: dict = {"used_percentage": float(pct)}
        resets_at = info.get("resets_at")
        if isinstance(resets_at, (int, float)):
            entry["resets_at"] = float(resets_at)
        windows[str(name)] = entry
    return windows


def window_usage(
    state: dict | None, cfg: dict, now: float | None = None
) -> list[tuple[str, float, float | None]]:
    """Return [(window_name, used_percentage, resets_at|None)] for every
    monitored window in a fresh snapshot whose reset time has not passed.
    """
    if now is None:
        now = time.time()
    if not state:
        return []
    captured_at = state.get("captured_at")
    max_age = cfg.get("max_state_age_seconds", DEFAULT_CONFIG["max_state_age_seconds"])
    if isinstance(captured_at, (int, float)) and now - captured_at > max_age:
        return []
    monitored = cfg.get("windows")
    result = []
    windows = state.get("windows")
    if not isinstance(windows, dict):
        return []
    for name, info in windows.items():
        if monitored is not None and name not in monitored:
            continue
        if not isinstance(info, dict):
            continue
        pct = info.get("used_percentage")
        if not isinstance(pct, (int, float)):
            continue
        resets_at = info.get("resets_at")
        if isinstance(resets_at, (int, float)) and now >= resets_at:
            continue  # window already reset; snapshot is outdated
        result.append((name, float(pct), float(resets_at) if isinstance(resets_at, (int, float)) else None))
    return result


def overloaded_windows(
    state: dict | None, cfg: dict, now: float | None = None
) -> list[tuple[str, float, float | None]]:
    """Subset of window_usage() at/over the pause threshold."""
    threshold_pct = float(cfg.get("threshold", 0.90)) * 100.0
    return [w for w in window_usage(state, cfg, now) if w[1] >= threshold_pct]


# ---------------------------------------------------------------------------
# Workflow awareness.
#
# A Workflow tool call runs many subagents from one session. Their tool
# calls hit this same PreToolUse hook, but the payload carries no agent
# id — only session_id, transcript_path, cwd, tool_name, tool_input. A
# subagent is recognised by its transcript path:
#
#   <session dir>/subagents/agent-<id>.jsonl                    (Agent tool)
#   <session dir>/subagents/workflows/<run id>/agent-<id>.jsonl (Workflow)
#
# and a session's in-flight workflow runs are found by scanning
#   <session dir>/subagents/workflows/<run id>/journal.jsonl
# where <session dir> is <transcripts dir>/<session id>/. The workflow
# script itself is saved at <session dir>/workflows/scripts/*-<run id>.js.
# ---------------------------------------------------------------------------

_SUBAGENT_RE = re.compile(
    r"^(?P<session_dir>.*?)/subagents/(?:workflows/(?P<run_id>[^/]+)/)?agent-(?P<agent_id>[^/]+)\.jsonl$"
)


def session_dir_from_payload(payload: dict) -> Path | None:
    """The session directory (holds subagents/ and workflows/) or None."""
    tp = payload.get("transcript_path")
    if not isinstance(tp, str) or not tp:
        return None
    m = _SUBAGENT_RE.match(tp)
    if m:
        return Path(m.group("session_dir"))
    p = Path(tp)
    if p.suffix == ".jsonl":
        return p.with_suffix("")
    return None


def _journal_summary(run_dir: Path) -> dict:
    started, done = set(), set()
    finished = False
    jp = run_dir / "journal.jsonl"
    try:
        for line in jp.read_text().splitlines():
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            aid = rec.get("agentId")
            typ = rec.get("type")
            if aid and typ == "started":
                started.add(aid)
            elif aid and typ == "result":
                done.add(aid)      # only a result line carries a real value; "failed" does not
            elif not aid and typ in ("completed", "finished", "done", "failed", "aborted", "killed"):
                finished = True    # run-level marker: no agentId
    except OSError:
        pass
    return {"agents_started": len(started), "agents_done": len(done), "finished": finished}


def _last_activity(run_dir: Path) -> float:
    latest = 0.0
    try:
        latest = run_dir.stat().st_mtime
        for p in run_dir.iterdir():
            latest = max(latest, p.stat().st_mtime)
    except OSError:
        pass
    return latest


def _script_for_run(session_dir: Path, run_id: str) -> str | None:
    try:
        hits = sorted((session_dir / "workflows" / "scripts").glob(f"*-{run_id}.js"))
    except OSError:
        hits = []
    return str(hits[-1]) if hits else None


def run_record_status(session_dir: Path, run_id: str) -> str | None:
    """The `status` of <session dir>/workflows/<run id>.json (completed |
    killed | failed | running), or None when there is no readable record."""
    try:
        rec = json.loads((session_dir / "workflows" / f"{run_id}.json").read_text())
    except (OSError, ValueError):
        return None
    status = rec.get("status") if isinstance(rec, dict) else None
    return status if isinstance(status, str) and status else None


def run_record_mtime(session_dir: Path, run_id: str) -> float:
    """When <session dir>/workflows/<run id>.json was last written (0.0 if
    there is none)."""
    try:
        return (session_dir / "workflows" / f"{run_id}.json").stat().st_mtime
    except OSError:
        return 0.0


# A resumed run (resumeFromRunId) keeps its run id and its old record: the
# record is not rewritten when the run restarts. So a terminal status only
# counts while the record is at least as fresh as the run's last activity;
# transcripts written after the record mean the run came back to life.
RUN_RECORD_TOLERANCE_SECONDS = 2.0


def live_workflow_runs(session_dir: Path | None, cfg: dict, now: float | None = None) -> list[dict]:
    """Workflow runs of this session that are in flight. The run record's
    status is authoritative: completed/killed/failed means finished, however
    fresh the journal looks (the journal has no finish marker, so a run
    stayed "live" for hours after completing and lowered the pause line) —
    UNLESS the run's transcripts were written after the record, which is what
    a resume with resumeFromRunId looks like (the record is not rewritten;
    seen live 2026-09-21: a "failed" record from 10:13 while the resumed
    agent wrote at 13:47, so none of its calls could be attributed).
    A run whose record says running, or has no record, is judged by the
    journal heuristic: no finish marker and touched within
    workflow_live_window_seconds."""
    if session_dir is None:
        return []
    if now is None:
        now = time.time()
    window = float(cfg.get("workflow_live_window_seconds", DEFAULT_CONFIG["workflow_live_window_seconds"]))
    runs = []
    root = session_dir / "subagents" / "workflows"
    try:
        run_dirs = [d for d in root.iterdir() if d.is_dir()]
    except OSError:
        return []
    for d in run_dirs:
        status = run_record_status(session_dir, d.name)
        last = _last_activity(d)
        if status in RUN_FINISHED_STATUSES and run_record_mtime(session_dir, d.name) >= last - RUN_RECORD_TOLERANCE_SECONDS:
            continue
        summary = _journal_summary(d)
        if summary["finished"] or now - last > window:
            continue
        runs.append({
            "run_id": d.name,
            "transcript_dir": str(d),
            "script_path": _script_for_run(session_dir, d.name),
            "agents_started": summary["agents_started"],
            "agents_done": summary["agents_done"],
            "last_activity": last,
            "status": status,
        })
    runs.sort(key=lambda r: r["last_activity"], reverse=True)
    return runs


def active_subagents(session_dir: Path | None, cfg: dict, now: float | None = None) -> int:
    """Plain Agent-tool subagents of this session with a transcript touched
    within workflow_live_window_seconds (workflow agents are counted by
    live_workflow_runs())."""
    if session_dir is None:
        return 0
    if now is None:
        now = time.time()
    window = float(cfg.get("workflow_live_window_seconds", DEFAULT_CONFIG["workflow_live_window_seconds"]))
    n = 0
    try:
        for p in (session_dir / "subagents").glob("agent-*.jsonl"):
            if now - p.stat().st_mtime <= window:
                n += 1
    except OSError:
        pass
    return n


def workflow_context(payload: dict, cfg: dict, now: float | None = None) -> dict:
    """Everything the gate needs to know about subagents and workflows for
    one hook call. Never raises: on any failure it returns the plain-session
    shape so the gate falls back to its ordinary behaviour.

    Observed on Claude Code 2.1.278: a subagent's PreToolUse payload carries
    the PARENT session's transcript_path, so is_subagent is False for every
    call and the gate cannot attribute a call to a subagent. What it can
    know is whether the session has subagents or workflow runs in flight
    (has_subagent_activity) — the pause protocol keys off that. The
    path-based fields stay for CLI versions that do send the subagent's own
    transcript path."""
    ctx = {
        "is_subagent": False,
        "is_workflow_subagent": False,
        "run_id": None,
        "agent_id": None,
        "session_id": payload.get("session_id"),
        "session_dir": None,
        "live_runs": [],
        "active_subagents": 0,
        "has_subagent_activity": False,
    }
    try:
        tp = payload.get("transcript_path")
        m = _SUBAGENT_RE.match(tp) if isinstance(tp, str) else None
        session_dir = session_dir_from_payload(payload)
        if m:
            ctx["is_subagent"] = True
            ctx["run_id"] = m.group("run_id")
            ctx["is_workflow_subagent"] = ctx["run_id"] is not None
            ctx["agent_id"] = m.group("agent_id")
            # A subagent shares its parent's session, and the parent's id is
            # the session directory's name by construction — more reliable
            # than trusting the payload for the resume registry.
            if session_dir is not None and session_dir.name:
                ctx["session_id"] = session_dir.name
        ctx["session_dir"] = str(session_dir) if session_dir is not None else None
        ctx["live_runs"] = live_workflow_runs(session_dir, cfg, now)
        if ctx["is_workflow_subagent"] and ctx["run_id"] not in [r["run_id"] for r in ctx["live_runs"]]:
            # The subagent's own run is in flight by definition.
            run_dir = session_dir / "subagents" / "workflows" / ctx["run_id"]
            summary = _journal_summary(run_dir)
            ctx["live_runs"].insert(0, {
                "run_id": ctx["run_id"],
                "transcript_dir": str(run_dir),
                "script_path": _script_for_run(session_dir, ctx["run_id"]),
                "agents_started": summary["agents_started"],
                "agents_done": summary["agents_done"],
                "last_activity": _last_activity(run_dir),
            })
        ctx["active_subagents"] = active_subagents(session_dir, cfg, now)
        ctx["has_subagent_activity"] = bool(ctx["live_runs"]) or ctx["active_subagents"] > 0 or ctx["is_subagent"]
    except Exception:  # noqa: BLE001 - diagnostics must never block the gate
        pass
    return ctx


def log_hook_payload(payload: dict, ctx: dict) -> None:
    """Append a compact diagnostic record (no tool_input) to the guard dir."""
    d = guard_dir()
    d.mkdir(parents=True, exist_ok=True)
    rec = {
        "t": time.time(),
        "hook_event_name": payload.get("hook_event_name"),
        "tool_name": payload.get("tool_name"),
        "session_id": payload.get("session_id"),
        "transcript_path": payload.get("transcript_path"),
        "cwd": payload.get("cwd"),
        "permission_mode": payload.get("permission_mode"),
        "is_subagent": ctx.get("is_subagent"),
        "is_workflow_subagent": ctx.get("is_workflow_subagent"),
        "run_id": ctx.get("run_id"),
        "live_runs": [r["run_id"] for r in ctx.get("live_runs", [])],
        "active_subagents": ctx.get("active_subagents"),
        "payload_keys": sorted(k for k in payload.keys() if k != "tool_input"),
    }
    with open(d / HOOK_PAYLOAD_LOG_FILE, "a") as f:
        f.write(json.dumps(rec) + "\n")


def snapshot_age(state: dict | None, now: float | None = None) -> float | None:
    """Seconds since the usage snapshot was captured (None if unknown)."""
    if now is None:
        now = time.time()
    captured = (state or {}).get("captured_at")
    if isinstance(captured, (int, float)):
        return max(0.0, now - float(captured))
    try:
        return max(0.0, now - (guard_dir() / STATE_FILE).stat().st_mtime)
    except OSError:
        return None


def should_spawn_probe(cfg: dict, state: dict | None, ctx: dict, now: float | None = None,
                       require_live_run: bool = True, check_age: bool = True) -> bool:
    """True when a workflow is in flight and the snapshot is stale enough
    that one fresh probe is worth an API call — at most once per
    workflow_probe_stale_seconds (the spawn stamp file rate-limits it).
    cswap callers relax the first two conditions: a standby decision needs a
    refresh with or without a workflow (require_live_run=False), and a
    snapshot that predates an account switch is stale whatever its age
    (check_age=False). The stamp rate limit always applies."""
    if now is None:
        now = time.time()
    try:
        stale = float(cfg.get("workflow_probe_stale_seconds", DEFAULT_CONFIG["workflow_probe_stale_seconds"]))
    except (TypeError, ValueError):
        return False
    if stale <= 0 or (require_live_run and not ctx.get("live_runs")):
        return False
    age = snapshot_age(state, now)
    if check_age and age is not None and age < stale:
        return False
    try:
        if now - (guard_dir() / PROBE_SPAWN_STAMP_FILE).stat().st_mtime < stale:
            return False
    except OSError:
        pass
    return True


PROBE_SPAWN_LOG_FILE = "probe_spawns.log"


def stamp_probe_spawn(reason: str = "workflow in flight, snapshot stale") -> None:
    d = guard_dir()
    d.mkdir(parents=True, exist_ok=True)
    (d / PROBE_SPAWN_STAMP_FILE).write_text(str(time.time()))
    with open(d / PROBE_SPAWN_LOG_FILE, "a") as f:
        f.write(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] probe spawned: {reason}\n")


def build_resume_prompt(cfg: dict, info: dict) -> str:
    """The resume prompt for one paused session: the configured text plus,
    when workflow runs were interrupted, exactly how to resume them."""
    base = cfg.get("resume_prompt", DEFAULT_CONFIG["resume_prompt"])
    workflows = info.get("workflows") or {}
    if not isinstance(workflows, dict) or not workflows:
        return base
    sentinel = cfg.get("pause_sentinel", DEFAULT_CONFIG["pause_sentinel"])
    lines = [base, "", "Workflow run(s) were interrupted by the pause:"]
    for run_id, w in workflows.items():
        script = w.get("script_path") or "script path unknown (see the Workflow tool result in the transcript)"
        lines.append(f"- run {run_id}: script {script}; transcript dir {w.get('transcript_dir')}; "
                     f"{w.get('agents_done', '?')} of {w.get('agents_started', '?')} agents had completed")
    lines += [
        "Do NOT relaunch them from scratch. Read <transcript dir>/journal.jsonl to see which agents "
        f"finished with real results. Agents that ran during the pause returned nothing or a placeholder "
        f"containing '{sentinel}'; make a small edit to each such agent's prompt in the script file so its "
        "cached result is invalidated, then continue with "
        "Workflow({scriptPath: <script>, resumeFromRunId: <run id>}). Completed agents are served from cache.",
    ]
    return "\n".join(lines)


def load_paused_sessions() -> dict[str, dict]:
    path = guard_dir() / PAUSED_SESSIONS_FILE
    try:
        data = json.loads(path.read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_paused_sessions(sessions: dict[str, dict]) -> None:
    d = guard_dir()
    d.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=d, prefix=".paused-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(sessions, f, indent=2)
        os.replace(tmp, d / PAUSED_SESSIONS_FILE)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def record_paused_session(payload: dict, over: list, ctx: dict | None = None) -> None:
    """Register the session from a hook payload as paused.

    `over` is the overloaded_windows() result; the earliest known reset
    time is stored so the watcher knows when to wake up. `ctx` is the
    workflow_context(): its live runs are remembered so the resume prompt
    can point at them. Repeated denials merge into one entry.
    """
    session_id = (ctx or {}).get("session_id") or payload.get("session_id")
    if not session_id:
        return
    resets = [r for _, _, r in over if r is not None]
    sessions = load_paused_sessions()
    now = time.time()
    entry = sessions.get(str(session_id))
    if not isinstance(entry, dict):
        entry = {"first_denied_at": now}
    entry.update({
        "cwd": entry.get("cwd") or payload.get("cwd") or os.getcwd(),
        "transcript_path": entry.get("transcript_path") or payload.get("transcript_path"),
        "permission_mode": entry.get("permission_mode") or payload.get("permission_mode"),
        "denied_at": now,
        "resets_at": min(resets) if resets else entry.get("resets_at"),
    })
    entry.setdefault("first_denied_at", now)
    workflows = entry.get("workflows")
    if not isinstance(workflows, dict):
        workflows = {}
    for run in (ctx or {}).get("live_runs", []):
        w = workflows.get(run["run_id"], {})
        w.update({k: run[k] for k in ("transcript_dir", "script_path", "agents_started", "agents_done")})
        w.setdefault("first_seen", now)
        workflows[run["run_id"]] = w
    if workflows:
        entry["workflows"] = workflows
    sessions[str(session_id)] = entry
    save_paused_sessions(sessions)


def watcher_alive() -> bool:
    """True if a watcher process holds the pidfile and is running."""
    path = guard_dir() / WATCHER_PID_FILE
    try:
        pid = int(path.read_text().strip())
    except (OSError, ValueError):
        return False
    try:
        os.kill(pid, 0)
        return True
    except (ProcessLookupError, PermissionError):
        return False


def format_reset(resets_at: float | None, now: float | None = None) -> str:
    if resets_at is None:
        return "reset time unknown"
    if now is None:
        now = time.time()
    remaining = max(0, int(resets_at - now))
    hh, rem = divmod(remaining, 3600)
    mm = rem // 60
    when = time.strftime("%H:%M %Z", time.localtime(resets_at))
    if hh:
        return f"resets at {when} (in {hh}h{mm:02d}m)"
    return f"resets at {when} (in {mm}m)"


# ---------------------------------------------------------------------------
# Call attribution.
#
# The payload's tool_use_id is the id of a tool_use block that exists in
# exactly one transcript: the calling agent's. So a call can be attributed
# by searching the in-flight agent transcripts for it — the workflow agents
# of every live run (<run dir>/agent-<id>.jsonl) and the plain Agent-tool
# subagents touched recently (<session dir>/subagents/agent-<id>.jsonl).
# Only the tail of each file is read. Whether the block is already on disk
# when PreToolUse fires is not guaranteed, hence the retries and the log.
# ---------------------------------------------------------------------------

_ISO_RE = re.compile(
    r"^(\d{4})-(\d{2})-(\d{2})[T ](\d{2}):(\d{2}):(\d{2})(?:\.(\d+))?(Z|[+-]\d{2}:?\d{2})?$"
)


def _parse_iso(ts: object) -> float | None:
    """ISO-8601 timestamp (as written in transcripts, e.g.
    2026-09-20T20:20:19.741Z) to epoch seconds; None when unparseable."""
    if not isinstance(ts, str):
        return None
    m = _ISO_RE.match(ts.strip())
    if not m:
        return None
    import calendar
    y, mo, d, h, mi, s, frac, tz = m.groups()
    try:
        base = calendar.timegm((int(y), int(mo), int(d), int(h), int(mi), int(s), 0, 0, 0))
    except (ValueError, OverflowError):
        return None
    if frac:
        base += float("0." + frac)
    if tz and tz != "Z":
        sign = 1 if tz[0] == "+" else -1
        hh, mm = tz[1:3], tz[-2:]
        base -= sign * (int(hh) * 3600 + int(mm) * 60)
    return base


def transcript_started_at(path: Path) -> float:
    """When the agent behind a transcript started: the timestamp of the
    file's first entry, else the earliest file time the OS knows."""
    try:
        with open(path, "rb") as f:
            head = f.readline(65536)
        rec = json.loads(head)
        t = _parse_iso(rec.get("timestamp")) if isinstance(rec, dict) else None
        if t is not None:
            return t
    except (OSError, ValueError, UnicodeDecodeError):
        pass
    try:
        st = path.stat()
    except OSError:
        return 0.0
    cands = [getattr(st, "st_birthtime", None), st.st_ctime, st.st_mtime]
    cands = [float(c) for c in cands if isinstance(c, (int, float)) and c > 0]
    return min(cands) if cands else 0.0


def _tail_contains(path: Path, needle: bytes, tail_bytes: int) -> bool:
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - max(int(tail_bytes), len(needle))))
            return needle in f.read()
    except OSError:
        return False


def _attribution_candidates(ctx: dict, cfg: dict, now: float) -> list[tuple[Path, str | None, str]]:
    """[(transcript, run_id|None, "workflow"|"plain")], most recently
    written first."""
    cands: list[tuple[Path, str | None, str]] = []
    for run in ctx.get("live_runs") or []:
        d = Path(str(run.get("transcript_dir") or ""))
        try:
            files = list(d.glob("agent-*.jsonl"))
        except OSError:
            files = []
        cands.extend((p, run.get("run_id"), "workflow") for p in files)
    sd = ctx.get("session_dir")
    if sd:
        window = float(cfg.get("workflow_live_window_seconds", DEFAULT_CONFIG["workflow_live_window_seconds"]))
        try:
            for p in Path(str(sd)).glob("subagents/agent-*.jsonl"):
                try:
                    if now - p.stat().st_mtime <= window:
                        cands.append((p, None, "plain"))
                except OSError:
                    continue
        except OSError:
            pass

    def _mtime(c):
        try:
            return c[0].stat().st_mtime
        except OSError:
            return 0.0

    cands.sort(key=_mtime, reverse=True)
    return cands


def attribute_call(payload: dict, ctx: dict, cfg: dict, now: float | None = None) -> dict | None:
    """Which agent made this call. Searches the in-flight agent transcripts
    (workflow runs from ctx, recent plain subagents) for the payload's
    tool_use_id, then the parent transcript. Returns
      {"kind": "workflow"|"plain", "run_id", "agent_file", "started_at", "attempts"}
      {"kind": "parent", ...}      when only the parent transcript has it
      None                          when nothing does (after the retries)
    Agent transcripts are searched first because the parent transcript can
    quote an agent's id as text (e.g. a grep result)."""
    if now is None:
        now = time.time()
    tid = payload.get("tool_use_id")
    if not isinstance(tid, str) or not tid:
        return None
    needle = tid.encode()
    try:
        tail = int(cfg.get("attribution_tail_bytes", DEFAULT_CONFIG["attribution_tail_bytes"]))
        retries = max(0, int(cfg.get("attribution_retries", DEFAULT_CONFIG["attribution_retries"])))
        pause = max(0.0, float(cfg.get("attribution_retry_sleep", DEFAULT_CONFIG["attribution_retry_sleep"])))
    except (TypeError, ValueError):
        tail, retries, pause = DEFAULT_CONFIG["attribution_tail_bytes"], 0, 0.0
    tp = payload.get("transcript_path")
    parent = Path(tp) if isinstance(tp, str) and tp and not _SUBAGENT_RE.match(tp) else None
    attempts = 0
    while True:
        attempts += 1
        for path, run_id, kind in _attribution_candidates(ctx, cfg, now):
            if _tail_contains(path, needle, tail):
                return {
                    "kind": kind,
                    "run_id": run_id,
                    "agent_file": str(path),
                    "started_at": transcript_started_at(path),
                    "attempts": attempts,
                }
        if parent is not None and _tail_contains(parent, needle, tail):
            return {"kind": "parent", "run_id": None, "agent_file": str(parent),
                    "started_at": None, "attempts": attempts}
        if attempts > retries:
            return None
        time.sleep(pause)


def log_attribution(payload: dict, result: dict | None, decision: str, cfg: dict | None = None) -> None:
    """One line per attributed call in <guard dir>/attribution.log:
    time tool tool_use_id hit|miss kind agent-file-basename started_at
    attempts=N decision=<what the gate did>. Bounded; never raises."""
    try:
        d = guard_dir()
        d.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y-%m-%dT%H:%M:%S")
        tool = payload.get("tool_name") or "-"
        tid = payload.get("tool_use_id") or "-"
        if result:
            hit, kind = "hit", result.get("kind") or "-"
            base = os.path.basename(result.get("agent_file") or "") or "-"
            sa = result.get("started_at")
            started = f"{sa:.3f}" if isinstance(sa, (int, float)) else "-"
            attempts = result.get("attempts", 1)
        else:
            hit, kind, base, started = "miss", "-", "-", "-"
            try:
                attempts = max(0, int((cfg or {}).get("attribution_retries", DEFAULT_CONFIG["attribution_retries"]))) + 1
            except (TypeError, ValueError):
                attempts = 1
        line = f"{stamp} {tool} {tid} {hit} {kind} {base} {started} attempts={attempts} decision={decision}\n"
        path = d / ATTRIBUTION_LOG_FILE
        with open(path, "a") as f:
            f.write(line)
        if path.stat().st_size > ATTRIBUTION_LOG_MAX_BYTES:
            lines = path.read_text().splitlines()[-ATTRIBUTION_LOG_KEEP_LINES:]
            path.write_text("\n".join(lines) + "\n")
    except Exception:  # noqa: BLE001 - diagnostics never block the gate
        pass


# ---------------------------------------------------------------------------
# Pause episode: the moment the pause line was reached while subagents or
# workflow runs were in flight. Agents started before it may finish; agents
# started after it are new work and are denied. Expires with the window.
# ---------------------------------------------------------------------------

def load_pause_episode() -> dict | None:
    try:
        ep = json.loads((guard_dir() / PAUSE_EPISODE_FILE).read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(ep, dict) or not isinstance(ep.get("started_at"), (int, float)):
        return None
    return ep


def save_pause_episode(ep: dict) -> None:
    d = guard_dir()
    d.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=d, prefix=".episode-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(ep, f)
        os.replace(tmp, d / PAUSE_EPISODE_FILE)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def clear_pause_episode() -> None:
    try:
        (guard_dir() / PAUSE_EPISODE_FILE).unlink()
    except OSError:
        pass


def pause_episode(over_ctx: list, now: float | None = None, create: bool = False) -> dict | None:
    """The current pause episode, or None. An episode expires (and is
    deleted) once now >= its resets_at or its window is no longer over the
    line (over_ctx is the overloaded_windows_ctx() result). With create=True
    a fresh episode is started when none is current and a window is over."""
    if now is None:
        now = time.time()
    over_names = {w[0] for w in over_ctx}
    ep = load_pause_episode()
    if ep is not None:
        resets_at = ep.get("resets_at")
        expired = (isinstance(resets_at, (int, float)) and now >= float(resets_at)) or ep.get("window") not in over_names
        if expired:
            clear_pause_episode()
            ep = None
    if ep is None and create and over_ctx:
        name, _pct, resets_at = over_ctx[0][0], over_ctx[0][1], over_ctx[0][2]
        ep = {"started_at": now, "window": name, "resets_at": resets_at}
        save_pause_episode(ep)
    return ep


def mark_self_scheduled(session_id: str, tool_name: str, now: float | None = None) -> bool:
    """A paused session let a ScheduleWakeup/CronCreate through: it will wake
    itself, so the watcher must not fork it. True when the registry entry
    existed and was marked; the entry's other fields are untouched."""
    if now is None:
        now = time.time()
    sessions = load_paused_sessions()
    entry = sessions.get(str(session_id))
    if not isinstance(entry, dict):
        return False
    entry["self_scheduled"] = True
    entry["self_scheduled_at"] = now
    entry["self_scheduled_tool"] = tool_name
    sessions[str(session_id)] = entry
    save_paused_sessions(sessions)
    return True


# The only Bash command a paused session may run: a marker line, then a
# python sleep of at most ALARM_MAX_SLEEP_SECONDS (five hours, one session
# window; a background command is not killed by the Bash tool's timeout,
# measured 2026-09-21), optionally printing a fixed string. Nothing else — no shell chaining, no imports
# beyond time, no other calls — so the allowance cannot be used to work
# while paused; it can only wake the session later.
ALARM_MAX_SLEEP_SECONDS = 5 * 3600
ALARM_COMMAND_RE = re.compile(
    r"\s*#\s*usage-guard-alarm\s*\n\s*python3 -c \"import time; time\.sleep\((\d{1,5})\)"
    r"(?:; print\('[^'\"\n\\]*'\))?\"\s*"
)


def is_alarm_command(command: object) -> bool:
    """True when `command` is exactly the alarm sleeper shape (see ALARM_COMMAND_RE)."""
    if not isinstance(command, str):
        return False
    m = ALARM_COMMAND_RE.fullmatch(command)
    return bool(m) and int(m.group(1)) <= ALARM_MAX_SLEEP_SECONDS
