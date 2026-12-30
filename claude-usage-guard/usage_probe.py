#!/usr/bin/env python3
"""claude-usage-guard: headless usage probe.

Some Claude Code surfaces (notably the VSCode extension) never execute a
custom statusLine command, so statusline.py can't capture usage there.
This probe is the fallback feed: it runs a minimal headless CLI call

    claude -p "<tiny prompt>" --model <cheap model> \
        --output-format stream-json --verbose

and parses the `rate_limit_event` lines the CLI emits (every window
under `rate_limit_info.unifiedWindows.<window>` with `utilization` as a
0-1 fraction and `resetsAt` epoch seconds; older CLIs put one window
flat on `rate_limit_info`), converting them into the same state.json
that statusline.py writes (used_percentage on a 0-100 scale). Any
session's gate then sees fresh data.

This is also the only feed that can *correct* a stale statusline
snapshot: a statusline tick from an idle session can re-persist a
cached `rate_limits` block with a fresh captured_at indefinitely, so
keep the probe scheduled even on machines where the statusline runs.

Each probe costs one small API call on the cheap model. Schedule it
(cron/launchd) to keep state fresh for machines where no terminal CLI
session runs:

    python3 usage_probe.py                     # probe once, print summary
    python3 usage_probe.py --install-launchd   # macOS: probe every 30 min
    python3 usage_probe.py --uninstall-launchd

A failed probe says which kind of failure it saw: "signin" when the CLI's own output
says the Claude sign-in is dead (SIGNIN_MARKERS), else "other". Run as a command (main:
launchd, the gate's detached probe), a "signin" failure is repaired by itself (ledger
2026-12-10: a dead OAuth sign-in stopped every run for eight hours; cswap moving
to the other account and back brought it back, no password): the switcher to the other
account and back, then one more probe; at most one attempt in 2 h and three in 24 h,
counted in signin_heal.json. When that did not help or may not run, and two probes in a
row failed as "signin", it writes signin_dead.json, which rc_reconnect.py turns into one
alert; the first probe that works removes it. probe() (the sentinel's in-process call)
never repairs.
"""
from __future__ import annotations

import fcntl
import json
import re
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from guard_common import (  # noqa: E402
    guard_dir,
    load_config,
    load_state,
    write_state_atomic,
)
import cswap_accounts  # noqa: E402

LAUNCHD_LABEL = "com.claude-usage-guard.probe"

# --- the dead sign-in ----------------------------------------------------
SIGNIN_HEAL_KEY = "signin_heal"            # config.json; "off" turns the repair off (default "on")
HEAL_STATE_FILE = "signin_heal.json"       # {"attempts": [{at, from, to, result, ...}]}, the last 24 h
HEAL_LOCK_FILE = "signin_heal.lock"        # two probes at once make one repair
STREAK_FILE = "signin_streak.json"         # {"since", "count"}: probes failed as "signin" in a row
DEAD_FLAG_FILE = "signin_dead.json"        # read by rc_reconnect.py (one alert while it exists)
HEAL_SWITCH_TIMEOUT = 60.0                 # each of the two cswap switches
HEAL_GAP_SECONDS = 2 * 3600                # at most one attempt in any 2 hours
HEAL_DAY_SECONDS = 24 * 3600
HEAL_PER_DAY = 3                           # at most three attempts in any 24 hours
ERROR_EXCERPT_CHARS = 160

# The texts of a dead Claude sign-in in the CLI's own output. The one place they are kept.
SIGNIN_MARKERS = tuple(re.compile(p, re.IGNORECASE) for p in (
    r"OAuth session expired",
    r"Failed to authenticate",
    r"could not be refreshed",
    r"claude auth login",
    r"/login\b",
    r"authentication_error",
    # A 401 only in an error context ("API Error: 401", "HTTP 401", "status": 401, "401
    # Unauthorized"): a bare 401 also matches number fields of the stream-json output
    # ("duration_ms": 401), which would call an overload a dead sign-in (check r1).
    r"\b(?:API Error|HTTP(?:/[\d.]+)?|status(?:[ _]?code)?)\W{0,3}401\b",
    r"\b401\W{0,3}Unauthorized\b",
))

