#!/usr/bin/env python3
"""claude-usage-guard: the guard switches the claude account itself.

Before 2026-10-12 the guard only *allowed* calls while cswap had a standby and waited for
`cswap auto` to switch on its own terms (90% on the binding window, Fable folded in), which
left bands where the guard blocked and cswap would not switch (forensics section 3, the
owner's trap). Now, when a call is over the guard's line and another account has room for
the work in use (scopes.standby), the gate calls request(): it spawns this file detached
(the PreToolUse hook has a 10 s timeout) and allows the call. The helper:

  1. takes <guard dir>/switch.lock; refuses inside the cooldown or a fight hold;
  2. re-reads cswap's state and re-checks the target still has room (scopes.eligibility);
  3. runs `cswap switch N --json` (cswap takes its own and Claude Code's locks; a manual
     switch writes no lastSwitchAt, so cswap's own cooldown is not started);
  4. records <guard dir>/switch_state.json {at, from, to, result, reason, models} and one
     line in <guard dir>/cswap.log (account numbers only - never e-mails);
  5. watches sequence.json for guard_switch_fight_seconds: if the active account goes back
     while the target still had room in the daemon's eyes, the running daemon disagrees
     (a misread mode) - it writes switch_fight.json and the gate stops switching for
     guard_switch_fight_hold_seconds (cswap's own switching applies) and says so.

It never changes cswap's settings, never runs `cswap auto`, never touches credentials.

Usage (normally spawned by request()):
  guard_switch.py --to N --reason TEXT [--models m1,m2 | --models '*']

Python 3.9: the hook and the Bash tool run /usr/bin/python3 3.9.6.
"""
from __future__ import annotations

import fcntl
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import cswap_accounts  # noqa: E402
import never_idle  # noqa: E402
import scopes  # noqa: E402
import transcripts  # noqa: E402
from guard_common import guard_dir, load_config  # noqa: E402

STATE_FILE = "switch_state.json"
PENDING_FILE = "switch.pending"
FIGHT_FILE = "switch_fight.json"
LOCK_FILE = "switch.lock"
LOG_FILE = "switch.log"
PENDING_MAX_AGE = 180.0


def _read(name: str) -> dict | None:
    try:
        data = json.loads((guard_dir() / name).read_text())
    except (OSError, ValueError, UnicodeDecodeError):
        return None
    return data if isinstance(data, dict) else None


def _write(name: str, data: dict) -> None:
    d = guard_dir()
    d.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=d, prefix=".switch-", suffix=".tmp")
    with os.fdopen(fd, "w") as f:
        json.dump(data, f, indent=1, sort_keys=True)
    os.replace(tmp, d / name)


def last_switch() -> dict | None:
    return _read(STATE_FILE)


def fight_active(cfg: dict, now: float) -> dict | None:
    fight = _read(FIGHT_FILE)
    if not fight or not isinstance(fight.get("at"), (int, float)):
        return None
    return fight if now - float(fight["at"]) < never_idle.number(cfg, "guard_switch_fight_hold_seconds") else None


def last_switched_at() -> float | None:
    st = last_switch() or {}
    t = st.get("last_switched_at")
    return float(t) if isinstance(t, (int, float)) else None


def cooling(cfg: dict, now: float) -> bool:
    t = last_switched_at()
    return t is not None and now - t < never_idle.number(cfg, "guard_switch_cooldown_seconds")


def failed_recently(cfg: dict, now: float) -> dict | None:
    """The last switch attempt when it failed less than guard_switch_retry_seconds ago (verification
    round 2, tests F2: a failing `cswap switch` was run again on every gate call)."""
    st = last_switch() or {}
    t = st.get("failed_at")
    if isinstance(t, (int, float)) and 0 <= now - float(t) < never_idle.number(cfg, "guard_switch_retry_seconds"):
        return st
    return None


def switching_enabled(cfg: dict, now: float) -> bool:
    return bool(never_idle.setting(cfg, "guard_switch")) and fight_active(cfg, now) is None


