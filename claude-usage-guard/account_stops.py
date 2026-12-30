"""claude-usage-guard: the per-account shares - one validator, the run stop of an account.

A module of its own, importing no other module of this folder, so that guard_common.py and scopes.py both
take these from here: either of the two then imports and runs beside an older or newer copy of the other (the
install replaces the folder's files one after another under running hooks; verify round 1 of 2026-12-06,
must-fix 1). The install copies new files first, so this module is always there before a file that needs it.

Since 2026-12-06 one account may have a stop of its own: account_workflow_threshold {"2": 0.97} beside
workflow_threshold 0.93.
Python 3.9: the hook runs /usr/bin/python3 3.9.6.
"""
from __future__ import annotations

import math

# workflow_threshold when the config has none (guard_common.DEFAULT_CONFIG takes it from here)
WORKFLOW_THRESHOLD_DEFAULT = 0.85


def account_share(table, account) -> float | None:
    """The share `table` (a map from cswap account number, as a string, to a share) gives `account`: a
    finite number above 0 and at most 1 that is not a bool, else None - also for an unknown account
    (None), one not listed, and a table that is not a map. The one validator of every per-account share
    (account_autonomous_cap, account_workflow_threshold)."""
    if account is None or not isinstance(table, dict):
        return None
    value = table.get(str(account))
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if math.isfinite(value) and 0 < value <= 1 else None


def run_stop(cfg: dict, account=None) -> float:
    """The run stop share of `account` (a cswap account number): the pause line while a workflow is in
    flight, before the min with `threshold`. Its account_workflow_threshold share when valid, else
    workflow_threshold. An unknown account (None): the lowest of workflow_threshold and every valid
    listed share, so not knowing the account never loosens the stop."""
    try:
        stop = float(cfg.get("workflow_threshold", WORKFLOW_THRESHOLD_DEFAULT))
    except (TypeError, ValueError):
        stop = float(WORKFLOW_THRESHOLD_DEFAULT)
    table = cfg.get("account_workflow_threshold", {})
    if account is not None:
        own = account_share(table, account)
        return stop if own is None else own
    shares = [account_share(table, k) for k in table] if isinstance(table, dict) else []
    return min([stop] + [s for s in shares if s is not None])


def takes_account(fn) -> bool:
    """Does `fn` take an `account` argument? A caller hands the account only to a function that takes it,
    so a new caller also runs beside an older file of the folder whose function takes none (the install
    replaces files one by one); the older function then judges as it always did."""
    code = getattr(fn, "__code__", None)
    if code is None:
        return False
    return "account" in code.co_varnames[:code.co_argcount + code.co_kwonlyargcount]