# Anything that looks like a token or a key, masked before a log line is written.
_SECRET_RES = (
    re.compile(r"\bsk-[A-Za-z0-9_\-]{6,}"),
    re.compile(r"\beyJ[A-Za-z0-9_\-]+\.[A-Za-z0-9_\-.]+"),
    re.compile(r"(?i)\bbearer\s+[^\s\"',}]+"),
    re.compile(r"[A-Za-z0-9_\-+=]{32,}"),
)


def classify_failure(text: str) -> str:
    """"signin" when the CLI's output carries a text of a dead sign-in, else "other"."""
    return "signin" if any(m.search(text or "") for m in SIGNIN_MARKERS) else "other"


def mask_secrets(text: str) -> str:
    import transcripts                       # scrub: no e-mail address in a log line
    for pattern in _SECRET_RES:
        text = pattern.sub("<masked>", text)
    return transcripts.scrub(text)


def error_excerpt(stdout: str, stderr: str) -> str:
    """The error a failed probe saw, masked, at most ERROR_EXCERPT_CHARS: a result event's
    error text, else stderr, else the last line of stdout."""
    text = ""
    for line in (stdout or "").splitlines():
        try:
            event = json.loads(line)
        except (ValueError, TypeError):
            continue
        if isinstance(event, dict) and event.get("type") == "result" and event.get("is_error"):
            found = event.get("result") or event.get("error")
            if isinstance(found, str) and found.strip():
                text = found
                break
    if not text:
        text = stderr or ""
    if not text.strip():
        lines = [l for l in (stdout or "").splitlines() if l.strip()]
        text = lines[-1] if lines else ""
    return mask_secrets(" ".join(text.split()))[:ERROR_EXCERPT_CHARS]


def _window_entry(utilization: object, resets_at: object) -> dict | None:
    """Normalize one window's raw fields, or None if unusable."""
    if not isinstance(utilization, (int, float)):
        return None
    entry: dict = {"used_percentage": float(utilization) * 100.0}
    if isinstance(resets_at, (int, float)):
        entry["resets_at"] = float(resets_at)
    return entry


def parse_rate_limit_events(lines) -> dict[str, dict]:
    """Extract per-window usage from stream-json rate_limit_event lines.

    Current CLI builds carry every window under
    `rate_limit_info.unifiedWindows` -- {window: {utilization, resetsAt}}
    -- and expose no top-level `utilization`. Older builds carried a
    single window flat on `rate_limit_info` (`rateLimitType` plus
    `utilization`). Both shapes are read so the probe keeps working
    across CLI versions; reading only the flat one silently yields no
    windows, which leaves a stale state file authoritative.

    Later events for the same window win. utilization is a 0-1 fraction
    in the stream (unlike the statusline's 0-100 used_percentage).
    """
    windows: dict[str, dict] = {}
    for line in lines:
        try:
            event = json.loads(line)
        except (ValueError, TypeError):
            continue
        if not isinstance(event, dict) or event.get("type") != "rate_limit_event":
            continue
        info = event.get("rate_limit_info")
        if not isinstance(info, dict):
            continue

        unified = info.get("unifiedWindows")
        if isinstance(unified, dict):
            for name, raw in unified.items():
                if not isinstance(raw, dict):
                    continue
                entry = _window_entry(raw.get("utilization"), raw.get("resetsAt"))
                if entry is not None:
                    windows[str(name)] = entry

        # Legacy flat shape: one window per event, fields on rate_limit_info.
        window = info.get("rateLimitType")
        entry = _window_entry(info.get("utilization"), info.get("resetsAt"))
        if window and entry is not None:
            windows[str(window)] = entry
    return windows


def probe(cfg: dict | None = None) -> dict[str, dict] | None:
    """Run one headless probe. Returns the windows written, or None on
    failure (state.json is left untouched on failure)."""
    return probe_detailed(cfg)[0]


