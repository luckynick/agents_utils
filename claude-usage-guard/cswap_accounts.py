"""claude-usage-guard: read-only view of claude-swap (`cswap`) accounts.

The owner runs several Claude accounts and `cswap auto`, which polls every
account's usage and, when the ACTIVE account's binding window (the higher of
its 5h/7d utilisation, plus the per-model weekly windows named in
`autoswitch.model`) reaches `autoswitch.threshold`, switches to the account
with the most headroom. A candidate must itself sit below the threshold and
beat the active account by `autoswitch.hysteresisPct`. So "over the limit"
is a property of the active account, not of the owner's capacity.

This module reads cswap's state files and never writes them:

  <cswap dir>/cache/usage.json        schemaVersion 2; accounts{num: {lastGood:
                                      {five_hour|seven_day: {pct, resets_at ISO},
                                      scoped: [{name, pct, resets_at}]}, fetchedAt,
                                      lastError, backoffUntil, authDeadStrikes}}
  <cswap dir>/sequence.json           activeAccountNumber, sequence [nums],
                                      accounts{num: {uuid, organizationUuid,
                                      ..., disabled: true}}
  <cswap dir>/autoswitch_state.json   lastSwitchAt (epoch), lastSwitchTo,
                                      quarantine{num: ...}
  <cswap dir>/settings.json           autoswitch{threshold, hysteresisPct, model}
                                      (absent keys = cswap's defaults 90 / 10 / none)

Anything missing, unparsable or of an unknown schema yields no view (None),
and every caller then behaves exactly as with one account.
"""
from __future__ import annotations

import json
import os
import time
from datetime import datetime
from pathlib import Path

from guard_common import DEFAULT_CONFIG, format_reset, guard_dir

CSWAP_DIR_ENV = "CLAUDE_USAGE_GUARD_CSWAP_DIR"
CSWAP_LOG_FILE = "cswap.log"
CSWAP_LOG_MAX_BYTES = 256 * 1024
CSWAP_LOG_KEEP_LINES = 1000

USAGE_SCHEMA_VERSION = 2

# cswap's own defaults and clamps (claude_swap/settings.py, SETTING_SPECS).
CSWAP_DEFAULT_THRESHOLD = 90.0
CSWAP_DEFAULT_HYSTERESIS = 10.0
_THRESHOLD_RANGE = (50.0, 99.9)
_HYSTERESIS_RANGE = (0.0, 50.0)

# claude_swap/usage_store.py: one permanent-auth failure marks a token dead.
AUTH_DEAD_STRIKES = 1

# How long after a hard-ceiling denial with a standby account the paused
# parent's alarm should fire: cswap ticks every 60 s (plus ~30 s for a
# running Claude Code to pick the new credentials up); the alarm adds its
# own margin on top.
SWITCH_WAIT_SECONDS = 120


def cswap_dir(cfg: dict) -> Path | None:
    """Where cswap keeps its state, or None when cswap awareness is off."""
    if not cfg.get("cswap_aware", DEFAULT_CONFIG["cswap_aware"]):
        return None
    raw = os.environ.get(CSWAP_DIR_ENV) or cfg.get("cswap_dir") or DEFAULT_CONFIG["cswap_dir"]
    return Path(str(raw)).expanduser()


def _read_json(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError, UnicodeDecodeError):
        return None
    return data if isinstance(data, dict) else None


def _epoch(iso: object) -> float | None:
    if not isinstance(iso, str) or not iso:
        return None
    try:
        return datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _num(value: object) -> float | None:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _clamp(value: object, default: float, lo: float, hi: float) -> float:
    v = _num(value)
    return default if v is None else min(max(v, lo), hi)


def _model_names(value: object) -> tuple[str, ...]:
    """cswap's parse_model_names: comma-separated, trimmed, case-insensitively deduped."""
    if not isinstance(value, str) or not value:
        return ()
    seen: dict[str, str] = {}
    for part in value.split(","):
        name = part.strip()
        if name and name.lower() not in seen:
            seen[name.lower()] = name
    return tuple(seen.values())


def active_account(cfg: dict) -> str | None:
    """The account cswap has active right now (sequence.json), or None."""
    d = cswap_dir(cfg)
    if d is None:
        return None
    seq = _read_json(d / "sequence.json")
    active = (seq or {}).get("activeAccountNumber")
    return str(active) if isinstance(active, (int, str)) and str(active) else None


