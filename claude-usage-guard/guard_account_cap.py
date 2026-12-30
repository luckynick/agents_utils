"""Show or set one account's own research cap in the usage guard's live config (account_autonomous_cap).

One account may work up to a cap of its own (say 0.97) while the others keep the global one. The guard
reads the key in scopes.cap_pct; an account not listed keeps the global autonomous_cap. Nothing else in the
config is touched; the file is replaced in one step.

usage: guard_account_cap.py show
       guard_account_cap.py set <account number> <share between 0 and 1, e.g. 0.97>
       guard_account_cap.py unset <account number>
"""
import json
import os
import pathlib
import sys
import tempfile

CFG = pathlib.Path.home() / '.claude/usage-guard/config.json'
KEY = 'account_autonomous_cap'


def main() -> int:
    args = sys.argv[1:]
    if not args or args[0] not in ('show', 'set', 'unset'):
        print(__doc__)
        return 2
    cfg = json.loads(CFG.read_text())
    caps = dict(cfg.get(KEY) or {})
    if args[0] == 'show':
        print(f"autonomous_cap: {cfg.get('autonomous_cap')}; {KEY}: {caps}")
        return 0
    if args[0] == 'set':
        if len(args) != 3:
            print(__doc__)
            return 2
        share = float(args[2])
        if not 0 < share <= 1:
            print('the share must be above 0 and at most 1')
            return 2
        before = caps.get(args[1])
        caps[args[1]] = share
    else:
        if len(args) != 2:
            print(__doc__)
            return 2
        before = caps.pop(args[1], None)
    cfg[KEY] = caps
    fd, tmp = tempfile.mkstemp(dir=str(CFG.parent), prefix='.config.', suffix='.tmp')
    with os.fdopen(fd, 'w') as f:
        json.dump(cfg, f, indent=2)
        f.write('\n')
    os.replace(tmp, CFG)
    print(f"{KEY}[{args[1]}]: {before} -> {json.loads(CFG.read_text())[KEY].get(args[1])}")
    return 0


if __name__ == '__main__':
    sys.exit(main())
