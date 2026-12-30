"""claude-usage-guard: room per account per model scope - the one place the gate, the run
sentinel, the switch helper and room.py decide "is there room, and where".

Windows of an account (guard naming): five_hour, seven_day, and seven_day_<scope> for each
model-scoped weekly window cswap reports (2026-10: seven_day_fable). Rules:

* A window binds a model only when it applies to it: five_hour and seven_day bind every
  model; seven_day_fable binds a model whose id contains "fable". So a Fable allowance at
  100% stops Fable work only (the owner's trap, 2026-10-11 16:47 -> 00:00).
* A weekly window that resets within `weekly_near_reset_hours` is not scarce: its points
  expire anyway, so it is judged against hard_ceiling only (no pause line, no launch floor).
* Over the line (scarce windows): the plain threshold, or with a run in flight the
  run stop of the window's own account on the projected reading - guard_common's rule
  (run_stop: account_workflow_threshold, else workflow_threshold; an unknown account
  takes the lowest of them).
* A switch target (standby) must sit below a bar on every window that applies to the work
  in use - every bar below the line the switch lifts (five_hour < 80, scarce weekly < 85,
  non-scarce weekly < hard - 10) - and below the running cswap daemon's threshold on the
  daemon's model set, or the daemon would switch straight back.
* verdict() is the one predicate for "can this proceed on the active account / after a
  switch / not yet": the gate decides every call with it and the sentinel exits on it.
* A Workflow launch or resume needs the launch floor on scarce windows, except that a scarce
  WEEKLY window between the floor and the workflow line still counts as room for one batch when
  no account has more (weekly_launch_to_line; verify round 1 F1: the 87% band left work idle
  with room) - the line still binds call by call, and a weekly window moves ~3.5 points per agent.
* A death on a model's weekly allowance (model_requires_usage_credits) marks that allowance used
  up on that account until a cswap reading fetched after the death says otherwise or the
  allowance resets (scope_deaths.json; verify round 1 refute F2: with cswap auto down, a stale
  reading woke the session into the wall its run had just died on).

Python 3.9: the hook and the Bash tool run /usr/bin/python3 3.9.6.
"""
from __future__ import annotations

import json
import math
import os
import tempfile
import time
from pathlib import Path

import cswap_accounts
import never_idle
import transcripts
from account_stops import account_share, run_stop
from guard_common import (
    DEFAULT_CONFIG,
    _SUBAGENT_RE,
    burn_rate,
    clear_pause_episode,
    guard_dir,
    load_pause_episode,
    save_pause_episode,
    window_usage,
)

CORE = ("five_hour", "seven_day")
DAEMON_FILE = "cswap_daemon.json"
SWITCH_STATE_FILE = "switch_state.json"
SCOPE_DEATHS_FILE = "scope_deaths.json"
SCOPE_DEATH_MAX_AGE = 7 * 86400.0          # a weekly allowance resets within a week
SCOPE_DEATH_HOLD = 3600.0                  # a second death within this long: no reading lifts the mark for it


class Win:
    __slots__ = ("name", "pct", "resets_at", "note", "account")

    def __init__(self, name: str, pct: float, resets_at: float | None = None, note: str = "",
                 account: str | None = None):
        self.name = name
        self.pct = float(pct)
        self.resets_at = float(resets_at) if isinstance(resets_at, (int, float)) else None
        self.note = note
        self.account = str(account) if account is not None else None   # the cswap account, None = unknown

    def __repr__(self) -> str:
        return f"Win({self.name!r}, {self.pct}, {self.resets_at})"


def scope_of(name: str) -> str | None:
    """seven_day_fable -> fable; five_hour / seven_day -> None."""
    if name.startswith("seven_day_"):
        return name[len("seven_day_"):].lower() or None
    return None


def applies(name: str, models) -> bool:
    """Does window `name` bind work on `models`? None = models unknown = every window."""
    scope = scope_of(name)
    if scope is None or models is None:
        return True
    return any(scope in str(m).lower() for m in models)


def is_weekly(name: str) -> bool:
    return name == "seven_day" or name.startswith("seven_day_")


def is_scarce(win: Win, cfg: dict, now: float) -> bool:
    if not is_weekly(win.name) or win.resets_at is None:
        return True
    return win.resets_at - now > never_idle.number(cfg, "weekly_near_reset_hours") * 3600.0


def _f(cfg: dict, key: str) -> float:
    try:
        return float(cfg.get(key, DEFAULT_CONFIG[key]))
    except (TypeError, ValueError):
        return float(DEFAULT_CONFIG[key])


def threshold_pct(cfg: dict) -> float:
    return _f(cfg, "threshold") * 100.0


def line_pct(cfg: dict, in_flight: bool, account=None) -> float:
    """The pause line: `threshold`, and with a run in flight the lower of it and the run stop of
    `account` (account_stops.run_stop: its account_workflow_threshold share, else workflow_threshold;
    None = unknown = the lowest of them)."""
    base = threshold_pct(cfg)
    return min(base, run_stop(cfg, account) * 100.0) if in_flight else base


def weekly_line_pct(cfg: dict, in_flight: bool, account=None) -> float:
    """The line of a scarce weekly window: the pause line, and for autonomous work (in_flight: a
    workflow running, or a Workflow launch judged on the line it will run under) the weekly
    reserve too (never_idle.py, weekly_reserve). `account` as in line_pct."""
    line = line_pct(cfg, in_flight, account)
    reserve = never_idle.number(cfg, "weekly_reserve") * 100.0
    return min(line, reserve) if in_flight and reserve > 0 else line


def hard_pct(cfg: dict) -> float:
    return _f(cfg, "hard_ceiling") * 100.0


def floor_pct(cfg: dict) -> float | None:
    headroom = _f(cfg, "workflow_min_headroom")
    return threshold_pct(cfg) - headroom * 100.0 if headroom > 0 else None


def cap_pct(cfg: dict, account=None) -> float | None:
    """Where autonomous work stops for good: the research cap less its margin (never_idle.py,
    autonomous_cap), or None when the cap is off. On `account` (a cswap account number) listed in
    account_autonomous_cap with a share above 0 and at most 1, that share instead; the override never
    turns the cap on or off. An unknown account (None), an unlisted one or an invalid value: the global cap."""
    cap = never_idle.number(cfg, "autonomous_cap")
    if cap <= 0:
        return None
    own = account_cap(account, cfg)
    return (own if own is not None else cap) * 100.0 - never_idle.number(cfg, "autonomous_cap_margin_points")


