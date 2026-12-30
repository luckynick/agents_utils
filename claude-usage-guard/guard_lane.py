"""Open or close the usage guard's one-run-at-a-time rule for ONE launch of the second-model lane.

The owner's okay, 2026-12-01: one second-model-only build may run beside the main run. The rule is opened
only for the seconds of that launch and closed right after; nothing else in the config is touched.

usage: guard_lane.py open | close | show
"""
import json
import os
import pathlib
import sys
import tempfile

CFG = pathlib.Path.home() / '.claude/usage-guard/config.json'
KEY = 'one_run_at_a_time'


def main() -> int:
    if len(sys.argv) != 2 or sys.argv[1] not in ('open', 'close', 'show'):
        print(__doc__)
        return 2
    cfg = json.loads(CFG.read_text())
    before = cfg.get(KEY)
    if sys.argv[1] == 'show':
        print(f'{KEY}: {before}')
        return 0
    cfg[KEY] = sys.argv[1] == 'close'
    fd, tmp = tempfile.mkstemp(dir=str(CFG.parent), prefix='.config.', suffix='.tmp')
    with os.fdopen(fd, 'w') as f:
        json.dump(cfg, f, indent=2)
        f.write('\n')
    os.replace(tmp, CFG)
    print(f'{KEY}: {before} -> {json.loads(CFG.read_text())[KEY]}')
    return 0


if __name__ == '__main__':
    sys.exit(main())
