#!/usr/bin/env python3
"""claude-usage-guard: room per account per model scope - the parent's one command.

  room.py                          accounts, windows, which work each has room for, the
                                   running cswap daemon's mode, each account's run stop and
                                   research cap, live sentinels, last switch
  room.py --json                   the same as JSON
  room.py --batch [--stages N] [--models m1,m2]
                                   agents per batch for a fan-out (first line: the number) -
                                   pass it to the workflow as args.batch
  room.py --explain <run id> --session-dir <dir>
                                   why a run ended: its record and its agents' limit deaths,
                                   read from the transcripts (never the CLI's wording)
  room.py --sentinels [--clear-dead]
                                   the sentinel registry; --clear-dead marks dead entries
                                   "cleared" (the file stays: the watcher never forks them)
  room.py --lint <script.js>       flags patterns that thin a phase on a limit (exit 1)

Reads only: the guard dir, cswap's files (never `cswap list`, never credentials).
Python 3.9: the hook and the Bash tool run /usr/bin/python3 3.9.6.
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import account_stops  # noqa: E402
import guard_switch  # noqa: E402
import never_idle  # noqa: E402
import scopes  # noqa: E402
import sentinels  # noqa: E402
import transcripts  # noqa: E402
from guard_common import load_config, load_state  # noqa: E402

LINT_RULES = [
    ("soft(", "soft() swallows a failed agent: on a usage limit the phase then continues with fewer results "
              "(thinned) instead of pausing; let the run fail and resume it from cache"),
    ("(session model)", "re-running a failed agent on the session model runs it on the same exhausted account, "
                        "on another model (2026-10-11: a curator built from 2 of 11 generator outputs)"),
]


def _arg(argv: list, name: str, default=None):
    return argv[argv.index(name) + 1] if name in argv and argv.index(name) + 1 < len(argv) else default


def snapshot(cfg: dict, now: float) -> dict:
    room = scopes.load_room(cfg, now)
    windows = scopes.active_windows(load_state(), room, cfg, now)
    out = {"never_idle": never_idle.enabled(cfg), "active": room.active if room else None, "accounts": [],
           "daemon": room.daemon if room else None,
           "guard_switch": {"enabled": guard_switch.switching_enabled(cfg, now),
                            "last": guard_switch.last_switch(), "fight": guard_switch.fight_active(cfg, now)},
           "sentinels": sentinel_rows(cfg, now)}
    if room is None:
        out["accounts"].append({"number": "active", "active": True, "fresh": True, "problem": None,
                                "windows": [win_row(w, cfg, now) for w in windows], "room": None,
                                **stops(cfg, None)})
        return out
    for acct in room.ordered():
        ws = windows if acct.number == room.active else acct.live(now)
        row = {"number": acct.number, "active": acct.number == room.active,
               "fresh": acct.fresh(now, room.max_age), "problem": acct.problem,
               "windows": [win_row(w, cfg, now) for w in ws], **stops(cfg, acct.number),
               "room": scopes.room_by_class(room, acct, windows, cfg, False, now),
               "daemon_would_leave": None if acct.number == room.active else scopes.daemon_blocks(room, acct, now)}
        out["accounts"].append(row)
    return out


def stops(cfg: dict, account) -> dict:
    """Where work on `account` stops with a run in flight: its run stop (the pause line,
    account_workflow_threshold or workflow_threshold, never above threshold) and its research cap (None
    when off). An unknown account (None): the lowest run stop. Beside an older scopes.py whose line_pct
    takes no account: the line that scopes judges on."""
    by_account = (account,) if account_stops.takes_account(scopes.line_pct) else ()
    return {"run_stop": scopes.line_pct(cfg, True, *by_account), "research_cap": scopes.cap_pct(cfg, account)}


def stops_text(cfg: dict, room) -> str:
    """One line: each account's run stop and research cap (the lower of the two binds autonomous work)."""
    numbers = [a.number for a in room.ordered()] if room is not None else [None]
    parts = []
    for n in numbers:
        s = stops(cfg, n)
        cap = f" (research cap {scopes.pct_text(s['research_cap'])})" if s["research_cap"] is not None else ""
        parts.append(f"{'account ' + str(n) if n is not None else 'this account (unknown)'} pauses at "
                     f"{scopes.pct_text(s['run_stop'])}{cap}")
    return "with a workflow run in flight: " + "; ".join(parts)