def account_cap(account, cfg: dict) -> float | None:
    """`account`'s own research cap share (never_idle.py, account_autonomous_cap), or None: an unknown
    account (None), one not listed, or a value that is not a finite number above 0 and at most 1."""
    caps = cfg.get("account_autonomous_cap") if isinstance(cfg, dict) else None
    if caps is None:
        caps = never_idle.DEFAULTS.get("account_autonomous_cap")
    return account_share(caps, account)


def win_cap(w: Win, cfg: dict) -> float | None:
    """cap_pct on the account window `w` belongs to."""
    return cap_pct(cfg, getattr(w, "account", None))


def plan_scale(account, cfg: dict) -> float:
    """How many times a base plan `account` has (never_idle.py, account_plan_scale): 1 for an account not
    listed, an unknown account (None) or a value that is not a positive number - the full cost."""
    if account is None:
        return 1.0
    scales = cfg.get("account_plan_scale") if isinstance(cfg, dict) else None
    if scales is None:
        scales = never_idle.DEFAULTS.get("account_plan_scale")
    value = scales.get(str(account)) if isinstance(scales, dict) else None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 1.0
    return float(value) if math.isfinite(value) and value > 0 else 1.0


def agent_cost(name: str, cfg: dict, account=None) -> float:
    """Points one agent takes of window `name` (batch_agent_*: five-hour, else weekly) on `account`
    (the base cost over its plan_scale; None = unknown account = the base cost)."""
    return never_idle.number(cfg, "batch_agent_five_hour_points" if name == "five_hour" else
                             "batch_agent_weekly_points") / plan_scale(account, cfg)


def win_cost(w: Win, cfg: dict) -> float:
    """Points one agent takes of window `w`, on the account the window belongs to."""
    return agent_cost(w.name, cfg, getattr(w, "account", None))


def account_of(windows) -> str | None:
    """The one account `windows` belong to, or None (none known, or more than one)."""
    accounts = {getattr(w, "account", None) for w in windows or []}
    return accounts.pop() if len(accounts) == 1 else None


def room_for(w: Win, cfg: dict, agents: int) -> bool:
    """Does window `w` keep `agents` more agents under the research cap of its account (win_cap, on)?"""
    return w.pct + win_cost(w, cfg) * agents <= win_cap(w, cfg)


# --- accounts -----------------------------------------------------------------------------

class AccountRoom:
    """One cswap account with ALL its windows (core and every scoped one)."""

    def __init__(self, acct: cswap_accounts.Account, org: str | None):
        self.number = acct.number
        self.fetched_at = acct.fetched_at
        self.problem = acct.problem
        self.disabled = acct.disabled
        self.organization = org
        self.core = tuple(acct.core_windows)       # what a complete reading holds (cswap_accounts.core_windows)
        self.scope_names = {}
        self.windows = []
        for name, pct, resets_at in acct.windows:
            if name in CORE:
                self.windows.append(Win(name, pct, resets_at, account=self.number))
            else:
                self.scope_names[name.lower()] = name
                self.windows.append(Win(f"seven_day_{name.lower()}", pct, resets_at, account=self.number))

    def live(self, now: float) -> list:
        """Windows whose reset has not passed (a passed reset means ~0% now)."""
        return [w for w in self.windows if w.resets_at is None or w.resets_at > now]

    def fresh(self, now: float, max_age: float) -> bool:
        return self.fetched_at is not None and 0 <= now - self.fetched_at <= max_age

    def has_core(self) -> bool:
        """Complete: both core windows - or the weekly one alone on an account declared to have no
        five-hour limit (accounts_without_five_hour)."""
        return {w.name for w in self.windows} >= set(self.core)

    def apply_deaths(self, deaths: dict, now: float) -> None:
        """A death on a model's weekly allowance after cswap's last reading of this account wins
        over that reading: the allowance counts as used up (100%) until a reading fetched after the
        death, or its reset (the reading's, when it is later than the death)."""
        for scope, d in (deaths or {}).items():
            at = d.get("at") if isinstance(d, dict) else None
            if not isinstance(at, (int, float)) or now - at > SCOPE_DEATH_MAX_AGE:
                continue
            held = isinstance(d.get("hold_until"), (int, float)) and now < float(d["hold_until"])
            if self.fetched_at is not None and self.fetched_at > at and not held:
                continue                                  # cswap read this account after the death
            name = f"seven_day_{str(scope).lower()}"
            note = (f"its {str(scope).capitalize()} allowance refused a call at "
                    f"{time.strftime('%a %H:%M', time.localtime(at))}, after cswap's last reading")
            win = next((w for w in self.windows if w.name == name), None)
            if win is None:
                self.windows.append(Win(name, 100.0, None, note, account=self.number))
                self.scope_names.setdefault(str(scope).lower(), str(scope).capitalize())
            else:
                win.pct = max(win.pct, 100.0)
                if win.resets_at is not None and win.resets_at <= at:
                    win.resets_at = None                  # that window was over before the death
                win.note = note


def load_scope_deaths() -> dict:
    try:
        data = json.loads((guard_dir() / SCOPE_DEATHS_FILE).read_text())
    except (OSError, ValueError, UnicodeDecodeError):
        return {}
    return {str(k): v for k, v in data.items() if isinstance(v, dict)} if isinstance(data, dict) else {}


def record_scope_death(account: str | None, model: str | None, at: float | None, cfg: dict) -> bool:
    """Remember that `model`'s weekly allowance refused a call on `account` at `at`. True when a
    new (later) death was recorded. Never raises."""
    try:
        if not account or not isinstance(at, (int, float)):
            return False
        scope = scope_for_model(model, cfg)
        if not scope:
            return False
        data = load_scope_deaths()
        prev = (data.get(str(account)) or {}).get(scope)
        if isinstance(prev, dict) and isinstance(prev.get("at"), (int, float)) and prev["at"] >= at:
            return False
        rec = {"at": float(at), "model": model, "recorded_at": time.time()}
        if isinstance(prev, dict) and isinstance(prev.get("at"), (int, float)) and at - float(prev["at"]) < SCOPE_DEATH_HOLD:
            # a second refusal within the hour: the readings disagreed with the API once already, so
            # none lifts the mark for an hour (refute F2: "cannot wake into the same wall twice")
            rec["hold_until"] = float(at) + SCOPE_DEATH_HOLD
        data.setdefault(str(account), {})[scope] = rec
        d = guard_dir()
        d.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=d, prefix=".scope-", suffix=".tmp")
        with os.fdopen(fd, "w") as f:
            json.dump(data, f, indent=1, sort_keys=True)
        os.replace(tmp, d / SCOPE_DEATHS_FILE)
        return True
    except Exception:  # noqa: BLE001 - bookkeeping never blocks the gate or the sentinel
        return False


