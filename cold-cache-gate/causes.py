"""What an agent was doing right before each cold start: the last tool calls before a pause of over 5 minutes."""
import collections, json, os, re, sys
from datetime import datetime
from multiprocessing import Pool

P = os.path.expanduser('~/.claude/projects')
PRICES = [('fable-5-2', 8, .025), ('mythos-5-2', 8, .025), ('fable-5-1', 10, .025), ('mythos-5-1', 10, .025),
          ('fable-5', 10, .1), ('mythos', 10, .1), ('opus-5-6', 4, .05), ('opus-5-5', 4, .05), ('opus-5', 5, .1),
          ('opus-4', 5, .1), ('sonnet-5-6', 2, .05), ('sonnet-5-5', 2, .05), ('sonnet-5', 2, .1), ('sonnet-4', 3, .1),
          ('haiku-5-5', .1, .1), ('haiku', 1, .1)]
SLEEP = re.compile(r'\bsleep\s+(\d+(?:\.\d+)?)([smh]?)')
ARGS = sys.argv[1:]
SINCE = datetime.fromisoformat(ARGS[0]).timestamp() if ARGS else 0
UNTIL = datetime.fromisoformat(ARGS[1]).timestamp() if len(ARGS) > 1 else 1e12
ORDER = ['Bash in front: sleep of 270 s or more', 'Bash in front: timeout over 270 s', 'Bash in the background',
         'another tool', 'Bash in front: short or default timeout', 'no tool call']


def price(model):
    for key, p, r in PRICES:
        if key in (model or ''):
            return p, r


def label(tools):
    found = set()
    for name, inp in tools:
        if name != 'Bash':
            found.add('another tool')
            continue
        naps = [float(n) * {'': 1, 's': 1, 'm': 60, 'h': 3600}[u] for n, u in SLEEP.findall(inp.get('command') or '')]
        if inp.get('run_in_background'):
            found.add(ORDER[2])
        elif naps and max(naps) >= 270:
            found.add(ORDER[0])
        elif (inp.get('timeout') or 0) > 270000:
            found.add(ORDER[1])
        else:
            found.add(ORDER[4])
    return next((o for o in ORDER if o in found), ORDER[5])


def one(path):
    out, prev, cur, calls = [], None, None, 0
    try:
        with open(path, 'rb') as fh:
            for raw in fh:
                if b'"cache_read_input_tokens"' not in raw:
                    continue
                try:
                    d = json.loads(raw)
                except Exception:
                    continue
                m = d.get('message') or {}
                u = m.get('usage') or {}
                if d.get('type') != 'assistant' or not m.get('id') or m.get('model') == '<synthetic>' or not d.get('timestamp'):
                    continue
                ts = datetime.fromisoformat(d['timestamp'].replace('Z', '+00:00')).timestamp()
                if cur is None or cur['id'] != m['id']:
                    prev, cur = cur, {'id': m['id'], 'last': ts, 'tools': [],
                                      'pre': (u.get('input_tokens') or 0) + (u.get('cache_creation_input_tokens') or 0)
                                      + (u.get('cache_read_input_tokens') or 0)}
                    pr = price(m.get('model'))
                    if prev and pr and SINCE <= ts < UNTIL and ts - prev['last'] > 300 and prev['pre'] >= 20000 \
                            and cur['pre'] >= 0.8 * prev['pre']:
                        lost = min(max(0, prev['pre'] - (u.get('cache_read_input_tokens') or 0)),
                                   (u.get('cache_creation_input_tokens') or 0) + (u.get('input_tokens') or 0))
                        if lost >= 20000 and lost >= 0.25 * prev['pre']:
                            out.append((label(prev['tools']), ts - prev['last'], lost * (1.25 - pr[1]) * pr[0] / 1e6))
                cur['last'] = ts
                for block in m.get('content') or []:
                    if isinstance(block, dict) and block.get('type') == 'tool_use':
                        cur['tools'].append((block.get('name'), block.get('input') or {}))
                        inp = block.get('input') or {}
                        if block.get('name') == 'Bash' and SINCE <= ts < UNTIL and not inp.get('run_in_background') \
                                and (inp.get('timeout') or 0) > 270000 and cur['pre'] >= 40000:
                            calls += 1
    except Exception:
        pass
    return out, calls


if __name__ == '__main__':
    files = [os.path.join(root, n) for root, _, names in os.walk(P) if 'subagents' in root
             for n in names if n.endswith('.jsonl')]
    agg = collections.defaultdict(lambda: [0, 0.0, 0, 0])
    asked = agents = 0
    with Pool(8) as pool:
        for rows, calls in pool.imap_unordered(one, files, chunksize=16):
            asked += calls
            agents += calls > 0
            for what, gap, cost in rows:
                a = agg[what]
                a[0] += 1; a[1] += cost; a[2] += gap <= 600; a[3] += gap > 600
    n, cost = sum(a[0] for a in agg.values()), sum(a[1] for a in agg.values())
    print(f"agent cold starts after a pause of over 5 min: {n}, extra ${cost:,.0f}")
    for what in ORDER:
        a = agg[what]
        print(f"  {what:42} events {a[0]:>5}  extra ${a[1]:>6,.0f}  pause 5-10 min: {a[2]:>5}  longer: {a[3]:>5}")
    seen = sum(agg[o][1] for o in ORDER[:2])
    print(f"  the gate sees the first two before they start: ${seen:,.0f} = {seen / max(cost, 1):.0%} of the loss")
    print(f"  calls the gate would have refused (in front, timeout over 270 s, context of 40k tokens or more): "
          f"{asked} in {agents} agents")
