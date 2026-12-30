"""Show or set the usage guard's run stop (the pause line with a workflow run in flight) in the live config.

The run stop is where the guard pauses a session with a run in flight and refuses new agents. Two keys:
  workflow_threshold          the global stop (0.93 live): every account not listed below, and work whose
                              account is unknown when no listed account is lower.
  account_workflow_threshold  a stop of its own per cswap account number, e.g. {"2": 0.97} (since 2026-12-06).
                              The guard reads it in scopes.line_pct and guard_common's pause path;
                              work whose account is unknown takes the lowest of the global stop and every listed one.
The stop never rises above `threshold`, and the research cap (account_autonomous_cap / autonomous_cap) still
stops autonomous work where it is lower. Nothing else in the config is touched; the file is replaced in one step.

usage: guard_workflow_line.py show
       guard_workflow_line.py set <share between 0.5 and 1, e.g. 0.93>
       guard_workflow_line.py set-account <account number> <share between 0.5 and 1, e.g. 0.97>
       guard_workflow_line.py unset-account <account number>
"""
import json
import os
import pathlib
import sys
import tempfile

CFG = pathlib.Path.home() / '.claude/usage-guard/config.json'
KEY = 'workflow_threshold'
ACCOUNT_KEY = 'account_workflow_threshold'


def _share(text: str):
    """The share as a float when it is between 0.5 and 1, else None."""
    try:
        share = float(text)
    except ValueError:
        return None
    return share if 0.5 <= share <= 1 else None


def _write(cfg: dict) -> None:
    fd, tmp = tempfile.mkstemp(dir=str(CFG.parent), prefix='.config.', suffix='.tmp')
    with os.fdopen(fd, 'w') as f:
        json.dump(cfg, f, indent=2)
        f.write('\n')
    os.replace(tmp, CFG)


def main(argv=None) -> int:
    args = sys.argv[1:] if argv is None else list(argv)
    shapes = {'show': 1, 'set': 2, 'set-account': 3, 'unset-account': 2}
    if not args or shapes.get(args[0]) != len(args):
        print(__doc__)
        return 2
    cfg = json.loads(CFG.read_text())
    if args[0] == 'show':
        print(f"{KEY}: {cfg.get(KEY)}; {ACCOUNT_KEY}: {cfg.get(ACCOUNT_KEY)}; threshold: {cfg.get('threshold')}; "
              f"autonomous_cap: {cfg.get('autonomous_cap')}; account_autonomous_cap: {cfg.get('account_autonomous_cap')}")
        return 0
    if args[0] == 'set':
        share = _share(args[1])
        if share is None:
            print('the share must be a number between 0.5 and 1')
            return 2
        before = cfg.get(KEY)
        cfg[KEY] = share
        _write(cfg)
        print(f"{KEY}: {before} -> {json.loads(CFG.read_text())[KEY]}")
        return 0
    account = args[1]
    if not account.isdigit():
        print('the account must be a cswap account number, e.g. 2')
        return 2
    table = cfg.get(ACCOUNT_KEY)
    table = dict(table) if isinstance(table, dict) else {}
    if args[0] == 'set-account':
        share = _share(args[2])
        if share is None:
            print('the share must be a number between 0.5 and 1')
            return 2
        before = table.get(account)
        table[account] = share
    else:
        before = table.pop(account, None)
    cfg[ACCOUNT_KEY] = table
    _write(cfg)
    print(f"{ACCOUNT_KEY}[{account}]: {before} -> {json.loads(CFG.read_text())[ACCOUNT_KEY].get(account)}")
    return 0


if __name__ == '__main__':
    sys.exit(main())