def account_ids(cfg: dict, number: str) -> tuple[str | None, str | None] | None:
    """(uuid, organizationUuid) cswap records for account `number` in
    sequence.json, or None. The e-mail next to them is never returned."""
    d = cswap_dir(cfg)
    if d is None or number is None:
        return None
    rec = ((_read_json(d / "sequence.json") or {}).get("accounts") or {}).get(str(number))
    if not isinstance(rec, dict):
        return None
    uuid, org = rec.get("uuid"), rec.get("organizationUuid")
    return (uuid if isinstance(uuid, str) and uuid else None, org if isinstance(org, str) and org else None)


CORE_WINDOWS = ("five_hour", "seven_day")


def core_windows(cfg: dict | None, number: object) -> tuple[str, ...]:
    """The windows an account's reading must hold to be complete: both, or the weekly one alone for
    an account the owner declared to have no five-hour limit (accounts_without_five_hour). Since
    2026-11-30 one plan has no five-hour limit; such an account's reading
    holds weekly windows only, and the guard called it incomplete - 'no room' at 0% used - so no
    work ever moved to it. An undeclared account keeps the rule: a reading without five_hour may be
    a failed parse, and fails closed."""
    declared = cfg.get("accounts_without_five_hour") if isinstance(cfg, dict) else None
    names = {str(n) for n in declared} if isinstance(declared, (list, tuple, set)) else set()
    return ("seven_day",) if str(number) in names else CORE_WINDOWS


class Account:
    """One account's cswap reading: the windows cswap decides on (5h, 7d and
    the scoped model windows named in autoswitch.model), when it was fetched,
    and whether cswap would rotate onto it at all."""

    def __init__(self, number: str, row: dict, record: dict | None, in_sequence: bool,
                 quarantined: bool, models: tuple[str, ...], now: float):
        self.number = number
        self.core_windows: tuple[str, ...] = CORE_WINDOWS      # load_view / scopes.load_room set it per account
        self.fetched_at = _num(row.get("fetchedAt"))
        self.disabled = bool((record or {}).get("disabled"))
        self.windows: list[tuple[str, float, float | None]] = []
        good = row.get("lastGood")
        if isinstance(good, dict):
            for key in ("five_hour", "seven_day"):
                w = good.get(key)
                if isinstance(w, dict) and _num(w.get("pct")) is not None:
                    self.windows.append((key, float(w["pct"]), _epoch(w.get("resets_at"))))
            wanted = {m.lower() for m in models}
            scoped = good.get("scoped")
            if wanted and isinstance(scoped, list):
                for s in scoped:
                    if (isinstance(s, dict) and isinstance(s.get("name"), str) and _num(s.get("pct")) is not None
                            and ("all" in wanted or s["name"].lower() in wanted)):
                        self.windows.append((s["name"], float(s["pct"]), _epoch(s.get("resets_at"))))
        backoff = _num(row.get("backoffUntil"))
        self.problem: str | None = None
        if not in_sequence:
            self.problem = "not in cswap's rotation"
        elif quarantined:
            self.problem = "quarantined by cswap"
        elif row.get("lastError"):
            self.problem = f"last usage fetch failed ({row.get('lastError')})"
        elif backoff is not None and backoff > now:
            self.problem = "in cswap's fetch backoff"
        elif int(_num(row.get("authDeadStrikes")) or 0) >= AUTH_DEAD_STRIKES:
            self.problem = "credentials rejected"

    def fresh(self, now: float, max_age: float) -> bool:
        return self.fetched_at is not None and 0 <= now - self.fetched_at <= max_age

    def has_core_windows(self) -> bool:
        names = {n for n, _, _ in self.windows}
        return set(self.core_windows) <= names

    def live(self, now: float) -> list[tuple[str, float, float | None]]:
        """Windows whose reset has not passed (a passed reset means ~0% now)."""
        return [(n, p, r) for n, p, r in self.windows if r is None or r > now]

    def over(self, limit_pct: float, now: float) -> list[tuple[str, float, float | None]]:
        return [(n, p, r) for n, p, r in self.live(now) if p >= limit_pct]

    def binding_pct(self, now: float) -> float:
        return max([p for _, p, _ in self.live(now)] or [0.0])

    def readings(self) -> str:
        return ", ".join(f"{n} {p:.1f}%" for n, p, _ in self.windows)

    def as_state(self) -> dict:
        """This reading in the guard's state.json shape (used_percentage 0-100,
        resets_at epoch); a scoped model window is named seven_day_<model>."""
        windows = {}
        for name, pct, resets_at in self.windows:
            key = name if name in ("five_hour", "seven_day") else f"seven_day_{name.lower()}"
            entry: dict = {"used_percentage": pct}
            if resets_at is not None:
                entry["resets_at"] = resets_at
            windows[key] = entry
        return {"captured_at": self.fetched_at, "source": "cswap", "cswap_account": self.number,
                "windows": windows}


