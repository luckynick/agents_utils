#!/usr/bin/env python3
"""claude-usage-guard: PreToolUse gate.

Registered as a PreToolUse hook. Reads the usage snapshot persisted by
statusline.py; when any monitored rate-limit window is at/over the
threshold (default 90%) and has not yet reset, it denies the tool call
with a wind-down message. Denying every tool effectively pauses the
agent loop: the model can't act, is told exactly why and until when, and
the guard lifts automatically once the window reset time passes (the
next allowed tool call just proceeds).

Why PreToolUse and not Stop: blocking in a Stop hook *prevents stopping*
(forces the agent to continue) — the opposite of pausing.

Workflows (the Workflow tool's multi-agent runs) get these extras:
  * a new workflow is refused when a window is already within
    `workflow_min_headroom` of the threshold (a fan-out can burn that
    much in minutes); resuming an existing run is always allowed;
  * boundary pause: when the pause line is reached with agents in flight,
    the call is attributed to its agent by the payload's tool_use_id
    (found in exactly one transcript). An agent that was already running
    when the line was reached may finish — its result gets cached — while
    an agent started after that moment is denied without a placeholder,
    so it fails and re-runs on resume. Unattributable calls keep the plain
    protocol: return a placeholder carrying the pause sentinel
    (StructuredOutput stays allowed for that), never fabricate;
  * at/above `hard_ceiling` everything but `allow_tools` is denied;
  * the parent session's wind-down message and the auto-resume prompt
    name the interrupted run(s) and say to resume with resumeFromRunId;
  * while a run is in flight (or a boundary pause is on), a stale usage
    snapshot triggers one background probe so decisions use live numbers.

Two accounts under `cswap auto` (cswap_accounts.py, README "Two accounts"):
  * over the pause line but below the hard ceiling while another enabled
    account has room -> allowed (cswap switches within its interval);
  * a snapshot that predates cswap's last switch is judged on cswap's
    reading of the account active now;
  * all accounts full -> the pause names them and the alarm sleeps until
    the first one frees. No / stale cswap data -> one-account behaviour.

Never idle (never_idle: true in config.json; README "Never idle"; 2026-10-12):
  * room is judged per model scope (a Fable-weekly reading binds Fable work only) and per
    window age (a weekly window resetting within 12 h is used up to the hard ceiling);
  * over the line with an account that has room for every model in use, the guard
    switches itself (guard_switch.py) and allows the call;
  * a Workflow call needs the session's live sentinel (run_sentinel.py), runs one at a
    time machine-wide, and resumes pass the launch floor like launches;
  * at most max_agents_in_flight agents run; a limit event freezes the run (later agents
    are refused until it ends and is resumed) - a limit pauses a phase, never thins it;
  * every room refusal leaves a marker the sentinel wakes on.
Unconditional fixes of 2026-10-12: at the hard ceiling a finished result (StructuredOutput)
of an agent that was already running is kept (RC5); the pause text promises an auto-resume
fork only when the watcher will really fork the session (RC14).

Manual overrides (files in the guard dir, default ~/.claude/usage-guard/):
  touch pause  -> force-pause now, regardless of utilization
  touch off    -> disable the guard entirely
"""
from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from guard_common import (  # noqa: E402
    DEFAULT_CONFIG,
    OFF_FILE,
    ALARM_MAX_SLEEP_SECONDS,
    PAUSE_FILE,
    PROBE_LOG_FILE,
    SELF_SCHEDULE_TOOLS,
    attribute_call,
    clear_pause_episode,
    format_reset,
    guard_dir,
    is_alarm_command,
    load_config,
    load_paused_sessions,
    load_state,
    log_attribution,
    log_hook_payload,
    mark_self_scheduled,
    overloaded_windows_ctx,
    pause_episode,
    record_paused_session,
    should_spawn_probe,
    stamp_probe_spawn,
    watcher_alive,
    window_usage,
    workflow_context,
)
import account_stops  # noqa: E402
import cswap_accounts  # noqa: E402
import guard_common  # noqa: E402
import guard_switch  # noqa: E402
import never_idle  # noqa: E402
import scopes  # noqa: E402
import sentinels  # noqa: E402
import spend_check  # noqa: E402
import transcripts  # noqa: E402


def deny(reason: str) -> int:
    print(
        json.dumps(
            {
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "permissionDecision": "deny",
                    "permissionDecisionReason": reason,
                }
            }
        )
    )
    return 0


def allow(payload: dict, ctx: dict, tool_name: str, now: float) -> int:
    """Let the call through. A ScheduleWakeup/CronCreate let through for a
    session that is in the paused registry means the session will wake
    itself: mark it so the auto-resume watcher does not fork it too."""
    if tool_name in SELF_SCHEDULE_TOOLS or tool_name == "Bash-sentinel":
        try:
            session_id = ctx.get("session_id") or payload.get("session_id")
            if session_id:
                mark_self_scheduled(str(session_id), tool_name, now)
        except Exception as exc:  # noqa: BLE001 - bookkeeping never blocks
            print(f"usage-guard: self-schedule mark failed: {exc}", file=sys.stderr)
    return 0


def spend_refusal(payload: dict, tool_name: str, tool_input: dict, cfg: dict) -> str | None:
    """The spend gate (spend_check.py, config "spend_gate"): asked only where the guard would let a Workflow
    call through. None = let it through. "off" runs nothing; a failure inside the check lets the call
    through under "warn" and refuses it under "enforce" (never a silent pass there)."""
    if tool_name != "Workflow" or spend_check.mode(cfg) == "off":
        return None
    try:
        return spend_check.refusal(tool_input, cfg, payload.get("cwd"), payload.get("session_id"))
    except Exception as exc:  # noqa: BLE001 - judged by the mode below
        if spend_check.mode(cfg) == "warn":
            print(f"usage-guard: spend check failed: {exc}", file=sys.stderr)
            return None
        return (f"usage-guard: spend gate (config spend_gate {spend_check.mode(cfg)!r}) could not check this "
                f"Workflow call ({exc.__class__.__name__}: {exc}), so it is refused.")


def _sentinel(cfg: dict) -> str:
    return str(cfg.get("pause_sentinel") or DEFAULT_CONFIG["pause_sentinel"])


def _hard_ceiling_pct(cfg: dict) -> float:
    try:
        return float(cfg.get("hard_ceiling", DEFAULT_CONFIG["hard_ceiling"])) * 100.0
    except (TypeError, ValueError):
        return float(DEFAULT_CONFIG["hard_ceiling"]) * 100.0


def subagent_wind_down(cfg: dict, ctx: dict, hard: bool = False) -> str:
    """What a paused subagent should do: stop, and hand back a placeholder
    the orchestrating script can recognise (not possible at the hard
    ceiling, where StructuredOutput is denied too)."""
    who = (
        f"You are a workflow subagent (run {ctx.get('run_id')})"
        if ctx.get("is_workflow_subagent")
        else "You are a subagent"
    )
    if hard:
        return (
            f"{who}. The hard ceiling is reached: every tool call is denied except "
            "StructuredOutput with a FINISHED result. Stop working now: do not retry "
            "tools, do not write files, do not fabricate findings or results. If your "
            "task is already done and your real result is ready, call StructuredOutput "
            "once with it; never hand back a placeholder (it would be cached and replayed "
            "as your answer). Otherwise reply with the single line "
            f"'{_sentinel(cfg)}' and end your turn; you re-run when the work resumes."
        )
    return (
        f"{who}. Stop working now: do not retry tools, do not write files, do "
        "not fabricate findings or results. If your task requires a "
        "StructuredOutput result, call it ONCE with every required field set "
        f"to a placeholder of the right type — strings '{_sentinel(cfg)}', "
        "numbers 0, booleans false, arrays and objects empty — and, where "
        "extra fields are allowed, \"status\": \"paused\". StructuredOutput is "
        "allowed while paused. Otherwise reply with the single line "
        f"'{_sentinel(cfg)}'. Then end your turn."
    )


def new_agent_wind_down(cfg: dict, attribution: dict, episode: dict) -> str:
    """For an agent started AFTER the pause line was reached: it is new
    work, not an in-flight result, so it must fail cleanly (no placeholder,
    which would be cached and replayed) and re-run when the run resumes."""
    started = time.strftime("%H:%M:%S", time.localtime(float(episode.get("started_at", time.time()))))
    who = (
        f"a workflow subagent of run {attribution['run_id']}"
        if attribution.get("run_id")
        else "a subagent"
    )
    return (
        f"You are a NEW agent: {who} that started after the pause line was "
        f"reached (at {started}). Agents that were already running at that "
        "moment are being allowed to finish; agents started after it are not. "
        "Stop now: do not retry tools, do not write files, do not fabricate "
        "findings or results, and do NOT call StructuredOutput or hand "
        "back a placeholder result — a result would be cached and replayed as "
        "your answer when the workflow is resumed, whereas an agent that ends "
        "without one is recorded as failed and simply re-runs from scratch on "
        "resume. Then end your turn; your only output may be the single line "
        f"'{_sentinel(cfg)}'."
    )