def probe_detailed(cfg: dict | None = None) -> tuple:
    """probe(), plus what a failure was: (windows, None) on a reading, (None, {"kind", "error"})
    on a failure - kind "signin" or "other" (classify_failure), error masked and short."""
    cfg = cfg or load_config()
    # Which cswap account this call runs on (read BEFORE the call: a switch
    # during the call then shows up as a stamp that differs from the active
    # account, and the gate treats the snapshot as the previous account's).
    try:
        account = cswap_accounts.active_account(cfg)
    except Exception:  # noqa: BLE001 - the stamp is optional
        account = None
    cmd = [
        cfg.get("claude_bin", "claude"),
        "-p", cfg.get("probe_prompt", "reply with just: ok"),
        "--model", cfg.get("probe_model", "haiku"),
        "--output-format", "stream-json",
        "--verbose",
    ]
    try:
        proc = subprocess.run(
            cmd, capture_output=True, text=True, timeout=180, cwd=guard_dir(),
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        print(f"usage-guard probe: claude invocation failed: {exc}; kind=other", file=sys.stderr)
        return None, {"kind": "other", "error": mask_secrets(str(exc))[:ERROR_EXCERPT_CHARS]}

    windows = parse_rate_limit_events(proc.stdout.splitlines())
    if not windows:
        kind = classify_failure(f"{proc.stdout}\n{proc.stderr}")
        excerpt = error_excerpt(proc.stdout, proc.stderr)
        print(
            "usage-guard probe: no rate_limit_event in output "
            f"(rc={proc.returncode}); state not updated; kind={kind}"
            + (f"; error: {excerpt}" if excerpt else ""),
            file=sys.stderr,
        )
        return None, {"kind": kind, "error": excerpt}

    # Merge per-window over the existing snapshot so a probe reporting
    # only one window doesn't discard fresher knowledge of another — unless
    # that snapshot was taken on another cswap account, whose windows say
    # nothing about this one.
    state = load_state() or {}
    previous = state.get("cswap_account")
    same_account = account is None or previous is None or str(previous) == account
    merged = dict(state.get("windows") or {}) if same_account else {}
    merged.update(windows)
    new_state = {"captured_at": time.time(), "source": "probe", "windows": merged}
    if account is not None:
        new_state["cswap_account"] = account
    write_state_atomic(new_state)
    signin_works()
    return windows, None


# --- the dead sign-in: repair first, a flag only when the repair fails ------

def _say(text: str) -> None:
    print(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] usage-guard signin-heal: {text}", file=sys.stderr)


def _hm(t: float) -> str:
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(t))


def signin_works() -> None:
    """A probe worked: the sign-in is alive. The flag and the streak go. Never raises."""
    d = guard_dir()
    try:
        (d / STREAK_FILE).unlink()
    except OSError:
        pass
    try:
        (d / DEAD_FLAG_FILE).unlink()
    except OSError:
        return
    _say(f"the sign-in works again; {DEAD_FLAG_FILE} removed")


def _bump_streak(now: float) -> dict:
    import guard_switch
    old = guard_switch._read(STREAK_FILE) or {}
    count = old.get("count") if isinstance(old.get("count"), int) else 0
    since = old.get("since") if isinstance(old.get("since"), (int, float)) else now
    streak = {"since": since, "count": count + 1, "last_at": now}
    try:
        guard_switch._write(STREAK_FILE, streak)
    except Exception as exc:  # noqa: BLE001 - the streak is counted in memory this run
        _say(f"{STREAK_FILE} cannot be written ({exc})")
    return streak


def read_attempts() -> tuple:
    """(attempts, None), or (None, why) when signin_heal.json exists but cannot be read - which
    counts as the limit reached (no repair). A missing file is no attempt yet."""
    import guard_switch
    if not (guard_dir() / HEAL_STATE_FILE).exists():
        return [], None
    doc = guard_switch._read(HEAL_STATE_FILE)
    attempts = doc.get("attempts") if isinstance(doc, dict) else None
    if not isinstance(attempts, list) or not all(
            isinstance(a, dict) and isinstance(a.get("at"), (int, float)) for a in attempts):
        return None, (f"{HEAL_STATE_FILE} cannot be read: the limit counts as reached until it is fixed "
                      "or removed by hand")
    return attempts, None


def heal_enabled(cfg: dict) -> bool:
    value = cfg.get(SIGNIN_HEAL_KEY, "on")
    return value is not False and str(value).strip().lower() != "off"


def no_repair_reason(cfg: dict, now: float) -> tuple:
    """(None, view, attempts) when a repair may run now, else (why, None, None)."""
    if not heal_enabled(cfg):
        return f"{SIGNIN_HEAL_KEY} is off in config.json", None, None
    view = cswap_accounts.load_view(cfg, now)
    if view is None or not view.others():
        return ("the switcher has fewer than two accounts (one account, or its state cannot be read)",
                None, None)
    attempts, why = read_attempts()
    if why:
        return why, None, None
    recent = [a["at"] for a in attempts if now - a["at"] < HEAL_GAP_SECONDS]
    if recent:
        return f"the last repair was at {_hm(max(recent))}, less than 2 h ago (at most one in 2 h)", None, None
    day = [a for a in attempts if now - a["at"] < HEAL_DAY_SECONDS]
    if len(day) >= HEAL_PER_DAY:
        return f"{len(day)} repairs in the last 24 h already (at most {HEAL_PER_DAY} a day)", None, None
    return None, view, attempts