class CswapView:
    def __init__(self, active: str, sequence: list[str], accounts: dict[str, Account], threshold: float,
                 hysteresis: float, models: tuple[str, ...], last_switch_at: float | None, max_age: float):
        self.active = active
        self.sequence = sequence
        self.accounts = accounts
        self.threshold = threshold
        self.hysteresis = hysteresis
        self.models = models
        self.last_switch_at = last_switch_at
        self.max_age = max_age

    @property
    def standby_limit(self) -> float:
        """A standby must sit below cswap's (threshold - hysteresis): below the
        threshold so landing there does not re-trigger, and far enough below
        that cswap's hysteresis rule accepts it against an active account at
        its threshold."""
        return self.threshold - self.hysteresis

    def active_fresh(self, now: float) -> bool:
        acct = self.accounts.get(self.active)
        return acct is not None and acct.fresh(now, self.max_age)

    def others(self) -> list[Account]:
        """Accounts other than the active one that cswap would rotate onto
        (in its sequence, not disabled), fresh or not, usable or not."""
        return [self.accounts[n] for n in self.sequence
                if n != self.active and n in self.accounts and not self.accounts[n].disabled]

    def standby(self, now: float) -> Account | None:
        """The account cswap would move to — enabled, usable, fresh, with every
        window it decides on below standby_limit — or None. Requires a fresh
        reading of the ACTIVE account too: that is the evidence cswap auto is
        polling (and so will switch)."""
        if not self.active_fresh(now):
            return None
        best = None
        for acct in self.others():
            if acct.problem or not acct.fresh(now, self.max_age) or not acct.has_core_windows():
                continue
            if acct.over(self.standby_limit, now):
                continue
            if best is None or acct.binding_pct(now) < best.binding_pct(now):
                best = acct
        return best

    def superseded(self, state: dict | None) -> bool:
        """The guard's snapshot belongs to a previously active account: cswap
        switched after it was captured, or it is stamped with another account."""
        if not isinstance(state, dict):
            return False
        captured = _num(state.get("captured_at"))
        if self.last_switch_at is not None and captured is not None and self.last_switch_at > captured:
            return True
        stamp = state.get("cswap_account")
        return stamp is not None and str(stamp) != self.active

    def active_state(self, now: float) -> dict | None:
        """cswap's fresh reading of the active account as a guard snapshot."""
        if not self.active_fresh(now):
            return None
        return self.accounts[self.active].as_state()

    def all_full(self, active_over: list, now: float) -> dict | None:
        """When no account has room: every account's over windows and the
        moment the FIRST one frees (per account the latest reset among its
        over windows; the earliest of those). None unless every account cswap
        would rotate onto has a fresh, complete reading (else the guard does
        not know, and keeps its one-account message)."""
        others = [a for a in self.others() if not a.problem]
        if not others or not self.active_fresh(now):
            return None
        if any(not a.fresh(now, self.max_age) or not a.has_core_windows() or not a.over(self.standby_limit, now)
               for a in others):
            return None
        entries = [(self.active, list(active_over))] + [(a.number, a.over(self.standby_limit, now)) for a in others]
        rows = []
        for number, over in entries:
            resets = [r for _, _, r in over]
            frees_at = max(resets) if resets and all(r is not None for r in resets) else None
            rows.append({"account": number, "over": over, "frees_at": frees_at})
        known = [r for r in rows if r["frees_at"] is not None]
        if not known:
            return None
        first = min(known, key=lambda r: r["frees_at"])
        return {"accounts": rows, "first_account": first["account"], "first_free_at": first["frees_at"]}