def role_message(cfg: dict, ctx: dict, parent_text: str, hard: bool = False) -> str:
    """Pick the wind-down text for the caller's role. A call attributed to a
    subagent by its transcript path gets the subagent protocol; when the
    session merely has subagents in flight (the usual case — the payload
    does not say who is calling) both roles are addressed."""
    if ctx.get("is_subagent"):
        return subagent_wind_down(cfg, ctx, hard)
    if ctx.get("has_subagent_activity"):
        return (
            "This session has subagents or workflow runs in flight and the "
            "guard cannot tell which of them is making this call, so read the "
            "part that applies to you. IF YOU ARE A SUBAGENT: "
            + subagent_wind_down(cfg, ctx, hard)
            + " IF YOU ARE THE PARENT SESSION: "
            + parent_text
        )
    return parent_text


def workflow_addendum(cfg: dict, ctx: dict) -> str:
    runs = ctx.get("live_runs") or []
    if not runs:
        return ""
    parts = []
    for r in runs:
        script = r.get("script_path") or "script path in the Workflow tool result"
        parts.append(
            f"{r['run_id']} ({r.get('agents_done', '?')} of {r.get('agents_started', '?')} "
            f"agents completed; script {script})"
        )
    return (
        " Workflow run(s) in flight: " + "; ".join(parts) + ". Their agents are "
        "being denied too and will return nothing or placeholders containing "
        f"'{_sentinel(cfg)}' — do not treat those as findings. Record the run "
        "id(s) and script path(s) in your handoff; on resume continue with "
        "Workflow({scriptPath, resumeFromRunId}) after a small edit to each "
        "paused agent's prompt (so its cached placeholder is discarded), "
        "never a fresh launch."
    )


ALARM_MARGIN_SECONDS = 90   # wake this long after the reset, once the probe has seen it


def alarm_instruction(over: list, now: float, wake_at: float | None = None) -> str:
    """For a paused parent that nothing else will wake: the exact alarm
    command the gate lets through (guard_common.ALARM_COMMAND_RE), sleeping
    until just after the last over-window resets — or, with cswap, until
    `wake_at` (the moment the first account frees, or a cswap switch is due)
    — capped at one window."""
    resets = [r for _, _, r in over if isinstance(r, (int, float))]
    if isinstance(wake_at, (int, float)):
        wanted = wake_at - now + ALARM_MARGIN_SECONDS
    else:
        wanted = (max(resets) - now if resets else ALARM_MAX_SLEEP_SECONDS) + ALARM_MARGIN_SECONDS
    seconds = int(max(60, min(wanted, ALARM_MAX_SLEEP_SECONDS)))
    command = f"# usage-guard-alarm\npython3 -c \"import time; time.sleep({seconds}); print('alarm')\""
    return (
        "Nothing else will wake this session, so BEFORE you stop, start this "
        "alarm with the Bash tool and run_in_background: true. It is the one "
        "command the guard lets through while paused, it costs no tokens while "
        "it sleeps, and its ending gives this session a turn just after the "
        "reset:\n" + command + "\n"
        + ("It is capped at five hours, so if the window has not reset when it "
           "fires, start another the same way. " if wanted > ALARM_MAX_SLEEP_SECONDS else "")
        + "Then write a brief handoff summary of where the work stands and stop; "
        "when the alarm fires, check the window and resume the work."
    )


def headroom_refusal(cfg: dict, state: dict | None, tool_input: dict, now: float) -> str | None:
    """Reason to refuse STARTING a workflow, or None. Resumes are exempt."""
    try:
        headroom = float(cfg.get("workflow_min_headroom", DEFAULT_CONFIG["workflow_min_headroom"]))
    except (TypeError, ValueError):
        return None
    if headroom <= 0:
        return None
    if isinstance(tool_input, dict) and tool_input.get("resumeFromRunId"):
        return None
    threshold_pct = float(cfg.get("threshold", 0.90)) * 100.0
    limit_pct = threshold_pct - headroom * 100.0
    tight = [(n, p, r) for n, p, r in window_usage(state, cfg, now) if p >= limit_pct]
    if not tight:
        return None
    detail = "; ".join(
        f"{n} at {p:.1f}% ({format_reset(r, now)})" for n, p, r in tight
    )
    return (
        f"usage-guard: not enough headroom to START a workflow — {detail}. "
        f"The pause threshold is {threshold_pct:.0f}% and a workflow fan-out "
        f"needs {headroom * 100:.0f}% of headroom, so launches are refused at "
        f"or above {limit_pct:.0f}%. Other tools still work. Options: run the "
        "task without a workflow (single agents or inline), wait for the "
        "reset, resume an existing run with resumeFromRunId (always allowed), "
        "or lower workflow_min_headroom in the guard config."
    )


def _spawn_probe(d: Path, reason: str) -> None:
    """One detached usage_probe.py run, output to probe.log (tagged [gate])."""
    stamp_probe_spawn(reason)
    logf = open(d / PROBE_LOG_FILE, "a")
    logf.write(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] [gate] probe ({reason})\n")
    logf.flush()
    subprocess.Popen(
        [sys.executable, str(Path(__file__).resolve().parent / "usage_probe.py"), "--tag", "[gate]"],
        stdin=subprocess.DEVNULL,
        stdout=logf,
        stderr=logf,
        start_new_session=True,
    )


def post_episode_agent(attribution: dict | None, episode: dict | None) -> bool:
    """True only for a call attributed to an agent (workflow or plain) that started at or
    after the pause episode began: new work. Unattributed calls are never new work (an
    attribution miss must not throw a finished result away)."""
    if not attribution or attribution.get("kind") not in ("workflow", "plain") or not episode:
        return False
    started_at = attribution.get("started_at")
    return isinstance(started_at, (int, float)) and started_at >= float(episode.get("started_at", 0.0))


def watcher_will_fork(payload: dict, ctx: dict, cfg: dict) -> bool:
    """Whether resume_watcher.py will fork this (just registered) paused session - the
    same rules the watcher applies (sentinels.watcher_skip_reason), so the pause text
    never promises a fork the watcher then skips (RC14)."""
    session_id = ctx.get("session_id") or payload.get("session_id")
    if not session_id:
        return False
    entry = load_paused_sessions().get(str(session_id))
    if not isinstance(entry, dict):
        return False
    return sentinels.watcher_skip_reason(str(session_id), entry, cfg) is None


