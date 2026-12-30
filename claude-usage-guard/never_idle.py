"""claude-usage-guard: settings of the never-idle chain (sentinel, room per scope,
guard-driven switch, burst control). See the README section "Never idle".

These keys live here, not in guard_common.DEFAULT_CONFIG, so the live hook's shared module
does not change; a value in <guard dir>/config.json overrides the default as usual.
`never_idle` is the master switch: false (the code default) keeps the gate's behaviour of
before 2026-10-12; install_never_idle.py --install turns it on in the live config.

Python 3.9: the hook and the Bash tool run /usr/bin/python3 3.9.6.
"""
from __future__ import annotations

from pathlib import Path

DEFAULTS = {
    "never_idle": False,
    # --- the run sentinel (run_sentinel.py) ---------------------------------------------
    # Tools that need a live sentinel of the calling session before they run.
    "sentinel_required_for": ["Workflow"],
    # A registry entry whose heartbeat is older than this is not a live sentinel.
    "sentinel_stale_seconds": 180,
    "sentinel_poll_seconds": 30,
    # After a switch lands, wait this long (credential pickup) before the probe.
    "sentinel_pickup_seconds": 90,
    # A probe that did not confirm room is not retried sooner than this.
    "sentinel_probe_backoff_seconds": 300,
    # The probe is not a single point of failure (verification round 2, refute F1). A probe whose CLI
    # call worked (exit 0) but whose output carried no usage reading the parser knows (a CLI output
    # change) cannot get better by waiting: the sentinel wakes the session at once, on the room every
    # other reading shows. Probes that fail otherwise (timeout, an error exit: an outage, or the
    # account is exhausted) wake it once this many have failed in a row over at least this many
    # seconds while cswap's reading of the active account is fresh and the newer reading (snapshot or
    # cswap's: scopes.active_windows) shows room. Both reports name that reading and say the turn may die
    # and the backstop wakes the session again (verification round 3, refute F1).
    "sentinel_probe_fail_exit_count": 3,
    "sentinel_probe_fail_exit_seconds": 600,
    # A run with no end record that has written nothing for this long, and has a limit event in it (an
    # agent died on a usage limit) or a pause episode of a window its unfinished work draws on, started
    # by its last write, has ended (crashed or killed): the sentinel wakes the session for it. Before
    # that - or with no such event: an agent inside a long tool call writes nothing until the call
    # returns - it may still be running: the sentinel watches it, the gate refuses its resume
    # (verification round 2, refute F3) and, one run at a time, any other run's launch or resume in any
    # session while that session's process lives (verification round 3, refute F2 and F3). Much longer
    # than the gate's 30-min liveness heuristic (workflow_live_window_seconds).
    "sentinel_stale_run_seconds": 7200,
    # A COMPLETED run also reaches the parent as the Workflow notification; that turn writes its
    # first assistant entry only after the model's first block. Its fate decides (a working
    # entry: seen, no wake; an API error: wake at once); with no entry at all after this long,
    # the notification got no turn and the sentinel wakes the session.
    "sentinel_completed_grace_seconds": 300,
    # The gate waits up to this long for a just-armed sentinel to register (it takes ~0.2 s;
    # the arm and the Workflow call may come in one turn). Inside the hook's 10 s budget.
    "sentinel_arm_grace_seconds": 1.5,
    # The backstop (run_sentinel.py --backstop): a second zero-token process of the session, armed
    # once, that outlives the sentinel's wake-ups. A Workflow call needs a live one too. When the
    # sentinel woke the session and the session has had no usable turn since - the turn died (the
    # session had not picked up the switched account yet: 40 s - 6 min seen) or none came within
    # backstop_grace_seconds - it waits until backstop_settle_seconds after that wake-up and for
    # room, and wakes the session once more (verify round 1, F5).
    "sentinel_backstop": True,
    "backstop_grace_seconds": 300,
    "backstop_settle_seconds": 360,
    # What the arm itself carries (--resume <run>, --paused) is judged only this long after the arm:
    # the turn that armed the sentinel acts on it first (resumes the run - then the run is the event),
    # and if that turn dies before it does, the sentinel wakes the session after this hold.
    "sentinel_arm_hold_seconds": 120,
    # A session whose transcript was written within this many seconds is awake: the sentinel does
    # not wake it (its exit would only queue behind the turn) - e.g. the turn that armed it and is
    # about to resume the run the sentinel was told about (--resume); the run's activity then
    # makes it watch that run instead.
    "sentinel_quiet_seconds": 90,
    # Whether the arm call must carry run_in_background: true and the fixed description in its
    # tool_input. If a real arm is refused although the call carried them, the hook payload lacks
    # those fields (the refusal lists the keys it saw): set these false.
    "sentinel_require_background": True,
    "sentinel_require_description": True,
    # The Bash `description` the arm call must carry: a background exit reaches the session
    # only as `Background command "<description>" completed`, so this text is the
    # instruction the parent reads when it wakes.
    "sentinel_description": "usage-guard sentinel: when it completes, Read its output file and do what it says",
    # --- burst control --------------------------------------------------------------------
    # No Workflow call while a run of any session (the sentinel registry) is in flight.
    "one_run_at_a_time": True,
    # With one_run_at_a_time on: how many runs may be in flight machine-wide, still one per session
    # (owner, 2026-12-28: a second chat need not wait for the first chat's run). 1 is the rule as it
    # was. With more, the runs share the same windows: an agent's admission keeps room for the
    # agents in flight in every session (gate._admission); each run keeps its own
    # max_agents_in_flight.
    "max_runs_at_a_time": 1,
    # A Workflow call the gate allowed counts as a run in flight until a run of its session shows
    # activity after it, its tool result says it failed to launch, or this many seconds pass
    # (two Workflow calls in one message: the second hook may run before the first run writes).
    "workflow_claim_seconds": 120,
    # A workflow agent beyond this many in flight (by start time) is refused on its calls.
    # 0 disables. The Workflow tool runs min(16, CPUs - 2) = 6 at once on this Mac.
    "max_agents_in_flight": 4,
    # After a limit event in a run (an agent died on a usage limit, or the gate refused one
    # of its agents), every agent of that run started later is refused until the run has
    # ended and is resumed: a limit pauses a phase, it never thins it.
    "freeze_run_on_limit": True,
    # --- room per model scope -------------------------------------------------------------
    # A weekly window that resets within this many hours is not scarce: it is judged
    # against hard_ceiling only (its remaining points expire anyway).
    "weekly_near_reset_hours": 12,
    # Autonomous work (a workflow in flight, or a Workflow launch) stops at this share of a scarce
    # weekly window, so the owner keeps the rest of every weekly allowance for their own work
    # (2026-10-14: "I don't want limits to burn almost entirely"); the parent's own work with no
    # run in flight keeps the pause line. 0 turns it off.
    "weekly_reserve": 0.75,
    # The research cap (owner, 2026-10-29: "always maximize windows usage for research work, while leaving
    # 5% for other day to day chats (must be highly reliable cap)", on both accounts). Autonomous work - a
    # workflow in flight, or a Workflow launch - never takes any window of any account past this share, near
    # its reset or not: it stops for good at the cap less autonomous_cap_margin_points on the projected
    # reading (readings are whole percents, and a turn still runs after the stop); a new workflow agent
    # starts only where the cap leaves room for it and for its run's agents in flight before it, at the
    # batch_agent_* costs (gate admission, scopes.room_for), else on an account where they all fit; a launch
    # needs room for one agent; a switch target, room for the work it takes over. The weekly reserve and the
    # launch floor give way to it. 0 turns it off.
    "autonomous_cap": 0,
    "autonomous_cap_margin_points": 1.0,
    # A research cap of its own per cswap account number ({"2": 0.97}, since 2026-12-05: one account may
    # work further than the others): every window of that account is judged
    # against this share (less autonomous_cap_margin_points) instead of autonomous_cap. It never turns the cap
    # on or off (autonomous_cap does); an account not listed, a window whose account is unknown, or a value
    # that is not a number above 0 and at most 1: autonomous_cap (scopes.cap_pct).
    "account_autonomous_cap": {},
    # A scarce weekly window between the launch floor and the workflow line still lets a Workflow
    # launch or resume through when no account has more room for the work: room for one batch (a
    # weekly window moves ~3.5 points per agent; the line binds call by call, the boundary pause
    # lets the batch finish). The sentinel may switch to such an account to resume there. False:
    # the floor binds every scarce window (verify round 1: the 87% band kept work idle 2 h 41 min).
    "weekly_launch_to_line": True,
    # A switch target must sit below these on every window that applies to the work in use.
    "standby_five_hour_max": 80,
    "standby_weekly_max": 85,            # scarce weekly; also kept below the pause line - 3
    "standby_nonscarce_margin": 10,      # non-scarce weekly: below hard_ceiling - this
    # --- guard-driven switch (guard_switch.py) ----------------------------------------------
    "guard_switch": True,
    "guard_switch_cooldown_seconds": 180,
    "guard_switch_timeout_seconds": 60,
    # After a failed `cswap switch` (lock contention, a locked keychain), the next switch is asked
    # for no sooner than this (guard_switch.request: the gate's and the sentinel's requests alike;
    # verification round 2, tests F2: every gate call retried it).
    "guard_switch_retry_seconds": 60,
    # Watch this long after a switch for the active account going back (a daemon fight).
    "guard_switch_fight_seconds": 300,
    # After a fight, the guard does not switch for this long (cswap's own switching applies).
    "guard_switch_fight_hold_seconds": 1800,
    "cswap_bin": str(Path.home() / ".local" / "bin" / "cswap"),
    # --- batches (room.py --batch) -----------------------------------------------------------
    # Points one Fable-max agent takes of a five-hour / weekly window (forensics 2026-10-11:
    # ~1 five-hour point a minute for ~25 min; ~3.4 weekly points).
    "batch_agent_five_hour_points": 25.0,
    "batch_agent_weekly_points": 3.5,
    # How many times a base plan an account has, by cswap account number ({"2": 2.0}: account 2's plan is
    # twice the base, so one agent takes half the batch_agent_* points of its windows). An account not
    # listed, a window whose account is unknown, or a value that is not a positive number: 1 (the full cost).
    "account_plan_scale": {},
    # cswap account numbers whose plan has no five-hour limit (["2"]; since 2026-11-30 one plan has
    # none). Such an account's reading is complete with its weekly window alone; any other
    # account's reading without five_hour stays incomplete - no switch target (cswap_accounts.core_windows).
    "accounts_without_five_hour": [],
    # --- logs ---------------------------------------------------------------------------------
    "attribution_log_max_bytes": 8 * 1024 * 1024,
    "attribution_log_keep_lines": 20000,
    "never_idle_log_max_bytes": 4 * 1024 * 1024,
    "never_idle_log_keep_lines": 20000,
}

# API errors that mean "a usage limit refused this request" (transcript `apiError`).
LIMIT_ERRORS = frozenset({"usage_limit_reached", "model_requires_usage_credits"})


def setting(cfg: dict, key: str):
    """cfg[key] when the config sets it, else this module's default."""
    value = cfg.get(key) if isinstance(cfg, dict) else None
    return DEFAULTS[key] if value is None else value


def enabled(cfg: dict) -> bool:
    return bool(setting(cfg, "never_idle"))


def number(cfg: dict, key: str) -> float:
    try:
        return float(setting(cfg, key))
    except (TypeError, ValueError):
        return float(DEFAULTS[key])