def load_view(cfg: dict, now: float | None = None) -> CswapView | None:
    """cswap's state, or None when awareness is off or any required file is
    missing, unparsable or of an unknown schema."""
    if now is None:
        now = time.time()
    d = cswap_dir(cfg)
    if d is None:
        return None
    usage = _read_json(d / "cache" / "usage.json")
    seq = _read_json(d / "sequence.json")
    if usage is None or seq is None or usage.get("schemaVersion") != USAGE_SCHEMA_VERSION:
        return None
    rows = usage.get("accounts")
    active = seq.get("activeAccountNumber")
    sequence = seq.get("sequence")
    records = seq.get("accounts")
    if (not isinstance(rows, dict) or not isinstance(sequence, list) or not isinstance(records, dict)
            or not isinstance(active, (int, str)) or not str(active)):
        return None
    state = _read_json(d / "autoswitch_state.json") or {}
    raw_settings = _read_json(d / "settings.json") or {}
    auto = raw_settings.get("autoswitch") if isinstance(raw_settings.get("autoswitch"), dict) else {}
    threshold = _clamp(auto.get("threshold"), CSWAP_DEFAULT_THRESHOLD, *_THRESHOLD_RANGE)
    hysteresis = _clamp(auto.get("hysteresisPct"), CSWAP_DEFAULT_HYSTERESIS, *_HYSTERESIS_RANGE)
    models = _model_names(auto.get("model"))
    quarantine = state.get("quarantine") if isinstance(state.get("quarantine"), dict) else {}
    seq_nums = [str(n) for n in sequence if isinstance(n, (int, str))]
    accounts = {}
    for num, row in rows.items():
        if isinstance(row, dict):
            rec = records.get(str(num))
            accounts[str(num)] = Account(str(num), row, rec if isinstance(rec, dict) else None,
                                         str(num) in seq_nums, str(num) in quarantine, models, now)
            accounts[str(num)].core_windows = core_windows(cfg, num)
    try:
        max_age = float(cfg.get("cswap_max_age_seconds", DEFAULT_CONFIG["cswap_max_age_seconds"]))
    except (TypeError, ValueError):
        max_age = float(DEFAULT_CONFIG["cswap_max_age_seconds"])
    return CswapView(str(active), seq_nums, accounts, threshold, hysteresis, models,
                     _num(state.get("lastSwitchAt")), max_age)


def _until(resets_at: float | None) -> str:
    if resets_at is None:
        return "reset time unknown"
    return "until " + time.strftime("%a %H:%M", time.localtime(resets_at))


def all_full_text(view: CswapView, full: dict, now: float) -> str:
    """The pause-message sentence for 'every account is over its limit'."""
    parts = []
    for row in full["accounts"]:
        label = f"account {row['account']}" + (" (active)" if row["account"] == view.active else "")
        windows = ", ".join(f"{n} {p:.1f}% {_until(r)}" for n, p, r in row["over"])
        parts.append(f"{label}: {windows}")
    return (f". All cswap accounts are at their limits — " + "; ".join(parts)
            + f". account {full['first_account']} frees up first — "
            + format_reset(full["first_free_at"], now)
            + "; cswap switches to it then and the guard lifts")


def standby_text(view: CswapView, standby: Account) -> str:
    """For a hard-ceiling denial while cswap has somewhere to go."""
    return (f". cswap has a standby account — account {standby.number} ({standby.readings()}) — "
            f"and switches to it within a few minutes (account {view.active} is past cswap's "
            f"{view.threshold:.0f}% threshold); the guard lifts as soon as the switch lands")


def log_decision(decision: str, tool: str, view: CswapView, standby: Account, active_over: list) -> None:
    """One line per cswap-driven decision in <guard dir>/cswap.log. Bounded;
    never raises."""
    try:
        d = guard_dir()
        d.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y-%m-%dT%H:%M:%S")
        active = ", ".join(f"{n} {p:.1f}%" for n, p, _ in active_over) or "-"
        line = (f"{stamp} {decision} tool={tool or '-'} active={view.active} ({active}) "
                f"standby={standby.number} ({standby.readings()})\n")
        path = d / CSWAP_LOG_FILE
        with open(path, "a") as f:
            f.write(line)
        if path.stat().st_size > CSWAP_LOG_MAX_BYTES:
            lines = path.read_text().splitlines()[-CSWAP_LOG_KEEP_LINES:]
            path.write_text("\n".join(lines) + "\n")
    except Exception:  # noqa: BLE001 - diagnostics never block the gate
        pass