def _log(line: str, cfg: dict) -> None:
    try:
        path = guard_dir() / cswap_accounts.CSWAP_LOG_FILE
        with open(path, "a") as f:
            f.write(transcripts.scrub(f"{time.strftime('%Y-%m-%dT%H:%M:%S')} {line}") + "\n")
        if path.stat().st_size > 4 * 1024 * 1024:
            lines = path.read_text().splitlines()[-20000:]
            path.write_text("\n".join(lines) + "\n")
    except Exception:  # noqa: BLE001 - diagnostics never block
        pass


def request(target: str, reason: str, models, cfg: dict, now: float, relaxed: bool = False) -> dict:
    """Ask for a switch to account `target` without waiting: at most one helper at a time,
    none inside the cooldown or a fight hold. relaxed: the target was chosen on the relaxed bars
    (scopes.bars - the sentinel's resume target when no account clears the strict ones), and the
    helper re-checks it on those. Never raises."""
    try:
        if not switching_enabled(cfg, now):
            return {"requested": False, "why": "guard switching is off or held after a fight"}
        if cooling(cfg, now):
            return {"requested": False, "why": "the last guard switch is inside the cooldown"}
        failed = failed_recently(cfg, now)
        if failed:
            return {"requested": False, "why": (
                f"the last switch attempt failed at {time.strftime('%H:%M:%S', time.localtime(float(failed['failed_at'])))}"
                f" ({failed.get('why') or 'no detail'}); it is retried "
                f"{never_idle.number(cfg, 'guard_switch_retry_seconds'):.0f} s after that")}
        d = guard_dir()
        d.mkdir(parents=True, exist_ok=True)
        pending = d / PENDING_FILE
        try:
            fd = os.open(str(pending), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
        except FileExistsError:
            try:
                age = now - pending.stat().st_mtime
            except OSError:
                age = 0.0
            if age < PENDING_MAX_AGE:
                return {"requested": False, "why": "a switch is already on its way"}
            pending.unlink()
            fd = os.open(str(pending), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
        with os.fdopen(fd, "w") as f:
            json.dump({"at": now, "to": str(target), "reason": reason}, f)
        model_arg = "*" if models is None else ",".join(sorted(str(m) for m in models)) or "*"
        logf = open(d / LOG_FILE, "a")
        subprocess.Popen([sys.executable, str(Path(__file__).resolve()), "--to", str(target), "--reason", reason,
                          "--models", model_arg] + (["--relaxed"] if relaxed else []),
                         stdin=subprocess.DEVNULL, stdout=logf, stderr=logf, start_new_session=True)
        return {"requested": True, "why": ""}
    except Exception as exc:  # noqa: BLE001 - a failed request never blocks the gate
        return {"requested": False, "why": f"request failed: {exc}"}


def _active_now(cfg: dict) -> str | None:
    return cswap_accounts.active_account(cfg)


def _readings(room, number: str, now: float) -> str:
    acct = room.accounts.get(number) if room is not None else None
    if acct is None:
        return "no reading"
    return ", ".join(f"{scopes.label(w.name, room)} {scopes.pct_text(w.pct)}" for w in acct.live(now)) or "no reading"


def run_switch(target: str, reason: str, models, cfg: dict, relaxed: bool = False) -> dict:
    now = time.time()
    state = {"at": now, "to": str(target), "reason": reason, "models": models, "helper_pid": os.getpid(),
             "relaxed": relaxed}
    if fight_active(cfg, now):
        state.update(result="skipped", why="held after a fight with the cswap daemon")
        return state
    if cooling(cfg, now):
        state.update(result="skipped", why="inside the cooldown of the last guard switch")
        return state
    room = scopes.load_room(cfg, now)
    if room is None:
        state.update(result="skipped", why="cswap's state is unreadable")
        return state
    state["from"] = room.active
    if room.active == str(target):
        state.update(result="skipped", why="already the active account")
        return state
    acct = room.accounts.get(str(target))
    ok, _worst, why = scopes.eligibility(room, acct, models, cfg, True, now, relaxed) if acct is not None \
        else (False, 0.0, "not an account cswap knows")
    if not ok:
        state.update(result="skipped", why=f"account {target} no longer has room: {why}")
        return state
    state["readings"] = {"from": _readings(room, room.active, now), "to": _readings(room, str(target), now)}
    ok, why = cswap_switch(str(target), cfg, never_idle.number(cfg, "guard_switch_timeout_seconds"))
    if ok:
        state.update(result="switched", at=time.time())
    else:
        state.update(result="failed", why=why)
    return state


def cswap_switch(target: str, cfg: dict, timeout: float) -> tuple:
    """`cswap switch N --json`, nothing around it: (True, "") when it switched or the account landed,
    else (False, why - scrubbed). run_switch calls it after its checks; usage_probe's sign-in repair
    calls it for its round trip, under this module's LOCK_FILE."""
    cmd = [str(never_idle.setting(cfg, "cswap_bin")), "switch", str(target), "--json"]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, transcripts.scrub(f"cswap could not run: {exc}")
    try:
        out = json.loads(proc.stdout or "{}")
    except ValueError:
        out = {}
    landed = _active_now(cfg) == str(target)
    if proc.returncode == 0 and (out.get("switched") or landed):
        return True, ""
    err = out.get("error") if isinstance(out.get("error"), dict) else {}
    return False, transcripts.scrub(
        f"cswap switch exited {proc.returncode} ({err.get('code') or out.get('reason') or 'no detail'})")


def watch_for_fight(state: dict, cfg: dict) -> None:
    """After a switch: if the active account returns to where it was while the target still
    had room in the running daemon's eyes, the daemon undid it - record the fight."""
    deadline = time.time() + never_idle.number(cfg, "guard_switch_fight_seconds")
    src, dst = str(state.get("from")), str(state.get("to"))
    while time.time() < deadline:
        time.sleep(0.5)
        active = _active_now(cfg)
        if active == dst or active is None:
            continue
        if active != src:
            return                                       # someone switched elsewhere: not ours to judge
        now = time.time()
        room = scopes.load_room(cfg, now)
        acct = room.accounts.get(dst) if room is not None else None
        if acct is not None and scopes.daemon_blocks(room, acct, now) is None:
            fight = {"at": now, "from": src, "to": dst, "switched_at": state.get("at"),
                     "daemon": room.daemon if room is not None else None}
            _write(FIGHT_FILE, fight)
            _log(f"guard-switch-undone {src} -> {dst} was switched back to {src} by cswap at "
                 f"{time.strftime('%H:%M:%S', time.localtime(now))} while account {dst} had room in the daemon's "
                 "eyes: the daemon runs other settings than the guard assumes; guard switching held for "
                 f"{never_idle.number(cfg, 'guard_switch_fight_hold_seconds'):.0f} s", cfg)
        return


def main(argv: list) -> int:
    def arg(name: str, default=None):
        return argv[argv.index(name) + 1] if name in argv and argv.index(name) + 1 < len(argv) else default

    target, reason = arg("--to"), arg("--reason", "unspecified")
    models_arg = arg("--models", "*")
    models = None if models_arg in ("*", "") else [m for m in models_arg.split(",") if m]
    if not target:
        print("usage: guard_switch.py --to N --reason TEXT [--models m1,m2]", file=sys.stderr)
        return 2
    cfg = load_config()
    d = guard_dir()
    d.mkdir(parents=True, exist_ok=True)
    lock = open(d / LOCK_FILE, "a")
    try:
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return 0                                     # another helper is switching
        state = run_switch(str(target), reason, models, cfg, "--relaxed" in argv)
        prev = last_switch() or {}
        switched = state["result"] == "switched"
        state["last_switched_at"] = state["at"] if switched else last_switched_at()
        # who the last switch moved from and to survive later attempts: scopes.account_at reads them
        # to tell which account was active when a death happened (verification round 2, refute F4)
        state["last_switched_from"] = state.get("from") if switched else prev.get("last_switched_from")
        state["last_switched_to"] = str(target) if switched else prev.get("last_switched_to")
        state["failed_at"] = time.time() if state["result"] == "failed" else None
        _write(STATE_FILE, state)
        readings = state.get("readings") or {}
        _log(f"guard-switch {state.get('from', '?')} -> {target} result={state['result']} reason={reason} "
             f"models={','.join(models) if models else 'unknown'}"
             + (f" why={state['why']}" if state.get("why") else "")
             + (f" from=({readings.get('from')}) to=({readings.get('to')})" if readings else ""), cfg)
        try:
            (d / PENDING_FILE).unlink()
        except OSError:
            pass
        if state["result"] == "switched":
            watch_for_fight(state, cfg)
        return 0
    finally:
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        lock.close()


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