def scope_for_model(model: str | None, cfg: dict) -> str | None:
    """The scoped weekly allowance a model draws on: the scope name cswap reports that the model id
    contains (claude-fable-5-1 -> fable), else the model's family."""
    if not model:
        return None
    m = str(model).lower()
    try:
        view = load_room(cfg)
        names = view.scope_names() if view is not None else {}
    except Exception:  # noqa: BLE001
        names = {}
    for scope in sorted(names, key=len, reverse=True):
        if scope in m:
            return scope
    fam = transcripts.family(model)
    return fam.lower() if fam else None


def account_at(t: float | None, cfg: dict) -> str | None:
    """The cswap account that was active at moment t: the active one when no switch is known after t,
    else the account the first known switch after t moved away from - the guard's own (switch_state.json
    keeps the last one's from/to) or the daemon's (autoswitch_state.json lastSwitchAt/lastSwitchFrom).
    None when that cannot be told. Only the LAST switch of each kind is known, so two switches of one
    kind after t read as one (the guard's cooldown and the daemon's make that rare)."""
    if not isinstance(t, (int, float)):
        return None
    active = cswap_accounts.active_account(cfg)
    switch = _read_json(guard_dir() / SWITCH_STATE_FILE) or {}
    switches = [(switch.get("last_switched_at"), switch.get("last_switched_from"))]
    d = cswap_accounts.cswap_dir(cfg)
    auto = (cswap_accounts._read_json(d / "autoswitch_state.json") or {}) if d is not None else {}
    switches.append((auto.get("lastSwitchAt"), auto.get("lastSwitchFrom")))
    after = sorted((float(at), frm) for at, frm in switches if isinstance(at, (int, float)) and float(at) > t)
    if not after:
        return active
    frm = after[0][1]
    return str(frm) if isinstance(frm, (int, str)) and str(frm) not in ("", "0") else None


SCOPE_DEATHS_NOTED_FILE = "scope_deaths_noted.json"


def load_noted_deaths() -> dict:
    data = _read_json(guard_dir() / SCOPE_DEATHS_NOTED_FILE) or {}
    return {str(k): v for k, v in data.items() if isinstance(v, dict)}


def note_allowance_deaths(deaths: list, cfg: dict) -> int:
    """Record each death on a model's weekly allowance (transcripts.allowance_death shape) ONCE, by its
    identity (transcript + time), for the account that made the call: its credential_org, else the
    account active at the death's time (account_at). Never the account active when it is noted: the
    sentinel switches to an account with room, and the resume's own noting then put the same deaths
    on that account with a one-hour hold (verification round 2, refute F4). A death whose account
    cannot be told is not recorded. Returns how many were new. Never raises."""
    n = 0
    try:
        noted = load_noted_deaths()
        changed = False
        for d in sorted(deaths or [], key=lambda x: x.get("at") if isinstance(x.get("at"), (int, float)) else 0.0):
            ident = d.get("id")
            if ident and ident in noted:
                continue
            account = transcripts.account_for_org(d.get("org"), cfg) or account_at(d.get("at"), cfg)
            n += bool(record_scope_death(account, d.get("model"), d.get("at"), cfg))
            if ident:
                noted[ident] = {"account": account, "at": d.get("at"), "noted_at": time.time()}
                changed = True
        if changed:
            now = time.time()
            keep = {k: v for k, v in noted.items()
                    if isinstance(v.get("noted_at"), (int, float)) and now - float(v["noted_at"]) < SCOPE_DEATH_MAX_AGE}
            g = guard_dir()
            g.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=g, prefix=".scope-noted-", suffix=".tmp")
            with os.fdopen(fd, "w") as f:
                json.dump(keep, f, indent=1, sort_keys=True)
            os.replace(tmp, g / SCOPE_DEATHS_NOTED_FILE)
    except Exception:  # noqa: BLE001 - bookkeeping never blocks the gate or the sentinel
        pass
    return n


class RoomView:
    def __init__(self, view: cswap_accounts.CswapView, accounts: dict, daemon: dict, last_guard_switch_at):
        self.view = view
        self.active = view.active
        self.sequence = view.sequence
        self.max_age = view.max_age
        self.accounts = accounts
        self.daemon = daemon
        self.last_guard_switch_at = last_guard_switch_at

    def superseded(self, state: dict | None) -> bool:
        """The guard's snapshot belongs to a previously active account: cswap switched after
        it (or it is stamped with another account), or the guard itself switched after it."""
        if self.view.superseded(state):
            return True
        captured = (state or {}).get("captured_at") if isinstance(state, dict) else None
        return (isinstance(captured, (int, float)) and isinstance(self.last_guard_switch_at, (int, float))
                and self.last_guard_switch_at > captured)

    def others(self) -> list:
        return [self.accounts[n] for n in self.sequence
                if n != self.active and n in self.accounts and not self.accounts[n].disabled]

    def ordered(self) -> list:
        first = [self.accounts[self.active]] if self.active in self.accounts else []
        return first + self.others()

    def scope_names(self) -> dict:
        names = {}
        for acct in self.accounts.values():
            names.update(acct.scope_names)
        return names


def _read_json(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError, UnicodeDecodeError):
        return None
    return data if isinstance(data, dict) else None


def effective_daemon(cfg: dict, view: cswap_accounts.CswapView) -> dict:
    """The settings the RUNNING `cswap auto` uses. cswap loads settings.json once at start,
    so after install_never_idle.py --apply-cswap changes it, the daemon keeps the old
    settings until it is restarted: the installer records them in <guard dir>/cswap_daemon.json
    and --daemon-restarted removes that file once ps shows a restarted daemon."""
    snap = _read_json(guard_dir() / DAEMON_FILE)
    eff = snap.get("effective") if isinstance(snap, dict) else None
    if isinstance(eff, dict):
        threshold = float(eff.get("threshold", cswap_accounts.CSWAP_DEFAULT_THRESHOLD))
        hysteresis = float(eff.get("hysteresis", cswap_accounts.CSWAP_DEFAULT_HYSTERESIS))
        models = tuple(str(m) for m in (eff.get("models") or ()))
        source = f"{DAEMON_FILE} (the running cswap auto predates the settings change)"
    else:
        threshold, hysteresis, models = view.threshold, view.hysteresis, tuple(view.models)
        source = "cswap settings.json"
    mode = "target" if threshold >= daemon_target_pct(cfg) and not models else "compat"
    return {"threshold": threshold, "hysteresis": hysteresis, "models": list(models), "mode": mode, "source": source}