def _repair(cfg: dict, view, attempts: list, now: float) -> tuple:
    """One attempt: cswap to the other account and back (guard_switch.cswap_switch, 60 s each),
    under the guard's own switch.lock, then one probe. (windows, kind of the probe after it, why);
    kind None when no attempt was made (a guard switch under way, the state not writable)."""
    import guard_switch
    d = guard_dir()
    src = view.active
    target = sorted(view.others(), key=lambda a: a.problem is not None)[0].number
    try:
        pending_fresh = now - (d / guard_switch.PENDING_FILE).stat().st_mtime < guard_switch.PENDING_MAX_AGE
    except OSError:
        pending_fresh = False
    if pending_fresh:
        return None, None, f"a guard switch is under way ({guard_switch.PENDING_FILE})"
    lock = open(d / guard_switch.LOCK_FILE, "a")
    try:
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return None, None, f"a guard switch is under way ({guard_switch.LOCK_FILE} is held)"
        attempt = {"at": now, "from": src, "to": target, "result": "started"}
        kept = [a for a in attempts if now - a["at"] < HEAL_DAY_SECONDS] + [attempt]
        try:
            guard_switch._write(HEAL_STATE_FILE, {"attempts": kept})     # counted before anything moves
        except Exception as exc:  # noqa: BLE001
            return None, None, f"{HEAL_STATE_FILE} cannot be written ({exc}): no repair without its count"
        ok_to, why_to = guard_switch.cswap_switch(target, cfg, HEAL_SWITCH_TIMEOUT)
        ok_back, why_back = True, "not needed"
        if cswap_accounts.active_account(cfg) != src:
            ok_back, why_back = guard_switch.cswap_switch(src, cfg, HEAL_SWITCH_TIMEOUT)
        active = cswap_accounts.active_account(cfg)
        if active != src:
            _say(f"SWITCH BACK FAILED: account {active or 'unknown'} is now active, not account {src} "
                 f"({why_back or 'no detail'}); run cswap switch {src} by hand if account {src} is wanted")
        windows, failure = probe_detailed(cfg)
        after = None if windows is not None else (failure or {}).get("kind", "other")
        attempt.update(result="healed" if windows is not None else "not healed",
                       switch_to="ok" if ok_to else why_to, switch_back="ok" if ok_back else why_back,
                       active_after=active, probe_after=after or "ok")
        try:
            guard_switch._write(HEAL_STATE_FILE, {"attempts": kept})
        except Exception:  # noqa: BLE001 - the attempt is already counted
            pass
        day = len(kept)
        trip = f"account {src} -> {target} -> {src}"
        if windows is not None:
            _say(f"healed: {trip}; the probe after it works (attempt {day} of {HEAL_PER_DAY} in 24 h)")
        else:
            _say(f"NOT healed: {trip}" + ("" if ok_to else f" (switch to {target}: {why_to})")
                 + ("" if ok_back else f" (switch back: {why_back})")
                 + f"; the probe after it still fails, kind={after} (attempt {day} of {HEAL_PER_DAY} in 24 h)")
        guard_switch._log(f"signin-heal {trip} result={attempt['result']} active_after={active}", cfg)
        return windows, after, "" if windows is not None else f"the repair ({trip}) did not help"
    finally:
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        lock.close()


def _raise_flag(streak: dict, why: str, failure: dict, now: float) -> None:
    import guard_switch
    attempts, _ = read_attempts()
    since = streak["since"]
    tried = None if attempts is None else [a for a in attempts if a["at"] >= since - 1]
    flag = {"since": since, "kind": "signin", "attempts": None if tried is None else len(tried),
            "attempt_times": None if tried is None else [a["at"] for a in tried],
            "why": why, "error": (failure or {}).get("error", ""), "probes_failed": streak["count"],
            "updated_at": now}
    try:
        guard_switch._write(DEAD_FLAG_FILE, flag)
    except Exception as exc:  # noqa: BLE001
        _say(f"the sign-in is dead and {DEAD_FLAG_FILE} cannot be written ({exc}): NO ALERT can follow")
        return
    _say(f"the sign-in is dead since {_hm(since)} ({streak['count']} probes in a row; {why}); "
         f"{DEAD_FLAG_FILE} written, the reconnect agent alerts")