def win_row(w, cfg: dict, now: float) -> dict:
    return {"name": w.name, "pct": w.pct, "resets_at": w.resets_at, "scarce": scopes.is_scarce(w, cfg, now)}


def sentinel_rows(cfg: dict, now: float) -> list:
    rows = []
    for role in ("sentinel", "backstop"):
        for e in sentinels.all_entries(role):
            alive = sentinels.pid_alive(e.get("pid"))
            hb = e.get("heartbeat_at")
            age = now - float(hb) if isinstance(hb, (int, float)) else None
            rows.append({"session_id": e.get("session_id"), "role": role, "pid": e.get("pid"),
                         "state": e.get("state"), "process": "alive" if alive else "dead",
                         "live": sentinels.entry_alive(e, cfg, now),
                         "heartbeat_age_s": round(age) if age is not None else None, "note": e.get("note"),
                         "wants": e.get("wants")})
    return rows


def waits_text(r: dict) -> str:
    """What a sentinel waits for: a live one that waits for nothing wakes nobody (2026-11-01: a --paused
    arm cleared by the session's own next call left the sentinel alive and watching, waiting for nothing)."""
    return "waiting for: " + ("; ".join(r.get("wants") or []) or "nothing (a run's end, a refusal or a dead turn of "
                                                                 "this session still wakes it; a reset alone does not)")


def plain(cfg: dict, now: float) -> str:
    room = scopes.load_room(cfg, now)
    windows = scopes.active_windows(load_state(), room, cfg, now)
    lines = [f"never_idle: {'on' if never_idle.enabled(cfg) else 'OFF'}"]
    if room is None:
        lines.append("cswap: no readable state (one-account view): "
                     + ", ".join(scopes.win_text(w, None, cfg, now) for w in windows))
    else:
        dm = room.daemon
        line = (f"cswap daemon: {dm['mode']} (threshold {dm['threshold']:.0f}%, autoswitch.model "
                f"{', '.join(dm['models']) or 'unset'}; from {dm['source']})")
        if dm["mode"] == "compat":
            line += (" - an account whose model allowance is used up is no switch target for other work while this "
                     "daemon runs; owner action: python3 claude-usage-guard/install_never_idle.py --apply-cswap, then "
                     "restart cswap auto, then install_never_idle.py --daemon-restarted")
        lines.append(line)
        lines.append(scopes.room_text(room, windows, None, cfg, False, now))
    lines.append(stops_text(cfg, room))
    last = guard_switch.last_switch()
    if last:
        lines.append(f"last guard switch: {last.get('from', '?')} -> {last.get('to')} {last.get('result')} at "
                     f"{time.strftime('%a %H:%M:%S', time.localtime(float(last.get('at', 0))))}"
                     + (f" ({last['why']})" if last.get("why") else ""))
    fight = guard_switch.fight_active(cfg, now)
    if fight:
        lines.append(f"guard switching HELD: cswap undid a switch to account {fight.get('to')} at "
                     f"{time.strftime('%H:%M', time.localtime(float(fight['at'])))}")
    for r in sentinel_rows(cfg, now):
        lines.append(f"{r['role']} {r['session_id']}: pid {r['pid']} {r['process']}, state {r['state']}"
                     + (f", heartbeat {r['heartbeat_age_s']} s ago" if r["heartbeat_age_s"] is not None else "")
                     + (f", {waits_text(r)}" if r["role"] == "sentinel" else "")
                     + (f" - {r['note']}" if r.get("note") else ""))
    return "\n".join(lines)


def explain(run_id: str, session_dir: str, cfg: dict) -> str:
    rec = transcripts.run_record(session_dir, run_id)
    rdir = transcripts.run_dir(session_dir, run_id)
    sets = transcripts.journal_sets(rdir)
    lines = [f"run {run_id}: status {rec.get('status') or 'no record'}; agents started {len(sets['started'])}, "
             f"results {len(sets['done'])}, failed {len(sets['failed'])}; script {rec.get('scriptPath') or '?'}"]
    reasons = {}
    try:
        files = sorted(rdir.glob("agent-*.jsonl"))
    except OSError:
        files = []
    for p in files:
        if transcripts.last_limit_death(p) is None:
            continue
        r = transcripts.limit_reason(p, cfg, 65536)
        if r:
            reasons[r] = reasons.get(r, 0) + 1
    for r, n in sorted(reasons.items(), key=lambda kv: -kv[1]):
        lines.append(f"- {n} agent(s) died on {r}")
    if not reasons and rec.get("error"):
        lines.append("- record error (CLI text, unverified): "
                     + transcripts.scrub(str(rec["error"]).splitlines()[0][:300]))
    models = transcripts.run_models(session_dir, run_id)
    if models:
        lines.append("models: " + ", ".join(sorted(models)))
    return "\n".join(lines)