def daemon_target_pct(cfg: dict) -> float:
    """The cswap threshold that leaves every switch below the hard ceiling to the guard (target mode;
    install_never_idle.py --apply-cswap): the hard ceiling, within cswap's range (at most 99)."""
    return min(hard_pct(cfg), 99.0)


def load_room(cfg: dict, now: float | None = None) -> RoomView | None:
    """Every account's windows from cswap's files (read-only), or None without cswap."""
    if now is None:
        now = time.time()
    view = cswap_accounts.load_view(cfg, now)
    if view is None:
        return None
    d = cswap_accounts.cswap_dir(cfg)
    usage = cswap_accounts._read_json(d / "cache" / "usage.json") or {}
    seq = cswap_accounts._read_json(d / "sequence.json") or {}
    state = cswap_accounts._read_json(d / "autoswitch_state.json") or {}
    records = seq.get("accounts") if isinstance(seq.get("accounts"), dict) else {}
    quarantine = state.get("quarantine") if isinstance(state.get("quarantine"), dict) else {}
    accounts = {}
    for num, row in (usage.get("accounts") or {}).items():
        if not isinstance(row, dict):
            continue
        rec = records.get(str(num))
        acct = cswap_accounts.Account(str(num), row, rec if isinstance(rec, dict) else None,
                                      str(num) in view.sequence, str(num) in quarantine, ("all",), now)
        acct.core_windows = cswap_accounts.core_windows(cfg, num)
        org = row.get("organizationUuid") or ((rec or {}).get("organizationUuid") if isinstance(rec, dict) else None)
        accounts[str(num)] = AccountRoom(acct, org if isinstance(org, str) else None)
    deaths = load_scope_deaths()
    for num, acct in accounts.items():
        acct.apply_deaths(deaths.get(num) or {}, now)
    switch = _read_json(guard_dir() / SWITCH_STATE_FILE) or {}
    last_guard = switch.get("last_switched_at")
    return RoomView(view, accounts, effective_daemon(cfg, view), last_guard)


def cswap_is_newer(state: dict | None, room: RoomView | None, now: float) -> bool:
    """cswap's reading of the active account is fresh, has both core windows and was fetched after the
    guard's snapshot was captured. The probe is the snapshot's only feed and writes it only on success, so
    a probe that cannot be read froze the snapshot for up to max_state_age_seconds while cswap kept
    reading (verification round 3, refute F1)."""
    acct = room.accounts.get(room.active) if room is not None else None
    if acct is None or not acct.fresh(now, room.max_age) or not acct.has_core():
        return False
    captured = state.get("captured_at") if isinstance(state, dict) else None
    return not isinstance(captured, (int, float)) or float(acct.fetched_at) > float(captured)


def core_reading(state: dict | None, room: RoomView | None, cfg: dict, now: float) -> str:
    """Which reading active_windows takes the active account's five-hour and weekly windows from."""
    acct = room.accounts.get(room.active) if room is not None else None
    if room is not None and (room.superseded(state) or cswap_is_newer(state, room, now)) \
            and acct is not None and acct.fresh(now, room.max_age):
        return (f"cswap's reading of account {room.active} at "
                f"{time.strftime('%H:%M:%S', time.localtime(float(acct.fetched_at)))}")
    captured = state.get("captured_at") if isinstance(state, dict) else None
    return ("the guard's snapshot of "
            + (time.strftime('%H:%M:%S', time.localtime(float(captured))) if isinstance(captured, (int, float))
               else "unknown time"))


def active_windows(state: dict | None, room: RoomView | None, cfg: dict, now: float) -> list:
    """The active account's windows: the newer of the guard's snapshot (probe/statusline) and cswap's
    fresh reading of the active account (cswap's reading too when the snapshot belongs to another
    account), plus the active account's model-scoped windows from cswap - which the probe cannot see
    (F7) - from its last reading."""
    superseded = room is not None and room.superseded(state)
    acct = room.accounts.get(room.active) if room is not None else None
    newer = cswap_is_newer(state, room, now)
    # a snapshot that is not superseded is the active account's; without cswap its account is unknown
    mine = room.active if room is not None else None
    snap = [] if superseded or newer else [Win(n, p, r, account=mine) for n, p, r in window_usage(state, cfg, now)]
    if not snap and acct is not None and acct.fresh(now, room.max_age):
        out = [w for w in acct.live(now) if w.name in CORE]
    elif not snap and superseded:
        # cswap's reading of the new account is stale: judge on the old snapshot (as before) - an account
        # that is not the active one, which one is not known, so its windows carry none (the full cost)
        out = [Win(n, p, r) for n, p, r in window_usage(state, cfg, now)]
    else:
        out = snap
    names = {w.name for w in out}
    if acct is not None:
        out += [w for w in acct.live(now) if w.name not in CORE and w.name not in names]
    monitored = cfg.get("windows")
    if monitored is not None:
        out = [w for w in out if w.name in monitored or (scope_of(w.name) is not None and "scoped" in monitored)]
    return out


# --- the assessment of the active account ------------------------------------------------

class Assessment:
    def __init__(self):
        self.applying = []
        self.over = []          # [(name, pct, resets_at, projected, line_pct)] - guard_common's shape
        self.hard = False
        self.tight = []
        self.line = 0.0
        self.floor = None
        self.weekly_floor = None    # a scarce weekly window's launch floor (the reserve when lower)

    def tight_weekly_only(self, cfg: dict) -> bool:
        """Closed to a Workflow call only by scarce weekly windows between the launch floor and
        the workflow line (the run stop of the window's own account) - room for one batch when no
        account has more (weekly_launch_to_line)."""
        if self.hard or self.over or not self.tight or cap_pct(cfg) is not None:
            return False
        return all(is_weekly(w.name) and w.pct < weekly_line_pct(cfg, True, getattr(w, "account", None))
                   for w in self.tight)