def after_failure(cfg: dict, failure: dict | None) -> dict | None:
    """What a failed probe does next, as a command (main). Kind "other": nothing. Kind "signin":
    under signin_heal.lock, count it, repair when allowed (no_repair_reason), and write the flag
    when the sign-in stays dead and two probes in a row failed as "signin". Returns the windows of
    the probe after a repair that healed, else None. Never raises."""
    if not failure or failure.get("kind") != "signin":
        return None
    try:
        d = guard_dir()
        d.mkdir(parents=True, exist_ok=True)
        lock = open(d / HEAL_LOCK_FILE, "a")
    except OSError as exc:
        _say(f"{HEAL_LOCK_FILE} cannot be opened ({exc}); nothing done")
        return None
    try:
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            _say("another probe is handling the dead sign-in right now; this one does nothing more")
            return None
        return _handle_signin(cfg, failure)
    except Exception as exc:  # noqa: BLE001 - the probe's exit code stays the failure's
        _say(f"internal error: {exc!r}")
        return None
    finally:
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        lock.close()


def _handle_signin(cfg: dict, failure: dict) -> dict | None:
    now = time.time()
    streak = _bump_streak(now)
    why, view, attempts = no_repair_reason(cfg, now)
    if why is None:
        windows, after, why = _repair(cfg, view, attempts, now)
        if windows is not None:
            return windows
        if after is None:
            _say(f"no repair: {why}")
        elif after != "signin":
            return None                              # the probe after it failed otherwise: no flag now
        else:
            streak = _bump_streak(time.time())
    else:
        _say(f"no repair: {why}")
    if streak["count"] >= 2:
        _raise_flag(streak, why, failure, time.time())
    return None


def _launchd_plist_path() -> Path:
    return Path("~/Library/LaunchAgents").expanduser() / f"{LAUNCHD_LABEL}.plist"


def install_launchd(interval_seconds: int) -> None:
    plist = f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key><string>{LAUNCHD_LABEL}</string>
    <key>ProgramArguments</key>
    <array>
        <string>{sys.executable}</string>
        <string>{Path(__file__).resolve()}</string>
    </array>
    <key>StartInterval</key><integer>{interval_seconds}</integer>
    <key>RunAtLoad</key><true/>
    <key>StandardOutPath</key><string>{guard_dir() / "probe.log"}</string>
    <key>StandardErrorPath</key><string>{guard_dir() / "probe.log"}</string>
</dict>
</plist>
"""
    path = _launchd_plist_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(plist)
    subprocess.run(["launchctl", "unload", str(path)], capture_output=True)
    proc = subprocess.run(["launchctl", "load", str(path)], capture_output=True, text=True)
    if proc.returncode != 0:
        raise SystemExit(f"launchctl load failed: {proc.stderr.strip()}")
    print(f"launchd agent installed: {path} (every {interval_seconds}s)")


def uninstall_launchd() -> None:
    path = _launchd_plist_path()
    if path.exists():
        subprocess.run(["launchctl", "unload", str(path)], capture_output=True)
        path.unlink()
        print(f"removed {path}")
    else:
        print("no launchd agent installed")


def main() -> int:
    args = sys.argv[1:]
    if "--install-launchd" in args:
        idx = args.index("--install-launchd")
        interval = int(args[idx + 1]) if len(args) > idx + 1 and args[idx + 1].isdigit() else 1800
        install_launchd(interval)
        return 0
    if "--uninstall-launchd" in args:
        uninstall_launchd()
        return 0
    cfg = load_config()
    windows, failure = probe_detailed(cfg)
    if windows is None:
        windows = after_failure(cfg, failure)
    if windows is None:
        return 1
    tag = ""
    if "--tag" in args:
        i = args.index("--tag")
        tag = (args[i + 1] + " ") if len(args) > i + 1 else ""
    stamp = time.strftime("%Y-%m-%d %H:%M:%S")
    for name, info in sorted(windows.items()):
        print(f"[{stamp}] {tag}{name}: {info['used_percentage']:.1f}%")
    return 0


if __name__ == "__main__":
    sys.exit(main())