def _register_pause(payload: dict, over: list, ctx: dict, cfg: dict) -> bool:
    """Record the paused session and make sure a watcher is running. True
    when the session will be auto-resumed."""
    auto_resume = bool(cfg.get("auto_resume")) and bool(ctx.get("session_id"))
    if not auto_resume:
        return False
    try:
        record_paused_session(payload, over, ctx)
        if not watcher_alive():
            subprocess.Popen(
                [sys.executable, str(Path(__file__).resolve().parent / "resume_watcher.py")],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
    except OSError as exc:
        print(f"usage-guard: watcher spawn failed: {exc}", file=sys.stderr)
        return False
    return True


# ---------------------------------------------------------------------------
# Never idle (README "Never idle"; never_idle.py). With never_idle on, room is judged per
# model scope and per window age (scopes.py), the guard switches accounts itself
# (guard_switch.py), a Workflow call needs the session's live sentinel (run_sentinel.py)
# and runs one at a time, a fan-out is capped, and a limit event freezes the run.
# ---------------------------------------------------------------------------

def sentinel_arm(payload: dict, tool_input: dict, ctx: dict, cfg: dict, now: float) -> int:
    """The sentinel's arm shape: allowed in any state for the session's own sentinel only."""
    attribution = None
    if ctx.get("has_subagent_activity") and payload.get("tool_use_id"):
        try:
            attribution = attribute_call(payload, ctx, cfg, now)
        except Exception:  # noqa: BLE001 - attribution never blocks
            attribution = None
    sid = ctx.get("session_id") or payload.get("session_id")
    problem = sentinels.arm_problem(payload, tool_input, ctx, cfg, attribution)
    if problem:
        sentinels.log_decision("deny-sentinel-shape", "Bash", sid, cfg, problem.split(" - ", 1)[-1][:160])
        return deny(problem)
    parsed = sentinels.parse_arm(tool_input.get("command")) or {}
    sentinels.log_decision("allow-backstop" if parsed.get("backstop") else "allow-sentinel", "Bash", sid, cfg)
    return allow(payload, ctx, "Bash-sentinel", now)


def _apply_log_limits(cfg: dict) -> None:
    """A limit night must survive in attribution.log (RC14: 1500 lines were gone by noon)."""
    guard_common.ATTRIBUTION_LOG_MAX_BYTES = int(never_idle.number(cfg, "attribution_log_max_bytes"))
    guard_common.ATTRIBUTION_LOG_KEEP_LINES = int(never_idle.number(cfg, "attribution_log_keep_lines"))


def _stop_rules(cfg: dict) -> str:
    return ("Stop now: do not retry tools, do not write files, do not fabricate findings or results, and do "
            "NOT call StructuredOutput or hand back a placeholder result - a result would be cached and replayed "
            "as your answer when the workflow is resumed, whereas an agent that ends without one is recorded as "
            "failed and simply re-runs on resume. Then end your turn; your only output may be the single line "
            f"'{_sentinel(cfg)}'.")


def batch_wind_down(cfg: dict, attribution: dict, index: int, cap: int, what: str) -> str:
    return (f"You are a NEW agent: workflow subagent of run {attribution.get('run_id')}, number {index + 1} in "
            f"flight, and the guard runs at most {cap} agents at once ({what}; the parent passes args.batch from "
            "room.py --batch). " + _stop_rules(cfg))


def frozen_wind_down(cfg: dict, attribution: dict, at: float, reason: str) -> str:
    when = time.strftime("%H:%M:%S", time.localtime(at))
    return (f"You are a NEW agent: a workflow subagent of run {attribution.get('run_id')} that started after a "
            f"usage-limit event in this run at {when} ({reason}). A limit pauses the whole phase; it never thins it "
            "(no re-run on another model, no skipping an agent): the run ends, the session's sentinel wakes it when "
            "an account has room, and the run resumes from cache. " + _stop_rules(cfg))


def _freeze(attribution: dict | None, at: float, reason: str, cfg: dict) -> None:
    if (never_idle.setting(cfg, "freeze_run_on_limit") and attribution
            and attribution.get("kind") == "workflow" and attribution.get("run_id")):
        sentinels.freeze_run(str(attribution["run_id"]), at, reason)


def _frozen_for(attribution: dict, session_dir: str, cfg: dict) -> tuple | None:
    """(freeze time, reason) when this agent of a run started after a limit event of the run's
    current incarnation, else None."""
    if not never_idle.setting(cfg, "freeze_run_on_limit"):
        return None
    run_id = str(attribution["run_id"])
    started = attribution.get("started_at")
    since = transcripts.incarnation_start(session_dir, run_id)
    at, reason = None, None
    freeze = sentinels.load_freezes().get(run_id)
    if freeze and float(freeze.get("at", 0.0)) >= since:
        at, reason = float(freeze["at"]), str(freeze.get("reason") or "a limit event")
    death = transcripts.run_limit_death(session_dir, run_id, since)
    if death and (at is None or death["at"] < at):
        at = death["at"]
        reason = f"agent {death['agent']} died on a usage limit - " + transcripts.describe_limit(
            death["entry"], transcripts.last_model(death["path"], 65536), None)
        sentinels.freeze_run(run_id, at, reason)
    if at is None or not isinstance(started, (int, float)) or started <= at:
        return None
    return at, reason


def _flight(ctx: dict, session_dir: str) -> list:
    """The session's workflow agents in flight, ranked by start time - ties (a phase's agents start in
    the same millisecond) in launch order, the journal's: rows (start, run index, order, file name, run id)."""
    flight = []
    runs = sorted(ctx.get("live_runs") or [], key=lambda r: str(r["run_id"]))
    for run_index, run in enumerate(runs):
        for order, (_aid, t, path) in enumerate(transcripts.agents_in_flight(session_dir, run["run_id"])):
            flight.append((float(t) if isinstance(t, (int, float)) else float("inf"), run_index, order, path.name,
                           str(run["run_id"])))
    flight.sort()
    return flight


def _rank(rows: list, attribution: dict) -> int:
    """The calling agent's place among `rows` (_flight), 0 first."""
    me = Path(str(attribution.get("agent_file") or "")).name
    names = [x[3] for x in rows]
    return names.index(me) if me in names else sum(1 for x in rows if x[0] <= float(attribution["started_at"]))


def room_wind_down(cfg: dict, attribution: dict, agents: int, short: list, room) -> str:
    where = "; ".join(f"{scopes.label(w.name, room)} at {w.pct:.0f}%" for w in short)
    account = scopes.account_of(short)
    return (f"You are a NEW agent: workflow subagent of run {attribution.get('run_id')}, number {agents} in flight, "
            f"and no account keeps room for {agents} agent(s) under the research cap ({where}; one agent takes "
            f"~{scopes.agent_cost('five_hour', cfg, account):g} points of a five-hour and "
            f"~{scopes.agent_cost('seven_day', cfg, account):g} "
            "of a weekly window, and the rest above the cap is the owner's). The run ends after the agents before you; "
            "the session's sentinel resumes it when an account has room. " + _stop_rules(cfg))


def _agents_elsewhere(session_dir: str, cfg: dict, now: float) -> int:
    """With more than one run at a time (max_runs_at_a_time): the workflow agents in flight in the other
    sessions' runs. They draw on the same windows, so an agent's admission keeps room for them too."""
    if sentinels.max_runs(cfg) <= 1:
        return 0
    dirs = {e.get("session_id"): e.get("session_dir") for e in sentinels.all_entries()}
    count = 0
    for row in sentinels.runs_in_flight(cfg, now, claims=False):
        other = dirs.get(row.get("session_id"))
        if other and str(other) != str(session_dir):
            count += len(transcripts.agents_in_flight(other, str(row["run_id"])))
    return count


def _admission(tool_name: str, attribution: dict, ctx: dict, session_dir: str, windows: list, room, models,
               target_models, cfg: dict, now: float, switching: bool) -> tuple | None:
    """Under the research cap (scopes.cap_pct) a workflow agent's FIRST tool call is its admission (owner,
    2026-10-29: research up to the cap on both accounts, the switch progressing smoothly until both are
    used up): it starts when the active account keeps room under the cap for it and for its run's agents
    in flight before it (scopes.room_for) - else on another account where they all fit, which the guard
    switches to - else not at all. ("switch", target, agents) / ("refuse", agents, short windows) / None
    (admitted on the active account, or not this call's question). A finished result (subagent_allow_tools)
    is never held back."""
    if (scopes.cap_pct(cfg) is None or tool_name in (cfg.get("subagent_allow_tools") or [])
            or not isinstance(attribution.get("started_at"), (int, float))
            or not transcripts.first_tool_call(attribution.get("agent_file"))):
        return None
    run_id = str(attribution.get("run_id") or "")
    agents = _rank([x for x in _flight(ctx, session_dir) if x[4] == run_id], attribution) + 1
    agents += _agents_elsewhere(session_dir, cfg, now)
    short = [w for w in windows if scopes.applies(w.name, models) and not scopes.room_for(w, cfg, agents)]
    if not short:
        return None
    target = scopes.standby(room, target_models, cfg, True, now, agents=agents) if switching else None
    return ("switch", target, agents) if target is not None else ("refuse", agents, short)


def _batch_overflow(attribution: dict, ctx: dict, session_dir: str, cfg: dict) -> tuple | None:
    """(rank, cap, what) when the calling agent is beyond max_agents_in_flight - the session's agents
    in flight ranked by start time, ties (a phase's agents start in the same millisecond, 2026-10-11
    05:51:14.026) in launch order, the journal's (verify round 1, F2) - or beyond the batch the gate
    let its run start with (sentinels.run_batch: the weekly band's one batch, or the call's
    args.batch; verify round 2, tests F1), ranked the same way within the run."""
    cap = int(never_idle.number(cfg, "max_agents_in_flight"))
    started = attribution.get("started_at")
    if not isinstance(started, (int, float)):
        return None
    flight = _flight(ctx, session_dir)

    def rank_in(rows: list) -> int:
        return _rank(rows, attribution)

    run_id = str(attribution.get("run_id") or "")
    batch = sentinels.run_batch(session_dir, run_id, cfg) if run_id else None
    if batch:
        rank = rank_in([x for x in flight if x[4] == run_id])
        if rank >= batch:
            return rank, batch, (f"the batch of {batch} the guard let run {run_id} start with (the weekly band's one "
                                 "batch, or the call's args.batch)")
    if cap <= 0:
        return None
    rank = rank_in(flight)
    return (rank, cap, f"max_agents_in_flight {cap}: a wider fan-out empties a five-hour window before one phase "
                       "completes") if rank >= cap else None


def _one_run_block(tool_input: dict, ctx: dict, sid, cfg: dict, now: float) -> dict | None:
    """The run in flight that keeps this Workflow call from starting (one run at a time), or None.
    Calls the gate allowed whose run has not written yet are checked at the allow, under a lock
    (sentinels.claim_workflow)."""
    if not never_idle.setting(cfg, "one_run_at_a_time"):
        return None
    resume = tool_input.get("resumeFromRunId")
    mine = [r for r in ctx.get("live_runs") or [] if r["run_id"] != resume]
    if mine:
        entry = sentinels.load_entry(sid) or {}
        return {"session_id": sid, "pid": entry.get("pid"), "state": entry.get("state"), "run_id": mine[0]["run_id"],
                "last_activity": mine[0].get("last_activity"), "status": mine[0].get("status")}
    quiet = sentinels.unended_runs(ctx.get("session_dir"), cfg, now)
    if resume:
        # the run to resume has no end yet: it may still be running (an agent inside a long tool call
        # writes nothing until the call returns) - a resume would start a second copy of it (verify
        # round 2, refute F3)
        same = [r for r in quiet if r["run_id"] == resume]
        if same:
            return {"session_id": sid, "run_id": resume, "unended": same[0], "last_activity": same[0]["last_activity"]}
    # another run of this session, or of any session, that may still be running counts as in flight
    # (one run at a time machine-wide; verify round 3, refute F2)
    entry = sentinels.load_entry(sid) or {}
    other = [r for r in quiet if r["run_id"] != resume]
    if other:
        return {"session_id": sid, "pid": entry.get("pid"), "state": entry.get("state"), "run_id": other[0]["run_id"],
                "last_activity": other[0]["last_activity"], "status": "may still be running", "quiet": other[0]}
    # ... up to max_runs_at_a_time of them machine-wide (1: any other run blocks, the rule as it was)
    others = sentinels.runs_in_flight(cfg, now, exclude_session=sid, claims=False)
    return others[0] if len(others) >= sentinels.max_runs(cfg) else None


def _run_rule(cfg: dict) -> str:
    """How a refusal names the rule: one run at a time, or the limit of max_runs_at_a_time."""
    limit = sentinels.max_runs(cfg)
    if limit <= 1:
        return "usage-guard: one workflow run at a time (owner, 2026-10-11)"
    return (f"usage-guard: at most {limit} workflow runs at a time, one per session (max_runs_at_a_time; owner, "
            "2026-12-28)")


def one_run_text(block: dict, cfg: dict, now: float) -> str:
    if block.get("unended"):
        stale = never_idle.number(cfg, "sentinel_stale_run_seconds")
        lifts = time.strftime("%a %H:%M", time.localtime(float(block["last_activity"]) + stale))
        return (f"usage-guard: run {block['run_id']} may still be running - "
                + sentinels.unended_text(block["unended"], cfg)
                + ". An agent inside a long tool call (a test suite, a long build) writes nothing until the call returns, "
                "and resuming the run now would start a second copy of it. Do not resume it: its end is the event - "
                "its Workflow notification, or your sentinel, which wakes you when it ends"
                + (" or that Claude Code process exits (the guard does not time out a run whose process lives)."
                   if block["unended"].get("host") == "alive" else
                   f" (a quiet run with a limit event in it counts as ended {stale / 60:.0f} min after its last write). "
                   f"If you know it is dead (its session crashed), the resume is let through from {lifts}."))
    if block.get("claim"):
        at, lapses = block.get("last_activity"), block.get("lapses_at")
        when = time.strftime("%H:%M:%S", time.localtime(float(at))) if isinstance(at, (int, float)) else "?"
        until = time.strftime("%H:%M:%S", time.localtime(float(lapses))) if isinstance(lapses, (int, float)) else "?"
        what = ("a new run" if block.get("run_id") in (None, "a new run")
                else f"a resume of run {block['run_id']}")
        return (_run_rule(cfg) + f" - a Workflow call of session "
                f"{block['session_id']} ({what}) was allowed at {when} and its run has not shown activity yet. "
                "Do not start another: this lifts as soon as that run writes (then its own end is the event), "
                f"its launch fails, or at {until}. Your sentinel wakes you when a run can start.")
    if block.get("quiet"):
        stale = never_idle.number(cfg, "sentinel_stale_run_seconds")
        lifts = time.strftime("%a %H:%M", time.localtime(float(block["last_activity"]) + stale))
        return (_run_rule(cfg) + f" - run {block['run_id']} of session "
                f"{block['session_id']} may still be running: " + sentinels.unended_text(block["quiet"], cfg)
                + ". An agent inside a long tool call (a test suite, a long build) writes nothing until the call "
                "returns, and its run fans out again then. Wait for it to end: its Workflow notification or your "
                "sentinel wakes you. "
                + ("The block lifts when that run ends or the Claude Code process it runs in exits."
                   if block["quiet"].get("host") == "alive" else
                   f"If its session is gone, the block lifts by itself at {lifts} ({stale / 60:.0f} min after its last "
                   "write; at once when the registry shows that session's process gone)")
                + f"; `python3 {sentinels.sentinel_script().parent}/room.py --sentinels` shows the registry.")
    last = block.get("last_activity")
    window = float(cfg.get("workflow_live_window_seconds", DEFAULT_CONFIG["workflow_live_window_seconds"]))
    lifts = (time.strftime("%H:%M", time.localtime(float(last) + window))
             if isinstance(last, (int, float)) else "unknown")
    seen = time.strftime("%H:%M:%S", time.localtime(float(last))) if isinstance(last, (int, float)) else "?"
    return (_run_rule(cfg) + f" - run {block['run_id']} of session "
            f"{block['session_id']} (sentinel pid {block.get('pid') or 'none'}, {block.get('state') or 'no sentinel'}) "
            f"is in flight (last activity {seen}). Wait for it to end: its Workflow notification or your sentinel "
            "wakes you. If that run's session is gone, the block lifts by itself at "
            f"{lifts} ({window / 60:.0f} min after its last activity); `python3 {sentinels.sentinel_script().parent}"
            "/room.py --sentinels` shows the registry.")


def _cap_of(a, name: str, cfg: dict):
    """The research cap window `name` of assessment `a` was judged against: its account's (scopes.win_cap;
    the global cap when its account is unknown), or None when the cap is off."""
    w = next((w for w in a.applying if w.name == name), None)
    return scopes.win_cap(w, cfg) if w is not None else scopes.cap_pct(cfg)


def _applied_cap(a, cfg: dict):
    """The research cap the most-used window at its cap was stopped by (the cap of the active account's
    windows when none is listed)."""
    for name, _pct, _resets_at, _projected, line in a.over:
        cap = _cap_of(a, name, cfg)
        if cap is not None and abs(line - cap) < 0.01:
            return line
    return scopes.cap_pct(cfg, scopes.account_of(a.applying))


def _over_text(a, room, cfg: dict, now: float) -> str:
    parts = []
    for name, pct, resets_at, projected, line in a.over:
        text = f"{scopes.label(name, room)} at {pct:.1f}%"
        if projected > pct + 0.5:
            text += (f" (projected {projected:.0f}% within "
                     f"{cfg.get('workflow_pause_lead_seconds', DEFAULT_CONFIG['workflow_pause_lead_seconds'])} s)")
        text += f" ({format_reset(resets_at, now)})"
        cap = _cap_of(a, name, cfg)
        if cap is not None and abs(line - cap) < 0.01:
            text += f" - the research cap ({cap:.0f}%: autonomous work leaves the rest to the owner)"
        elif line >= scopes.hard_pct(cfg) - 0.01 and pct >= line and not scopes.is_scarce(
                scopes.Win(name, pct, resets_at), cfg, now):
            text += " - near its reset, so it is used up to the hard ceiling"
        elif line < a.line:
            text += f" - past the weekly reserve ({line:.0f}%: autonomous work leaves the rest to the owner)"
        parts.append(text)
    return "; ".join(parts)


def _parent_wake_text(payload: dict, ctx: dict, cfg: dict, free: dict | None, wake_at, auto: bool,
                      over3: list, now: float) -> str:
    sid = ctx.get("session_id") or payload.get("session_id")
    session_dir = ctx.get("session_dir")
    live = sentinels.live_entry(sid, cfg, now) if sentinels.valid_session_id(sid) else None
    when = ""
    if free:
        when = (f", at the latest around {time.strftime('%a %H:%M', time.localtime(float(free['at']) + ALARM_MARGIN_SECONDS))}"
                f" when account {free['account']} frees")
    if live is None and auto and watcher_will_fork(payload, ctx, cfg):
        return ("An auto-resume watcher is running: after the reset this session will be resumed automatically with "
                "a fresh prompt. Do not retry tool calls and do not poll. Write a brief handoff summary of where the "
                "work stands, then stop.")
    if live is not None:
        return (f"Your usage-guard sentinel (pid {live.get('pid')}) is armed: it wakes this session when an account "
                f"has room for this work{when}. Do not retry tool calls and do not poll; write a brief handoff "
                "summary of where the work stands and stop.")
    if session_dir and sentinels.valid_session_id(sid) and sentinels.armable(str(session_dir)):
        return ("Nothing will wake this session unless you arm its sentinel now (allowed while paused). "
                + sentinels.missing_arm_text(cfg, str(sid), str(session_dir), now, paused=True)
                + " Add --resume <run id> to the sentinel for each workflow run of this session you will resume. "
                "Then write a brief handoff summary of where the work stands and stop.")
    return alarm_instruction(over3, now, wake_at if wake_at is not None else (free or {}).get("at"))


def _never_idle_register_pause(payload: dict, over: list, ctx: dict, cfg: dict) -> bool:
    """_register_pause for the never-idle path: a session that can arm its sentinel is never registered
    for the auto-resume watcher - the sentinel wakes it in place, judged per model scope, while the
    watcher's legacy predicate cannot see a model's scoped allowance and forked a session paused on its
    Fable allowance at once, into the same wall (verify round 2, refute F2). The pause text hands such a
    session the --paused arm instead (_parent_wake_text)."""
    sid = ctx.get("session_id") or payload.get("session_id")
    session_dir = ctx.get("session_dir")
    if session_dir and sentinels.valid_session_id(sid) and sentinels.armable(str(session_dir)):
        return False
    return _register_pause(payload, over, ctx, cfg)


def _launch_batch(tool_input: dict, decision: str, windows: list, models, cfg: dict, now: float) -> int | None:
    """The batch a Workflow call the gate lets through may run (sentinels.run_batch): its args.batch,
    and in the weekly band at most the band's one batch (scopes.recommended_batch, room.py --batch)."""
    args = tool_input.get("args") if isinstance(tool_input.get("args"), dict) else {}
    asked = args.get("batch")
    batch = asked if isinstance(asked, int) and not isinstance(asked, bool) and asked >= 1 else None
    if decision == "allow-weekly-to-line":
        band = scopes.recommended_batch(windows, cfg, now, 1, models)[0]
        batch = min(batch, band) if batch else band
    return batch


def _note_run_deaths(session_dir: str, run_id: str, cfg: dict) -> None:
    """A resume's run had agents die on a model's weekly allowance: that allowance of the account
    they ran on counts as used up until cswap reads it again (scopes.record_scope_death; verify
    round 1, refute F2). Recorded before the room is read. Only deaths nobody recorded yet (the
    sentinel records them when the run ends), each on the account that made the call - never
    re-attributed to the account active at the resume (verify round 2, refute F4). Never raises."""
    try:
        deaths = transcripts.run_allowance_deaths(session_dir, run_id, skip_ids=set(scopes.load_noted_deaths()))
        if deaths:
            scopes.note_allowance_deaths(deaths, cfg)
    except Exception as exc:  # noqa: BLE001 - bookkeeping never blocks
        print(f"usage-guard: allowance-death note failed: {exc}", file=sys.stderr)


def never_idle_decide(payload: dict, tool_name: str, tool_input: dict, d: Path, cfg: dict, ctx: dict,
                      now: float) -> int:
    """The gate's decision with never_idle on (decision order: README "Never idle"):
    1. the run freeze and the batch cap, 2. the sentinel and one run at a time for a Workflow call -
    both in EVERY state (verify round 1: over the line with a switch target, and at the boundary
    pause, the gate used to return before them), then 3. the room."""
    has_activity = bool(ctx.get("has_subagent_activity"))
    sub_allow = bool(tool_name) and has_activity and tool_name in (cfg.get("subagent_allow_tools") or [])
    sid = ctx.get("session_id") or payload.get("session_id")
    session_dir = ctx.get("session_dir")
    is_wf = tool_name == "Workflow"
    resume_run = tool_input.get("resumeFromRunId") if is_wf else None
    resume_run = resume_run if isinstance(resume_run, str) and resume_run else None
    _apply_log_limits(cfg)

    if (d / PAUSE_FILE).exists():
        if sub_allow:
            return 0
        head = "usage-guard: manually paused (pause file present). "
        parent = ("Do not retry tool calls. Summarize the current state for the user and stop; the user resumes by "
                  f"deleting {d / PAUSE_FILE}." + workflow_addendum(cfg, ctx))
        return deny(head + role_message(cfg, ctx, parent))

    if resume_run and session_dir:
        _note_run_deaths(str(session_dir), resume_run, cfg)
    state = load_state()
    room = None
    try:
        room = scopes.load_room(cfg, now)
    except Exception as exc:  # noqa: BLE001 - cswap awareness never blocks
        print(f"usage-guard: cswap read failed: {exc}", file=sys.stderr)
    superseded = room is not None and room.superseded(state)
    windows = scopes.active_windows(state, room, cfg, now)

    attribution = None
    attributed = has_activity and bool(payload.get("tool_use_id"))
    if attributed:
        try:
            attribution = attribute_call(payload, ctx, cfg, now)
        except Exception as exc:  # noqa: BLE001 - attribution never blocks
            print(f"usage-guard: attribution failed: {exc}", file=sys.stderr)
    by_agent = bool(attribution) and attribution.get("kind") in ("workflow", "plain")
    # the session's own parent: attributed to the parent transcript, no subagent in flight, or a
    # call no agent transcript holds that names no agent (scopes.is_parent_call)
    by_parent = scopes.is_parent_call(payload, attribution, has_activity)

    def note(decision: str, detail: str = "") -> None:
        if attributed:
            log_attribution(payload, attribution, decision, cfg)
        if decision != "allow":
            sentinels.log_decision(decision, tool_name, sid, cfg, detail)

    try:
        models = scopes.caller_models(payload, tool_name, tool_input, ctx, attribution)
    except Exception:  # noqa: BLE001 - unknown models = every allowance binds
        models = None
    in_flight = bool(ctx.get("live_runs"))
    switching = guard_switch.switching_enabled(cfg, now)

    def in_use():
        try:
            return scopes.models_in_use(ctx, payload, models)
        except Exception:  # noqa: BLE001 - unknown = every model allowance must have room
            return None

    # The one predicate (scopes.verdict) the sentinel exits on, too: the room on the active
    # account, the guard's switch target, or - with guard switching off or held - cswap's own
    # standby (the rule before 2026-10-12), so the two can never disagree (critic must-fix 2).
    v = scopes.verdict("workflow" if is_wf else "call", windows, room, models, cfg, in_flight, now,
                       models_in_use=in_use if room is not None else scopes.SAME, switching=switching)
    a, target, target_models = v.assessment, v.standby, v.target_models
    boundary = (bool(a.over) and target is None and has_activity and not a.hard
                and bool(cfg.get("boundary_pause", DEFAULT_CONFIG["boundary_pause"])))
    try:
        if superseded and should_spawn_probe(cfg, state, ctx, now, require_live_run=False, check_age=False):
            _spawn_probe(d, f"account {room.active} is active since the snapshot")
        elif target is not None and should_spawn_probe(cfg, state, ctx, now, require_live_run=False):
            _spawn_probe(d, f"switch to account {target.number} expected")
        elif (not a.over or boundary) and should_spawn_probe(cfg, state, ctx, now):
            _spawn_probe(d, "workflow in flight, snapshot stale")
    except Exception as exc:  # noqa: BLE001 - a failed refresh never blocks
        print(f"usage-guard: probe spawn failed: {exc}", file=sys.stderr)

    if not a.over and state is None and cfg.get("fail_mode") == "closed":
        return deny("usage-guard: no usage data available (statusline capture has not run) and fail_mode is "
                    "'closed'. Tool calls are blocked until a usage snapshot exists. Tell the user to check that the "
                    "usage-guard statusline is installed and working.")

    # Pause episodes are kept per window (scopes.episode_for): a window's episode lives while ANY
    # work is over the line on it, so an Opus call below its own line no longer ends the episode
    # a Fable allowance at its line started.
    any_over = scopes.over_for_any(windows, cfg, in_flight, now)
    episode = None
    try:
        episode = scopes.episode_for(a.over, any_over, now, create=has_activity and bool(a.over))
    except Exception as exc:  # noqa: BLE001
        print(f"usage-guard: episode update failed: {exc}", file=sys.stderr)
    over3 = [(n, p, r) for n, p, r, _, _ in a.over]

    def pause(decision: str, hard: bool, switch_note: str = "", wake_at=None) -> int:
        reached = a.over[0][4] if a.over else a.line      # the most-used window's line (a reserve, maybe)
        head = (f"usage-guard: PAUSED - pause line {reached:.0f}% reached for {scopes.models_label(models)}: "
                f"{_over_text(a, room, cfg, now)}. ")
        if hard:
            capped = scopes.cap_pct(cfg) is not None and (in_flight or is_wf)
            head += (f"{'Research cap' if capped else 'Hard ceiling'} "
                     f"{_applied_cap(a, cfg) if capped else scopes.hard_pct(cfg):.0f}% reached: every tool call is denied, "
                     "except a finished result (StructuredOutput) of an agent that was already running. ")
        if room is not None:
            head += scopes.room_text(room, windows, models, cfg, in_flight, now, target_models) + " "
        head += switch_note
        free = scopes.first_free(room, a, target_models, cfg, in_flight, now)
        auto = _never_idle_register_pause(payload, over3, ctx, cfg)
        if not by_agent:
            # the sentinel's wake marker is the PARENT's: an agent's refusal ends in its run's end,
            # which wakes the session by itself, judged on that run's own work
            sentinels.write_denial(sid, decision, tool_name, resume_run, models, now)
        parent = _parent_wake_text(payload, ctx, cfg, free, wake_at, auto, over3, now)
        note(decision, "; ".join(f"{n} {p:.1f}%" for n, p, _r in over3))
        return deny(head + role_message(cfg, ctx, parent + workflow_addendum(cfg, ctx), hard=hard))

    def allowed(decision: str = "allow", detail: str = "") -> int:
        """Let the call through. A Workflow call takes its claim first (one run at a time: two calls
        in one message, judged before the first run writes - verify round 1, F3); a call of the
        parent clears its room refusal (it works again - refute F4). The spend gate goes first, so a
        launch it refuses takes no claim."""
        spend = spend_refusal(payload, tool_name, tool_input, cfg)
        if spend:
            note("deny-spend-gate", "no matching stamp, or the check failed")
            return deny(spend)
        if is_wf and never_idle.setting(cfg, "one_run_at_a_time"):
            block = sentinels.claim_workflow(str(sid), str(session_dir) if session_dir else None,
                                             payload.get("transcript_path"), resume_run, payload.get("tool_use_id"),
                                             cfg, now)
            if block:
                note("deny-one-run", f"blocked by {block['run_id']} of session {block['session_id']} (launching)")
                sentinels.write_denial(sid, "deny-one-run", tool_name, resume_run, models, now)
                return deny(one_run_text(block, cfg, now))
        if is_wf and session_dir:
            host = sentinels.find_session_process()        # the run starts or resumes inside this process
            sentinels.record_run_host(session_dir, resume_run, host,
                                      sentinels.process_started(host) if host else None, now,
                                      payload.get("transcript_path"), payload.get("tool_use_id"))
            batch = _launch_batch(tool_input, decision, windows, models, cfg, now)
            if batch:
                sentinels.record_run_batch(session_dir, resume_run, batch, now)
                detail = (detail + "; " if detail else "") + f"batch {batch}"
        if by_parent:
            sentinels.clear_denial(sid, now, workflow=is_wf)
        note(decision, detail)
        return allow(payload, ctx, tool_name, now)

    # --- 1. a limit pauses a phase, never thins it; at most max_agents_in_flight - in EVERY state --
    if attribution and attribution.get("kind") == "workflow" and attribution.get("run_id") and session_dir:
        frozen = _frozen_for(attribution, session_dir, cfg)
        if frozen:
            note("deny-new-agent-frozen", f"run {attribution['run_id']}")
            return deny("usage-guard: " + frozen_wind_down(cfg, attribution, frozen[0], frozen[1]))
        overflow = _batch_overflow(attribution, ctx, session_dir, cfg)
        if overflow:
            _freeze(attribution, now, f"an agent beyond the batch limit of {overflow[1]} was refused", cfg)
            note("deny-new-agent-batch", f"run {attribution['run_id']} agent #{overflow[0] + 1} (cap {overflow[1]})")
            return deny("usage-guard: " + batch_wind_down(cfg, attribution, overflow[0], overflow[1], overflow[2]))
        admission = _admission(tool_name, attribution, ctx, session_dir, windows, room, models, in_use(), cfg, now,
                               switching)
        if admission and admission[0] == "refuse":
            # frozen from just before its start: its own later calls are refused too (none is a first call)
            _freeze(attribution, float(attribution["started_at"]) - 0.001,
                    f"no account had room under the research cap for agent #{admission[1]}", cfg)
            note("deny-new-agent-room", f"run {attribution['run_id']} agent #{admission[1]}: "
                 + "; ".join(f"{w.name} {w.pct:.1f}%" for w in admission[2]))
            return deny("usage-guard: " + room_wind_down(cfg, attribution, admission[1], admission[2], room))
        if admission:
            res = guard_switch.request(admission[1].number, f"room for agent #{admission[2]} under the research cap "
                                       f"on account {admission[1].number}", in_use(), cfg, now)
            note("allow-admit-switch", f"run {attribution['run_id']} agent #{admission[2]}; target account "
                 f"{admission[1].number}" + ("" if res["requested"] else f" ({res['why']})"))

    # --- 2. what a Workflow call needs - in EVERY state ------------------------------------------
    required = never_idle.setting(cfg, "sentinel_required_for") or []
    if tool_name in required and session_dir and sentinels.valid_session_id(sid):
        if not sentinels.armable(session_dir):
            note("deny-sentinel-unarmable", str(session_dir))
            return deny(f"usage-guard: a {tool_name} call needs this session's usage-guard sentinel, and it cannot be "
                        f"armed: the session dir {session_dir} or the guard package {sentinels.sentinel_script().parent} "
                        "has a space or a shell character, which the arm shape refuses (it runs in every state, so "
                        "nothing may ride on it). The owner can run workflows without a sentinel by setting "
                        f'"sentinel_required_for": [] in {d / "config.json"} - then nothing wakes this session when a '
                        "run ends on a limit.")
        grace = never_idle.number(cfg, "sentinel_arm_grace_seconds")
        missing = sentinels.missing_arm_text(cfg, str(sid), str(session_dir), now,
                                             resume=[resume_run] if resume_run else (), grace=grace)
        if missing:
            both = sentinels.backstop_required(cfg)
            note("deny-sentinel-missing", "sentinel and/or backstop" if both else "sentinel")
            return deny(f"usage-guard: a {tool_name} call needs this session's usage-guard sentinel"
                        + (" and its backstop" if both else "") + " first - the background process whose exit wakes "
                        "this session when a run ends on a limit and an account has room again"
                        + (" (the backstop: once more, if that wake-up turn dies)" if both else "")
                        + " - without one, the runs of 2026-10-11 sat idle for hours. "
                        + missing + f" Then repeat this {tool_name} call.")
    if is_wf:
        block = _one_run_block(tool_input, ctx, sid, cfg, now)
        if block:
            note("deny-one-run", f"blocked by run {block['run_id']} of session {block['session_id']}")
            sentinels.write_denial(sid, "deny-one-run", tool_name, resume_run, models, now)
            return deny(one_run_text(block, cfg, now))

    # --- the hard ceiling: everything stops except finished results -----------------------
    if a.hard:
        if sub_allow and not post_episode_agent(attribution, episode):
            note("allow-structured-output-hard")
            return 0
        _freeze(attribution, now, "the hard ceiling was reached", cfg)
        switch_note, wake_at = "", None
        if target is not None and switching:
            res = guard_switch.request(target.number, f"hard ceiling on account {room.active}", target_models, cfg, now)
            pickup = never_idle.number(cfg, "sentinel_pickup_seconds")
            switch_note = (f"The guard is switching to account {target.number}, which has room "
                           f"({'requested' if res['requested'] else res['why']}); work continues there once the "
                           f"switch lands and Claude Code picks it up (~{pickup:.0f} s). ")
            wake_at = now + pickup
        return pause("deny-hard", True, switch_note, wake_at)

    # --- over the line: switch when an account has room, else the boundary pause ----------
    if a.over:
        if target is not None:
            detail = f"account {room.active} over for {scopes.models_label(models)}; target account {target.number}"
            if switching:
                res = guard_switch.request(target.number, f"line reached on account {room.active}", target_models,
                                           cfg, now)
                decision = "allow-standby-switch"
                detail += "" if res["requested"] else f" ({res['why']})"
            else:
                decision = "allow-standby"
                held = guard_switch.fight_active(cfg, now)
                if held:
                    detail += (f"; guard switching held: a switch to account {held.get('to')} was undone by cswap at "
                               f"{time.strftime('%H:%M', time.localtime(float(held['at'])))}, so cswap switches on its own")
            clear_pause_episode()
            return allowed(decision, detail)
        if boundary and episode and by_agent:
            if not post_episode_agent(attribution, episode):
                note("allow-inflight")
                return allow(payload, ctx, tool_name, now)
            _freeze(attribution, float(episode["started_at"]), "the pause line was reached", cfg)
            note("deny-new-agent")
            _never_idle_register_pause(payload, over3, ctx, cfg)
            head = (f"usage-guard: PAUSED - pause line {a.over[0][4]:.0f}% reached: {_over_text(a, room, cfg, now)}. ")
            return deny(head + new_agent_wind_down(cfg, attribution, episode))
        if sub_allow:
            note("allow-structured-output")
            return 0
        return pause("deny", False)

    # --- below the line ----------------------------------------------------------------------
    if is_wf and a.tight:
        if v.how in ("switch", "cswap") and target is not None:
            if switching:
                guard_switch.request(target.number, f"launch floor on account {room.active}", target_models,
                                     cfg, now)
            return allowed("allow-standby-launch", f"target account {target.number}")
        if v.ok and v.relaxed:
            # a scarce weekly between the floor and the workflow line, and no account has more room:
            # one batch (verify round 1, F1); the line still binds every call of the run
            return allowed("allow-weekly-to-line", "; ".join(
                f"{scopes.label(w.name, room)} {w.pct:.1f}%" for w in a.tight))
        if not v.ok:
            tight = "; ".join(f"{scopes.label(w.name, room)} at {w.pct:.1f}% ({format_reset(w.resets_at, now)})"
                              for w in a.tight)
            free = v.first_free                      # the moment the sentinel's verdict turns
            sentinels.write_denial(sid, "deny-headroom", tool_name, resume_run, models, now)
            note("deny-headroom", tight)
            live = sentinels.live_entry(sid, cfg, now)
            wake = (f" Your sentinel (pid {live.get('pid')}) wakes this session when this run can "
                    f"{'be resumed' if resume_run else 'start'} - do not retry and do not poll; stop." if live else
                    " " + sentinels.arm_call_text(cfg, str(sid), str(session_dir),
                                                  resume=[resume_run] if resume_run else ())
                    if session_dir and sentinels.armable(str(session_dir)) else "")
            cap = scopes.cap_pct(cfg, scopes.account_of(a.tight))
            why = (f"(the research cap is {cap:.0f}%, the rest is the owner's, and one agent takes "
                   f"~{scopes.agent_cost('five_hour', cfg, scopes.account_of(a.tight)):g} points of a five-hour and "
                   f"~{scopes.agent_cost('seven_day', cfg, scopes.account_of(a.tight)):g} of a weekly window: "
                   "a launch or resume needs room for one). "
                   if cap is not None else
                   f"(the launch floor is {a.floor:.0f}%"
                   + (f", {a.weekly_floor:.0f}% on a weekly window - the weekly reserve, which autonomous work "
                      "leaves to the owner" if a.weekly_floor is not None and a.weekly_floor < a.floor else "")
                   + ": a fan-out needs room for one batch, launches and resumes alike). ")
            return deny(f"usage-guard: not enough headroom to {'resume' if resume_run else 'start'} a workflow for "
                        f"{scopes.models_label(models)}: {tight} " + why
                        + (scopes.room_text(room, windows, models, cfg, in_flight, now, target_models) + " " if room else "")
                        + (f"Room returns around {time.strftime('%a %H:%M', time.localtime(free['at']))} "
                           f"(account {free['account']})." if free else "")
                        + wake)
    return allowed()


def main() -> int:
    try:
        payload = json.loads(sys.stdin.read())
    except ValueError:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    tool_name = payload.get("tool_name", "")
    tool_input = payload.get("tool_input") or {}

    d = guard_dir()
    if (d / OFF_FILE).exists():
        return 0

    cfg = load_config()
    now = time.time()
    ctx = workflow_context(payload, cfg, now)  # never raises
    if cfg.get("debug_payload"):
        try:
            log_hook_payload(payload, ctx)
        except Exception as exc:  # noqa: BLE001 - diagnostics never block
            print(f"usage-guard: payload log failed: {exc}", file=sys.stderr)

    if tool_name and tool_name in cfg.get("allow_tools", []):
        return allow(payload, ctx, tool_name, now)
    # The alarm sleeper: the one Bash shape a paused session may run so a
    # background command ending re-invokes it after the reset (see
    # guard_common.ALARM_COMMAND_RE). Marks the session self-scheduled.
    if (tool_name == "Bash" and cfg.get("alarm_allow", DEFAULT_CONFIG["alarm_allow"])
            and is_alarm_command(tool_input.get("command"))):
        return allow(payload, ctx, "Bash-alarm", now)
    # The run sentinel (run_sentinel.py): the second Bash shape a session may run in any
    # state, paused included - only its OWN sentinel, in the background, with the fixed
    # description (its exit is the session's wake-up; README "Never idle").
    if tool_name == "Bash" and sentinels.looks_like_arm(tool_input.get("command")):
        return sentinel_arm(payload, tool_input, ctx, cfg, now)
    if never_idle.enabled(cfg):
        return never_idle_decide(payload, tool_name, tool_input, d, cfg, ctx, now)
    has_activity = bool(ctx.get("has_subagent_activity"))
    # StructuredOutput is how a subagent hands back its result; the main
    # loop never calls it. While subagents are in flight the payload cannot
    # say who is calling, so it is allowed for the whole session — except
    # for an agent the boundary pause has identified as new, and at the
    # hard ceiling (both below).
    sub_allow = bool(tool_name) and has_activity and tool_name in (cfg.get("subagent_allow_tools") or [])

    if (d / PAUSE_FILE).exists():
        if sub_allow:
            return 0
        head = "usage-guard: manually paused (pause file present). "
        parent = (
            "Do not retry tool calls. Summarize the current state for the "
            f"user and stop; the user resumes by deleting {d / PAUSE_FILE}."
            + workflow_addendum(cfg, ctx)
        )
        return deny(head + role_message(cfg, ctx, parent))

    state = load_state()
    # Two accounts under `cswap auto` (cswap_accounts.py). No view (off,
    # files missing / unparsable) means the one-account behaviour throughout.
    view = None
    try:
        view = cswap_accounts.load_view(cfg, now)
    except Exception as exc:  # noqa: BLE001 - cswap awareness never blocks
        print(f"usage-guard: cswap read failed: {exc}", file=sys.stderr)
    # A snapshot captured before cswap's last switch (or stamped with another
    # account) describes the previous account: judge on cswap's fresh
    # reading of the account that is active now.
    superseded = view is not None and view.superseded(state)
    eval_state = state
    active_state = view.active_state(now) if superseded else None
    if superseded:
        eval_state = active_state or state
    # the run stop of the account the reading belongs to: the active one, unless the reading is a
    # superseded snapshot of an account that is no longer active (then unknown: the lowest stop)
    reading_account = view.active if view is not None and (not superseded or active_state) else None
    # handed over only when the installed guard_common takes it (an older one judges as it always did)
    by_account = {"account": reading_account} if account_stops.takes_account(overloaded_windows_ctx) else {}
    over_ctx = overloaded_windows_ctx(eval_state, cfg, ctx, now, **by_account)
    over = [(n, p, r) for n, p, r, _, _ in over_ctx]
    hard_pct = _hard_ceiling_pct(cfg)
    hard = any(pct >= hard_pct for _, pct, _, _, _ in over_ctx)
    # Over the pause line but below the hard ceiling while another account
    # has room: cswap moves there within its poll interval, so do not pause.
    standby = view.standby(now) if view is not None and over and not hard else None
    boundary = (bool(over_ctx) and standby is None and has_activity and not hard
                and bool(cfg.get("boundary_pause", DEFAULT_CONFIG["boundary_pause"])))

    # A workflow fan-out can move a window by tens of points between two
    # scheduled probes; refresh the snapshot in the background when stale.
    # During a boundary pause the in-flight agents keep burning, so the
    # refresh continues then too — the hard ceiling can only bind on fresh
    # numbers. A cswap switch (done or imminent) changes whose numbers the
    # probe sees, so it refreshes then too, workflow or not; a snapshot that
    # predates the switch is stale whatever its age. The stamp file
    # rate-limits every spawn. The probe's output goes to probe.log (tagged).
    try:
        if superseded and should_spawn_probe(cfg, state, ctx, now, require_live_run=False, check_age=False):
            _spawn_probe(d, f"cswap switched to account {view.active} after the snapshot")
        elif standby is not None and should_spawn_probe(cfg, state, ctx, now, require_live_run=False):
            _spawn_probe(d, f"cswap standby account {standby.number}, switch expected")
        elif (not over or boundary) and should_spawn_probe(cfg, state, ctx, now):
            _spawn_probe(d, "workflow in flight, snapshot stale")
    except Exception as exc:  # noqa: BLE001 - a failed refresh never blocks
        print(f"usage-guard: probe spawn failed: {exc}", file=sys.stderr)

    if not over and state is None and cfg.get("fail_mode") == "closed":
        return deny(
            "usage-guard: no usage data available (statusline capture has not "
            "run) and fail_mode is 'closed'. Tool calls are blocked until a "
            "usage snapshot exists. Tell the user to check that the "
            "usage-guard statusline is installed and working."
        )

    # Who is calling? Attempted whenever subagents are in flight (not only
    # while paused) so the attribution log shows hit/miss on live traffic.
    attribution = None
    attributed = has_activity and bool(payload.get("tool_use_id"))
    if attributed:
        try:
            attribution = attribute_call(payload, ctx, cfg, now)
        except Exception as exc:  # noqa: BLE001 - attribution never blocks
            print(f"usage-guard: attribution failed: {exc}", file=sys.stderr)
            attribution = None

    def note(decision: str) -> None:
        if attributed:
            log_attribution(payload, attribution, decision, cfg)

    if standby is not None:
        # Not paused: the pause (if one was on) is over, so agents started from
        # now on are not "new work after the pause line" for a later episode.
        clear_pause_episode()
        spend = spend_refusal(payload, tool_name, tool_input, cfg)
        if spend:
            note("deny-spend-gate")
            return deny(spend)
        note("allow-standby")
        cswap_accounts.log_decision("allow-standby", tool_name, view, standby, over)
        return allow(payload, ctx, tool_name, now)

    if not over:
        try:
            pause_episode(over_ctx, now, create=False)   # expires a stale episode
        except Exception as exc:  # noqa: BLE001
            print(f"usage-guard: episode check failed: {exc}", file=sys.stderr)
        if tool_name == "Workflow":
            reason = headroom_refusal(cfg, eval_state, tool_input, now)
            launch_standby = view.standby(now) if reason and view is not None else None
            if launch_standby is not None:
                # The fan-out would push this account over its line, but cswap
                # then moves it to an account with room.
                tight = [(n, p, r) for n, p, r in window_usage(eval_state, cfg, now)]
                spend = spend_refusal(payload, tool_name, tool_input, cfg)
                if spend:
                    note("deny-spend-gate")
                    return deny(spend)
                note("allow-standby")
                cswap_accounts.log_decision("allow-standby-launch", tool_name, view, launch_standby, tight)
                return allow(payload, ctx, tool_name, now)
            if reason:
                note("deny-headroom")
                return deny(reason)
        spend = spend_refusal(payload, tool_name, tool_input, cfg)
        if spend:
            note("deny-spend-gate")
            return deny(spend)
        note("allow")
        return allow(payload, ctx, tool_name, now)

    # --- the pause line is reached -----------------------------------------
    episode = None
    try:
        episode = pause_episode(over_ctx, now, create=has_activity)
    except Exception as exc:  # noqa: BLE001
        print(f"usage-guard: episode update failed: {exc}", file=sys.stderr)

    threshold_pct = over_ctx[0][4] if over_ctx else float(cfg.get("threshold", 0.90)) * 100.0
    detail = "; ".join(
        f"{name} at {pct:.1f}%"
        + (f" (projected {proj:.0f}% within {cfg.get('workflow_pause_lead_seconds', DEFAULT_CONFIG['workflow_pause_lead_seconds'])} s "
           f"at the current burn rate)" if proj > pct + 0.5 else "")
        + f" ({format_reset(resets_at, now)})"
        for name, pct, resets_at, proj, _ in over_ctx
    )
    if hard:
        detail += (f". Hard ceiling {hard_pct:.0f}% reached: every tool call is denied, except a "
                   "finished result (StructuredOutput) of an agent that was already running, "
                   "until the window resets")
    elif ctx.get("live_runs"):
        detail += (f". Workflow in flight, so the pause line is {threshold_pct:.0f}% on the projected reading "
                   "(a paused fan-out resumes from cache; a fan-out that hits the hard limit loses the phase)")
    # With cswap: when the pause will end is decided by the accounts, not by
    # the active account's reset alone.
    wake_at = None
    try:
        hard_standby = view.standby(now) if view is not None and hard else None
        full = view.all_full(over, now) if view is not None and hard_standby is None else None
        if hard_standby is not None:
            detail += cswap_accounts.standby_text(view, hard_standby)
            wake_at = now + cswap_accounts.SWITCH_WAIT_SECONDS
        elif full is not None:
            detail += cswap_accounts.all_full_text(view, full, now)
            wake_at = full["first_free_at"]
    except Exception as exc:  # noqa: BLE001 - message detail never blocks
        print(f"usage-guard: cswap detail failed: {exc}", file=sys.stderr)
    head = f"usage-guard: PAUSED — pause line {threshold_pct:.0f}% reached: {detail}. "

    if boundary and episode and attribution and attribution.get("kind") in ("workflow", "plain"):
        started_at = attribution.get("started_at")
        if isinstance(started_at, (int, float)) and started_at < float(episode["started_at"]):
            # An agent that was already running when the line was reached:
            # let it finish so its result is cached for the resume.
            note("allow-inflight")
            return allow(payload, ctx, tool_name, now)
        note("deny-new-agent")
        _register_pause(payload, over, ctx, cfg)
        return deny(head + new_agent_wind_down(cfg, attribution, episode))

    if sub_allow and not hard:
        note("allow-structured-output")
        return 0
    if sub_allow and hard and not post_episode_agent(attribution, episode):
        # RC5 (2026-10-11): a FINISHED result is kept at the hard ceiling too. The model
        # has already produced this call, so denying it saves nothing and throws away the
        # agent's work (56-77 min, three times). Only an agent identified as started
        # after the pause line is refused (its result would be new work).
        note("allow-structured-output-hard")
        return 0

    auto_resume = _register_pause(payload, over, ctx, cfg)
    # resume_watcher.py never forks a session with workflow runs in flight
    # (resumeFromRunId is same-session) unless configured to: promising an
    # automatic resume then leaves the session idle until someone returns.
    watcher_skips = bool(ctx.get("live_runs")) and cfg.get("auto_resume_with_workflows", "skip") != "fork"
    if auto_resume and watcher_will_fork(payload, ctx, cfg):
        tail = (
            "An auto-resume watcher is running: after the reset this session will "
            "be resumed automatically with a fresh prompt. Do not retry tool calls "
            "and do not poll. Write a brief handoff summary of where the work "
            "stands, then stop."
        )
    else:
        tail = (
            "Do not retry other tool calls; they will keep being denied until "
            + ("cswap moves to an account with room (see above; the guard lifts by itself then), "
               if wake_at is not None else
               "the window resets (the guard lifts automatically after the reset time), ")
            + "and no auto-resume will fork this session"
            + (" (workflow runs in flight can only be resumed from this session)" if watcher_skips else "")
            + ". "
            + (alarm_instruction(over, now, wake_at) if cfg.get("alarm_allow", DEFAULT_CONFIG["alarm_allow"]) else
               "It continues when the user returns to it. Wind down now: write a "
               "brief handoff summary of where the work stands for the user, then "
               "stop and wait.")
        )
    note("deny-hard" if hard else "deny")
    return deny(head + role_message(cfg, ctx, tail + workflow_addendum(cfg, ctx), hard=hard))


if __name__ == "__main__":
    sys.exit(main())