def _assess_capped(windows: list, models, cfg: dict, cap: float, in_flight: bool, now: float) -> Assessment:
    """assess() for autonomous work under the research cap: every window, near its reset or not,
    is over at the workflow line (the switch point), hard at the cap, and tight (no launch) when
    one more agent would not fit under the cap (room_for). `cap` says the cap is on; each window is
    judged against the cap of the account it belongs to (win_cap: the global cap when unknown)."""
    a = Assessment()
    account = account_of(windows)
    cap = cap_pct(cfg, account)
    a.line = min(line_pct(cfg, True, account), cap)
    a.floor = cap - agent_cost("five_hour", cfg, account)
    a.weekly_floor = cap - agent_cost("seven_day", cfg, account)
    lead = _f(cfg, "workflow_pause_lead_seconds") if in_flight else 0.0
    for w in windows:
        if not applies(w.name, models):
            continue
        a.applying.append(w)
        projected = w.pct + (burn_rate(w.name, cfg, now) * lead if lead > 0 else 0.0)
        w_cap = win_cap(w, cfg)
        w_line = min(line_pct(cfg, True, getattr(w, "account", None)), w_cap)
        if w.pct >= w_cap or projected >= w_cap:
            a.hard = True
            a.over.append((w.name, w.pct, w.resets_at, projected, w_cap))
        elif w.pct >= w_line or projected >= w_line:
            a.over.append((w.name, w.pct, w.resets_at, projected, w_line))
        if not room_for(w, cfg, 1):
            a.tight.append(w)
    a.over.sort(key=lambda o: -o[1])
    return a


def _weekly_floor(floor: float | None, cfg: dict, account=None) -> float:
    """A scarce weekly window's launch floor on `account`: the lower of the floor and the line the run
    will work under (the reserve, the account's run stop)."""
    return min(x for x in (floor, weekly_line_pct(cfg, True, account)) if x is not None)


def assess(windows: list, models, cfg: dict, in_flight: bool, now: float, autonomous: bool | None = None) -> Assessment:
    """autonomous: work under the research cap (a workflow in flight, or a Workflow call); default in_flight."""
    cap = cap_pct(cfg)
    if cap is not None and (in_flight if autonomous is None else autonomous):
        return _assess_capped(windows, models, cfg, cap, in_flight, now)
    a = Assessment()
    # each window is judged on the run stop of its own account; the summary line, on the windows'
    # account (None when unknown or mixed: the lowest stop)
    a.line = line_pct(cfg, in_flight, account_of(windows))
    a.floor = floor_pct(cfg)
    # a Workflow launch must sit below the reserve it will run under
    a.weekly_floor = _weekly_floor(a.floor, cfg, account_of(windows))
    hard = hard_pct(cfg)
    lead = _f(cfg, "workflow_pause_lead_seconds") if in_flight else 0.0
    for w in windows:
        if not applies(w.name, models):
            continue
        a.applying.append(w)
        if w.pct >= hard:
            a.hard = True
        if is_scarce(w, cfg, now):
            weekly, own = is_weekly(w.name), getattr(w, "account", None)
            line = weekly_line_pct(cfg, in_flight, own) if weekly else line_pct(cfg, in_flight, own)
            floor = _weekly_floor(a.floor, cfg, own) if weekly else a.floor
            projected = w.pct + (burn_rate(w.name, cfg, now) * lead if lead > 0 else 0.0)
            if w.pct >= line or projected >= line:
                a.over.append((w.name, w.pct, w.resets_at, projected, line))
            if floor is not None and w.pct >= floor:
                a.tight.append(w)
        elif w.pct >= hard:
            a.over.append((w.name, w.pct, w.resets_at, w.pct, hard))
    a.over.sort(key=lambda o: -o[1])
    return a


def over_for_any(windows: list, cfg: dict, in_flight: bool, now: float) -> list:
    """The windows over the line for some work (every window applies): what keeps a pause
    episode of that window alive whoever calls."""
    return assess(windows, None, cfg, in_flight, now).over


# --- switch targets ------------------------------------------------------------------------

def bars(cfg: dict, in_flight: bool, relaxed: bool = False, account=None) -> dict:
    """The bars a switch target (`account`, None = unknown) must sit below, on its own run stop. relaxed
    (the sentinel's choice of where to resume when no account clears the strict bars): a scarce weekly
    window only below the workflow line - room for one batch, the line still binds call by call; never
    over the caller's line."""
    line = line_pct(cfg, in_flight, account)
    weekly = min(never_idle.number(cfg, "standby_weekly_max"), weekly_line_pct(cfg, in_flight, account) - 3.0)
    if relaxed:
        weekly = weekly_line_pct(cfg, True, account)
    return {"five_hour": min(never_idle.number(cfg, "standby_five_hour_max"), line - 3.0),
            "weekly": weekly,
            "nonscarce": hard_pct(cfg) - never_idle.number(cfg, "standby_nonscarce_margin")}


def _bar(w: Win, b: dict, cfg: dict, now: float) -> float:
    if not is_weekly(w.name):
        return b["five_hour"]
    return b["weekly"] if is_scarce(w, cfg, now) else b["nonscarce"]


def daemon_binding(acct: AccountRoom, daemon: dict, now: float) -> float:
    """What the running cswap daemon sees as this account's use: max of five_hour,
    seven_day and the scoped windows of its autoswitch.model set."""
    models = [str(m).lower() for m in daemon.get("models") or []]
    vals = [w.pct for w in acct.live(now)
            if scope_of(w.name) is None or "all" in models or scope_of(w.name) in models]
    return max(vals or [0.0])


def _target_blocked_by(w: Win, b: dict, cfg: dict, now: float, cap: float | None, agents: int) -> bool:
    """Does window `w` keep its account from being a switch target? Under the research cap (cap):
    no room for `agents` agents (room_for); else at or over its bar."""
    return not room_for(w, cfg, agents) if cap is not None else w.pct >= _bar(w, b, cfg, now)


def fits(room: RoomView, acct: AccountRoom, models, cfg: dict, in_flight: bool, now: float,
         relaxed: bool = False, agents: int = 1) -> tuple:
    """(ok, worst pct, why not): does `acct` have room for work on `models` (every window
    that applies below its bar, on a fresh, usable reading)? Autonomous work (in_flight) under
    the research cap: room for `agents` agents on every window that applies."""
    if acct.problem:
        return False, 100.0, acct.problem
    if acct.disabled:
        return False, 100.0, "disabled in cswap"
    if not acct.fresh(now, room.max_age):
        return False, 100.0, "cswap's reading is stale"
    if not acct.has_core():
        return False, 100.0, "cswap's reading is incomplete"
    cap = cap_pct(cfg, acct.number) if in_flight else None
    b = bars(cfg, in_flight, relaxed, acct.number)
    worst = 0.0
    for w in acct.live(now):
        if not applies(w.name, models):
            continue
        if _target_blocked_by(w, b, cfg, now, cap, agents):
            if cap is not None:
                return False, w.pct, (f"{label(w.name, room)} {pct_text(w.pct)} (no room for {agents} agent(s) at "
                                      f"{win_cost(w, cfg):g} points each under the research cap {cap:.0f}%)")
            return False, w.pct, f"{label(w.name, room)} {pct_text(w.pct)} (a target must be below {_bar(w, b, cfg, now):.0f}%)"
        worst = max(worst, w.pct)
    return True, worst, ""


