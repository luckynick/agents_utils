#!/bin/bash
# What the prompt cache of your agents cost you, and what the gate did: bash report.sh [SINCE [UNTIL]]
# Dates as 2026-12-30; without SINCE, the last 30 days. Reads the Claude Code transcripts (numbers only).
cd "$(dirname "$0")" || exit 1
HOME_DIR="${COLD_CACHE_GATE_DIR:-$HOME/.claude/cold-cache-gate}"
mkdir -p "$HOME_DIR"
SINCE=${1:-$(python3 -c 'import datetime; print(datetime.date.today() - datetime.timedelta(days=30))')}
python3 extract.py > /dev/null || exit 1
echo "== period from $SINCE ${2:+to $2}"
python3 analyze.py "$SINCE" $2 | sed -n '/^AGENTS/,/by month/p;/^FOLLOW-UP LINE/,$p'
echo "== what the agents did right before a cold start"
python3 causes.py "$SINCE" $2
echo "== what the gate did (gate.log)"
GATE_LOG="$HOME_DIR/gate.log" python3 - <<'PY'
import collections, json, os
path = os.environ['GATE_LOG']
rows = [json.loads(line) for line in open(path)] if os.path.exists(path) else []
refused = [r for r in rows if r.get('did') == 'refused']
per = collections.Counter(r.get('agent') for r in refused)
days = collections.Counter(r['at'][:10] for r in refused)
print(f"  refused {len(refused)} calls of {len(per)} agents; most for one agent: {max(per.values(), default=0)}; "
      f"let through with cold-cache-ok: {len(rows) - len(refused)}")
print('  refusals by day:', dict(sorted(days.items())[-14:]))
PY