def lint(path: str) -> tuple:
    try:
        text = Path(path).read_text()
    except OSError as exc:
        return 2, f"cannot read {path}: {exc}"
    hits = []
    for i, line in enumerate(text.splitlines(), 1):
        for pattern, why in LINT_RULES:
            if pattern in line:
                hits.append(f"{path}:{i}: {pattern} - {why}")
    return (1, "\n".join(hits)) if hits else (0, "ok: no pattern that thins a phase")


def launch_note(windows: list, room, models, cfg: dict, now: float) -> str | None:
    """What the gate answers a Workflow launch or resume right now, when that is a refusal: --batch's
    first line is the batch size to pass and is never 0, so by itself it reads as a go (2026-11-30
    11:11: `1` beside a window at `0 agent(s)`; the resume a minute later was refused on the capped
    account). The gate's own predicate (scopes.verdict), so the two cannot disagree."""
    v = scopes.verdict("workflow", windows, room, models, cfg, False, now,
                       switching=guard_switch.switching_enabled(cfg, now))
    a = v.assessment
    if v.ok and not (a.hard and v.how == "switch"):
        return None
    short = "; ".join(f"{scopes.label(n, room)} at {p:.0f}%" for n, p, _r, _proj, _line in a.over) or "; ".join(
        f"{scopes.label(w.name, room)} at {w.pct:.0f}%" for w in a.tight)
    head = (f"NO ROOM on the active account{' ' + str(room.active) if room is not None else ''} for this work"
            + (f" ({short})" if short else "") + ": a Workflow launch or resume now is refused. ")
    if v.standby is not None and v.how == "switch":
        return head + (f"Account {v.standby.number} has room: the switch comes first (the sentinel asks for it, a "
                       f"refused call does too). Launch when room.py shows account {v.standby.number} active.")
    if v.standby is not None:
        return head + (f"Account {v.standby.number} has room, and guard switching is off or held: the work waits "
                       "for cswap's own switch.")
    free = v.first_free
    return head + (f"Room returns around {time.strftime('%a %H:%M', time.localtime(free['at']))} "
                   f"(account {free['account']})." if free else "No account has room.")


def main(argv: list) -> int:
    if "--lint" in argv:
        code, text = lint(_arg(argv, "--lint", ""))
        print(text)
        return code
    cfg = load_config()
    now = time.time()
    if "--json" in argv:
        print(json.dumps(snapshot(cfg, now), indent=1, sort_keys=True, default=str))
        return 0
    if "--batch" in argv:
        room = scopes.load_room(cfg, now)
        windows = scopes.active_windows(load_state(), room, cfg, now)
        models = _arg(argv, "--models")
        model_list = models.split(",") if models else None
        n, notes = scopes.recommended_batch(windows, cfg, now, stages=int(_arg(argv, "--stages", "1")),
                                            models=model_list)
        print(n)
        for note in notes:
            print(note)
        refused = launch_note(windows, room, model_list, cfg, now)
        if refused:
            print(refused)
        return 0
    if "--explain" in argv:
        sdir = _arg(argv, "--session-dir")
        if not sdir:
            print("--explain needs --session-dir <session dir>", file=sys.stderr)
            return 2
        print(explain(_arg(argv, "--explain"), sdir, cfg))
        return 0
    if "--sentinels" in argv:
        if "--clear-dead" in argv:
            for e in sentinels.all_entries() + sentinels.all_entries("backstop"):
                if not sentinels.pid_alive(e.get("pid")) and e.get("state") != "cleared":
                    e["state"] = "cleared"
                    e["cleared_at"] = now
                    sentinels.save_entry(e)
        rows = sentinel_rows(cfg, now)
        for r in rows:
            print(f"{r['session_id']} ({r['role']}): pid {r['pid']} {r['process']}, state {r['state']}, live {r['live']}"
                  + (f", heartbeat {r['heartbeat_age_s']} s ago" if r["heartbeat_age_s"] is not None else "")
                  + (f", {waits_text(r)}" if r["role"] == "sentinel" else ""))
        if not rows:
            print("no sentinel has been armed")
        return 0
    print(plain(cfg, now))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