def daemon_blocks(room: RoomView, acct: AccountRoom, now: float) -> str | None:
    """Why the running cswap daemon would switch straight away from `acct`, or None."""
    binding = daemon_binding(acct, room.daemon, now)
    if binding < room.daemon["threshold"]:
        return None
    return (f"the running cswap daemon (threshold {room.daemon['threshold']:.0f}%, autoswitch.model "
            f"{', '.join(room.daemon['models']) or 'unset'}) sees it at {pct_text(binding)} and would switch "
            "straight back")


def eligibility(room: RoomView, acct: AccountRoom, models, cfg: dict, in_flight: bool, now: float,
                relaxed: bool = False, agents: int = 1) -> tuple:
    """(ok, worst pct, why not) for `acct` as a switch target for work on `models`: it has
    room (fits) and the running cswap daemon will not leave it."""
    ok, worst, why = fits(room, acct, models, cfg, in_flight, now, relaxed, agents)
    if not ok:
        return ok, worst, why
    block = daemon_blocks(room, acct, now)
    return (False, worst, block) if block else (True, worst, "")


def standby(room: RoomView | None, models, cfg: dict, in_flight: bool, now: float, relaxed: bool = False,
            agents: int = 1):
    """The best account other than the active one with room for work on `models` (under the
    research cap: for `agents` agents), or None."""
    if room is None:
        return None
    best, best_worst = None, None
    for acct in room.others():
        ok, worst, _ = eligibility(room, acct, models, cfg, in_flight, now, relaxed, agents)
        if ok and (best is None or worst < best_worst):
            best, best_worst = acct, worst
    return best


def first_free(room: RoomView | None, a: Assessment, models, cfg: dict, in_flight: bool, now: float,
               include_tight: bool = False, relaxed: bool = False, relaxed_targets: bool = False) -> dict | None:
    """When the first account will have room for `models`: {"account", "at"} (per account the
    latest reset among the windows that block it; the earliest of those). With include_tight
    the launch floor blocks too (a Workflow launch or resume) - with relaxed, not on a scarce
    weekly window below the workflow line (weekly_launch_to_line); relaxed_targets judges the
    other accounts on the relaxed bars (the sentinel's choice of where a resume goes)."""
    rows = []

    def in_band(w) -> bool:              # below the workflow line of the window's own account
        return relaxed and is_weekly(w.name) and w.pct < weekly_line_pct(cfg, True, getattr(w, "account", None))

    tight = [w.resets_at for w in a.tight if not in_band(w)] if include_tight else []
    blocking = [o[2] for o in a.over] + tight
    if blocking:
        if all(isinstance(r, (int, float)) for r in blocking):
            rows.append({"account": room.active if room is not None else "active", "at": max(blocking)})
    elif not a.hard:
        rows.append({"account": room.active if room is not None else "active", "at": now})
    if room is not None:
        for acct in room.others():
            if acct.problem or acct.disabled or not acct.has_core():
                continue
            b = bars(cfg, in_flight, relaxed_targets, acct.number)
            cap = cap_pct(cfg, acct.number) if in_flight else None
            blocking = [w for w in acct.live(now) if applies(w.name, models)
                        and _target_blocked_by(w, b, cfg, now, cap, 1)]
            daemon_models = [str(m).lower() for m in room.daemon.get("models") or []]
            blocking += [w for w in acct.live(now) if w.pct >= room.daemon["threshold"]
                         and (scope_of(w.name) is None or "all" in daemon_models or scope_of(w.name) in daemon_models)]
            if not blocking:
                continue
            resets = [w.resets_at for w in blocking]
            if all(isinstance(r, (int, float)) for r in resets):
                rows.append({"account": acct.number, "at": max(resets)})
    return min(rows, key=lambda r: r["at"]) if rows else None


class Verdict:
    def __init__(self, ok: bool, how: str, standby_account, assessment: Assessment, free: dict | None,
                 target_models=None, relaxed: bool = False):
        self.ok = ok
        self.how = how                  # "active" | "switch" | "cswap" | "wait"
        self.standby = standby_account
        self.assessment = assessment
        self.first_free = free
        self.target_models = target_models
        # True when the room is a scarce weekly between the launch floor and the workflow line
        # (weekly_launch_to_line): one batch, and no account had more
        self.relaxed = relaxed


SAME = object()


def blocked(kind: str, a: Assessment) -> bool:
    """Is the active account closed to this work? kind "workflow": the launch floor too."""
    return a.hard or bool(a.over) or (kind == "workflow" and bool(a.tight))


def weekly_to_line(cfg: dict) -> bool:
    return bool(never_idle.setting(cfg, "weekly_launch_to_line"))


def verdict(kind: str, windows: list, room: RoomView | None, models, cfg: dict, in_flight: bool, now: float,
            models_in_use=SAME, switching: bool = True, relaxed_targets: bool = False, agents: int = 1) -> Verdict:
    """Can work on `models` proceed? kind "workflow" (a Workflow launch or resume: the launch
    floor applies) or "call" (the pause line). THE predicate of the gate (every call) and of
    the sentinel's exit (critic must-fix 2), so the two can never disagree:

      active - the active account has room: proceed (relaxed: a Workflow call on a scarce weekly
               between the launch floor and the workflow line, no account having more room);
      switch - guard switching on: another account has room for every model in use, the guard
               switches to it (the gate allows the call; the sentinel waits for the switch);
      cswap  - guard switching off or held after a fight: cswap's own standby exists and cswap
               switches by itself - below the hard ceiling the work proceeds on the active
               account meanwhile (ok, as the gate allows it), at the hard ceiling it waits;
      wait   - no account has room; first_free says when the first one frees.

    relaxed_targets (the sentinel only, choosing where a resume goes): when no account clears the
    strict bars, an account whose scarce weekly windows sit below the workflow line is a switch
    target for a Workflow call - the switch lands before the session wakes, and the gate then
    judges the resume on that account (the relaxed "active" above). The gate never switches onto
    such an account with work in flight.

    models_in_use: the models a switch moves (default `models`; None = unknown = every model
    allowance must have room); a callable is called only when the active account is blocked.

    Under the research cap (cap_pct) autonomous work is judged by assess's capped rules and a
    target needs room for `agents` agents (the agents in flight a switch moves); nothing is relaxed."""
    # a Workflow launch is judged on the lines and bars the run will work under (the reserve, the cap)
    autonomous = in_flight or kind == "workflow"
    a = assess(windows, models, cfg, in_flight, now, autonomous=autonomous)
    if not blocked(kind, a):
        return Verdict(True, "active", None, a, None, models)
    if models_in_use is SAME:
        target_models = models
    elif callable(models_in_use):
        target_models = models_in_use()
    else:
        target_models = models_in_use
    if switching:
        sb = standby(room, target_models, cfg, autonomous, now, agents=agents)
        if sb is not None:
            return Verdict(True, "switch", sb, a, None, target_models)
    elif room is not None:
        sb = room.view.standby(now)              # cswap's own rule (README "Two accounts (cswap)")
        if sb is not None:
            return Verdict(not a.hard, "cswap", sb, a, None, target_models)
    relax = kind == "workflow" and weekly_to_line(cfg) and not (autonomous and cap_pct(cfg) is not None)
    if relax and a.tight_weekly_only(cfg):
        return Verdict(True, "active", None, a, None, models, relaxed=True)
    if relax and relaxed_targets and switching:
        sb = standby(room, target_models, cfg, autonomous, now, relaxed=True)
        if sb is not None:
            return Verdict(True, "switch", sb, a, None, target_models, relaxed=True)
    return Verdict(False, "wait", None, a,
                   first_free(room, a, target_models, cfg, autonomous, now, include_tight=(kind == "workflow"),
                              relaxed=relax, relaxed_targets=relax and relaxed_targets),
                   target_models)


# --- who is calling, on which model ----------------------------------------------------------

def _agent_transcript_by_id(session_dir: str | None, agent_id) -> Path | None:
    if not session_dir or not isinstance(agent_id, str) or not agent_id.replace("-", "").isalnum():
        return None
    base = Path(session_dir) / "subagents"
    direct = base / f"agent-{agent_id}.jsonl"
    if direct.exists():
        return direct
    hits = list(base.glob(f"workflows/*/agent-{agent_id}.jsonl"))
    return hits[0] if len(hits) == 1 else None


def parent_path(payload: dict) -> Path | None:
    tp = payload.get("transcript_path")
    if not isinstance(tp, str) or not tp or _SUBAGENT_RE.match(tp):
        return None
    return Path(tp)


def is_parent_call(payload: dict, attribution: dict | None, has_activity: bool) -> bool:
    """The session's own parent made this call. The CLI tags a subagent's call with agent_id (and
    agent_type) and the parent's with neither (hook payloads, 2026-09-20), and writes the parent's
    tool_use to its transcript only after the hook ran, so attribution never finds a parent call:
    a call no agent transcript holds and that names no agent is the parent's (2026-10-14: the
    Opus parent was refused three times as "model unknown" over a spent Fable weekly)."""
    if attribution:
        return attribution.get("kind") == "parent"
    return not has_activity or not payload.get("agent_id")


def caller_models(payload: dict, tool_name: str, tool_input: dict, ctx: dict, attribution: dict | None):
    """The models the call's work runs on, or None when unknown (then every scoped window
    binds it - the conservative reading)."""
    session_dir = ctx.get("session_dir")
    parent = parent_path(payload)
    if tool_name == "Workflow":
        parent_model = transcripts.last_model(parent) if parent is not None else None
        if parent_model is None:
            return None
        models = {parent_model}
        rid = tool_input.get("resumeFromRunId")
        if isinstance(rid, str) and rid and session_dir and transcripts.run_exists(session_dir, rid):
            # a resume starts with the run's unfinished work, not with every model its script pins
            # (verify round 1 F1: an Opus build phase judged as Fable work)
            return sorted(models | transcripts.resume_models(session_dir, rid))
        text = tool_input.get("script") if isinstance(tool_input.get("script"), str) else ""
        path = tool_input.get("scriptPath")
        if isinstance(path, str) and path:
            try:
                text += "\n" + Path(path).read_text()
            except OSError:
                pass
        return sorted(models | transcripts.script_models(text))
    by_id = _agent_transcript_by_id(session_dir, payload.get("agent_id"))
    if by_id is not None:
        m = transcripts.agent_model(by_id)
        return [m] if m else None
    if attribution and attribution.get("kind") in ("workflow", "plain"):
        m = transcripts.agent_model(attribution.get("agent_file"))
        return [m] if m else None
    if is_parent_call(payload, attribution, bool(ctx.get("has_subagent_activity"))):
        m = transcripts.last_model(parent) if parent is not None else None
        return [m] if m else None
    return None


def models_in_use(ctx: dict, payload: dict, own) -> list | None:
    """Every model the session has at work: the caller's, the parent's and each in-flight
    agent's (a switch moves all of them). None when any is unknown."""
    if own is None:
        return None
    models = set(own)
    parent = parent_path(payload)
    if parent is not None:
        m = transcripts.last_model(parent)
        if m is None:
            return None
        models.add(m)
    session_dir = ctx.get("session_dir")
    for run in ctx.get("live_runs") or []:
        fallback = None
        for _aid, _started, path in transcripts.agents_in_flight(session_dir, run["run_id"]):
            m = transcripts.agent_model(path)
            if m is None:
                if fallback is None:
                    fallback = transcripts.run_models(session_dir, run["run_id"])
                if not fallback:
                    return None
                models |= fallback
            else:
                models.add(m)
    return sorted(models)


# --- words ------------------------------------------------------------------------------------

def label(name: str, room: RoomView | None = None) -> str:
    scope = scope_of(name)
    if scope is None:
        return name
    names = room.scope_names() if room is not None else {}
    return f"{names.get(scope, scope.capitalize())} weekly"


def pct_text(p: float) -> str:
    return f"{p:.0f}%" if abs(p - round(p)) < 0.05 else f"{p:.1f}%"


def win_text(w: Win, room: RoomView | None, cfg: dict, now: float) -> str:
    text = f"{label(w.name, room)} {pct_text(w.pct)}"
    if w.resets_at is not None:
        text += " (resets " + time.strftime("%a %H:%M", time.localtime(w.resets_at))
        text += ", near its reset: used to the hard ceiling)" if not is_scarce(w, cfg, now) else ")"
    if getattr(w, "note", ""):
        text += f" [{w.note}]"
    return text


def models_label(models) -> str:
    if models is None:
        return "this work (model unknown, so every model allowance counts)"
    fams = sorted({transcripts.family(m) or str(m) for m in models})
    return "this work (" + ", ".join(fams) + ")"


def _classes(room: RoomView | None) -> dict:
    """Model classes to report room for: one per scoped name, plus "other"."""
    names = room.scope_names() if room is not None else {}
    classes = {names[s]: [s] for s in sorted(names)}
    classes["other"] = ["other-model"]
    return classes


def room_by_class(room: RoomView, acct: AccountRoom, windows: list, cfg: dict, in_flight: bool, now: float) -> dict:
    out = {}
    for name, models in _classes(room).items():
        if acct.number == room.active:
            a = assess(windows, models, cfg, in_flight, now)
            out[name] = not a.hard and not a.over
        else:
            out[name] = fits(room, acct, models, cfg, in_flight, now)[0]
    return out


def room_phrase(classes: dict, room: RoomView) -> str:
    scoped = [n for n in classes if n != "other"]
    if all(classes.values()):
        return "room for all work"
    if classes.get("other"):
        missing = [n for n in scoped if not classes[n]]
        return "room for non-" + "/".join(missing) + " work only"
    if any(classes.values()):
        return "room for " + "/".join(n for n in scoped if classes[n]) + " work only"
    return "no room"


def room_text(room: RoomView | None, windows: list, models, cfg: dict, in_flight: bool, now: float,
              models_in_use_=SAME) -> str:
    """Per account: readings, and which work it has room for; then where THIS work can go."""
    if room is None:
        return ""
    parts = []
    for acct in room.ordered():
        ws = windows if acct.number == room.active else acct.live(now)
        readings = ", ".join(win_text(w, room, cfg, now) for w in ws) or "no reading"
        tag = " (active)" if acct.number == room.active else ""
        stale = "" if acct.number == room.active or acct.fresh(now, room.max_age) else " [cswap reading stale]"
        phrase = room_phrase(room_by_class(room, acct, windows, cfg, in_flight, now), room)
        target = models if models_in_use_ is SAME else models_in_use_
        if acct.number != room.active and fits(room, acct, target, cfg, in_flight, now)[0]:
            block = daemon_blocks(room, acct, now)
            if block:
                phrase += (f"; not switched to for {models_label(models)}: {block} - owner action: "
                           "python3 claude-usage-guard/install_never_idle.py --apply-cswap, then restart cswap auto")
        parts.append(f"account {acct.number}{tag}: {readings}{stale} - {phrase}")
    a = assess(windows, models, cfg, in_flight, now)
    target = models if models_in_use_ is SAME else models_in_use_
    sb = standby(room, target, cfg, in_flight, now)
    if not a.hard and not a.over:
        tail = f"For {models_label(models)}: the active account {room.active} has room."
    elif sb is not None:
        tail = f"For {models_label(models)}: account {sb.number} has room."
    else:
        free = first_free(room, a, target, cfg, in_flight, now)
        when = (time.strftime("%a %H:%M", time.localtime(free["at"])) + f" (account {free['account']})") if free else "unknown"
        tail = f"For {models_label(models)}: no account has room now; the first frees at {when}."
    return "Accounts - " + "; ".join(parts) + ". " + tail


def recommended_batch(windows: list, cfg: dict, now: float, stages: int = 1, models=None) -> tuple:
    """Agents per batch for a fan-out: what fits under the line on every scarce window
    (and under the hard ceiling on a weekly window near its reset), per pipeline stage; under the
    research cap, what fits under the cap of the window's account on every window (room_for)."""
    cap = int(never_idle.number(cfg, "max_agents_in_flight")) or 6
    hard = hard_pct(cfg)
    research_cap = cap_pct(cfg)
    fits, notes = [], []
    for w in windows:
        if not applies(w.name, models):
            continue
        if research_cap is not None:
            top = win_cap(w, cfg)
        else:
            own = getattr(w, "account", None)      # the run stop of the window's own account
            top = ((weekly_line_pct(cfg, True, own) if is_weekly(w.name) else line_pct(cfg, True, own))
                   if is_scarce(w, cfg, now) else hard)
        cost = win_cost(w, cfg)
        n = int(math.floor(max(0.0, top - w.pct) / cost)) if cost > 0 else cap
        fits.append(n)
        notes.append(f"{w.name} {pct_text(w.pct)}: {max(0.0, top - w.pct):.0f} points to {top:.0f}% = {n} agent(s) "
                     f"at {cost:g} points each")
    n = min(fits) if fits else cap
    n = n // max(1, int(stages))
    n = max(1, min(cap, n))
    return n, notes


# --- pause episodes, one per window ------------------------------------------------------------

def load_episodes() -> dict:
    """{window: {"started_at", "resets_at"}} from pause_episode.json. A file in the one-window
    shape (the legacy path's, or written by hand) reads as that one window."""
    ep = load_pause_episode()
    if not ep:
        return {}
    wins = ep.get("windows")
    if isinstance(wins, dict):
        return {str(k): v for k, v in wins.items()
                if isinstance(v, dict) and isinstance(v.get("started_at"), (int, float))}
    name = ep.get("window")
    return {str(name): {"started_at": float(ep["started_at"]), "resets_at": ep.get("resets_at")}} if name else {}


def save_episodes(eps: dict) -> None:
    """One file for every window; its top-level fields are the earliest episode (the legacy shape,
    so turning never_idle off reads it unchanged)."""
    if not eps:
        clear_pause_episode()
        return
    name, first = min(eps.items(), key=lambda kv: kv[1]["started_at"])
    save_pause_episode({"started_at": first["started_at"], "window": name, "resets_at": first.get("resets_at"),
                        "windows": eps})


def episode_for(caller_over: list, any_over: list, now: float, create: bool) -> dict | None:
    """The pause episode that applies to a caller: the earliest episode among the windows over its
    line. Episodes are kept per window: one starts when a call first finds its window over the line
    while agents are in flight (create), and ends when that window is over the line for no work at
    all (any_over: every model applies) or resets. One shared episode was ended by any call below
    ITS line - an Opus call ended the episode of a Fable allowance at its line, and a Fable agent
    started after the line then passed as already running."""
    eps = load_episodes()
    live = {o[0] for o in any_over}
    changed = False
    for name in list(eps):
        r = eps[name].get("resets_at")
        if name not in live or (isinstance(r, (int, float)) and now >= float(r)):
            del eps[name]
            changed = True
    if create:
        for o in caller_over:
            if o[0] not in eps:
                eps[o[0]] = {"started_at": now, "resets_at": o[2]}
                changed = True
    if changed:
        save_episodes(eps)
    mine = [eps[o[0]] for o in caller_over if o[0] in eps]
    if not mine:
        return None
    first = min(mine, key=lambda e: e["started_at"])
    return {"started_at": float(first["started_at"]), "resets_at": first.get("resets_at")}
