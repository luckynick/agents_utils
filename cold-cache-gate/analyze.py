"""How often a session's prompt cache went cold, what it cost at API prices, and what keeping it warm would have cost."""
import bisect, collections, json, os, sys
from datetime import datetime

HOME = os.path.expanduser(os.environ.get('COLD_CACHE_GATE_DIR') or '~/.claude/cold-cache-gate')
REC = os.path.join(HOME, 'requests.jsonl')
# python3 analyze.py [SINCE [UNTIL]]   dates as 2026-12-30; a request counts if SINCE <= its day < UNTIL
ARGS = sys.argv[1:]
PRICES = [('fable-5-2', 8, .025), ('mythos-5-2', 8, .025), ('fable-5-1', 10, .025), ('mythos-5-1', 10, .025),
          ('fable-5', 10, .1), ('mythos', 10, .1), ('opus-5-6', 4, .05), ('opus-5-5', 4, .05), ('opus-5', 5, .1),
          ('opus-4', 5, .1), ('sonnet-5-6', 2, .05), ('sonnet-5-5', 2, .05), ('sonnet-5', 2, .1), ('sonnet-4', 3, .1),
          ('haiku-5-5', .1, .1), ('haiku', 1, .1)]


def price(model):
    for key, p, r in PRICES:
        if key in (model or ''):
            return p, r
    return None


def when(ts):
    return datetime.fromisoformat(ts.replace('Z', '+00:00')).timestamp()


SINCE = datetime.fromisoformat(ARGS[0]).timestamp() if ARGS else 0
UNTIL = datetime.fromisoformat(ARGS[1]).timestamp() if len(ARGS) > 1 else 1e12
T, MID, TS, MODEL, IN, C5, C1, CC, CR, OUT = 0, 1, 2, 3, 4, 5, 6, 7, 8, 9
threads, agent_times = [], collections.defaultdict(list)
for line in open(REC):
    d = json.loads(line)
    by = collections.defaultdict(list)
    for r in d['r']:
        if not r[TS]:
            continue
        r[TS] = when(r[TS])
        if not SINCE <= r[TS] < UNTIL:
            continue
        by[r[T]].append(r)
    session = d['f'].split('/')[0] + '/' + d['f'].split('/')[1].replace('.jsonl', '')
    for name, recs in by.items():
        recs.sort(key=lambda r: r[TS])
        kind = d['k'] if name == 'main' else 'sub'
        threads.append((kind, name, session, recs))
        if kind != 'main':
            agent_times[session] += [r[TS] for r in recs]
for v in agent_times.values():
    v.sort()

seen, total, unknown = set(), collections.Counter(), collections.Counter()
ttl_tokens = collections.Counter()
for kind, name, session, recs in threads:
    for r in recs:
        if r[MID] in seen:
            continue
        seen.add(r[MID])
        pr = price(r[MODEL])
        if not pr:
            unknown[r[MODEL]] += r[IN] + r[CC] + r[CR]
            continue
        p, rd = pr
        rest = max(0, r[CC] - r[C5] - r[C1])
        cost = p * (r[IN] + 1.25 * (r[C5] + rest) + 2 * r[C1] + rd * r[CR] + 5 * r[OUT]) / 1e6
        total[kind] += cost
        total[kind, 'n'] += 1
        total[kind, 'write'] += p * (1.25 * (r[C5] + rest) + 2 * r[C1]) / 1e6
        total[kind, 'read'] += p * rd * r[CR] / 1e6
        total[kind, 'out'] += p * 5 * r[OUT] / 1e6
        ttl_tokens[kind, '1h'] += r[C1]
        ttl_tokens[kind, '5m'] += r[C5]

BUCKETS = [(60, '<1m'), (300, '1-5m'), (600, '5-10m'), (1800, '10-30m'), (3300, '30-55m'), (3600, '55-60m'),
           (3900, '60-65m'), (7200, '65m-2h'), (14400, '2-4h'), (28800, '4-8h'), (57600, '8-16h'), (86400, '16-24h'),
           (259200, '1-3d'), (1e12, '>3d')]


def bucket(gap):
    for limit, name in BUCKETS:
        if gap < limit:
            return name


done, events, hit = set(), [], collections.defaultdict(lambda: [0, 0])
resets = collections.Counter()
gaps_main = []          # (gap seconds, prefix, model, saved if the cache had been alive) for the keep-warm what-if
for kind, name, session, recs in threads:
    if name == 'side':
        continue
    ttl = None
    for p, c in zip(recs, recs[1:]):
        if p[C1] or p[C5]:
            ttl = '1h' if p[C1] >= p[C5] else '5m'
        if c[MID] in done:
            continue
        done.add(c[MID])
        pre_p, pre_c = p[IN] + p[CC] + p[CR], c[IN] + c[CC] + c[CR]
        gap = c[TS] - p[TS]
        pr = price(c[MODEL])
        saved = 0
        if pre_p >= 20000 and pr:
            if pre_c < 0.8 * pre_p:
                resets[kind] += 1
            else:
                same = p[MODEL] == c[MODEL]
                if same and ttl:
                    h = hit[kind, ttl, bucket(gap)]
                    h[0] += 1
                    h[1] += c[CR] >= 0.9 * pre_p
                lost = min(max(0, pre_p - c[CR]), c[CC] + c[IN])
                if lost >= 20000 and lost >= 0.25 * pre_p:
                    limit = 3600 if ttl == '1h' else 300
                    cause = 'ttl' if gap > limit else ('model' if not same else 'other')
                    w = 2 if c[C1] >= c[C5] else 1.25
                    cost = lost * (w - pr[1]) * pr[0] / 1e6
                    busy = False
                    if kind == 'main':
                        a = agent_times.get(session, [])
                        i = bisect.bisect_right(a, p[TS] + 60)
                        busy = i < len(a) and a[i] < c[TS] - 60 and (bisect.bisect_left(a, c[TS]) - i) >= 3
                    events.append((kind, cause, ttl, gap, lost, pre_p, c[MODEL], cost, c[TS], busy, same))
                    if cause == 'ttl':
                        saved = cost
        if kind == 'main' and ttl == '1h':
            gaps_main.append((gap, pre_p, p[MODEL], saved))
    if kind == 'main' and ttl == '1h' and recs:
        last = recs[-1]
        gaps_main.append((float('inf'), last[IN] + last[CC] + last[CR], last[MODEL], 0))

first = min(r[TS] for _, _, _, recs in threads for r in recs[:1])
last = max(r[TS] for _, _, _, recs in threads for r in recs[-1:])
print(f"period {datetime.fromtimestamp(first):%Y-%m-%d} .. {datetime.fromtimestamp(last):%Y-%m-%d}; threads {len(threads)}; requests {len(seen)}")
grand = sum(total[k] for k in ('main', 'sub', 'wf', 'other'))
print(f"\nSPEND at API prices: ${grand:,.0f}")
for k in ('main', 'sub', 'wf', 'other'):
    if total[k, 'n']:
        print(f"  {k:5} ${total[k]:>9,.0f}  requests {total[k, 'n']:>7}  cache writes ${total[k, 'write']:>8,.0f}  reads ${total[k, 'read']:>7,.0f}  output ${total[k, 'out']:>8,.0f}"
              f"  | written with 1h TTL {ttl_tokens[k, '1h'] / 1e6:,.0f}M tok, 5m {ttl_tokens[k, '5m'] / 1e6:,.0f}M tok")
if unknown:
    print('  models without a price (left out):', dict(unknown.most_common(5)))

print("\nIS THE CACHE STILL THERE? share of requests that read >=90% of the previous prompt, by pause before the request")
for kind in ('main', 'sub', 'wf'):
    for ttl in ('1h', '5m'):
        row = [(b, hit[kind, ttl, b]) for _, b in BUCKETS if hit[kind, ttl, b][0] >= 5]
        if row:
            print(f"  {kind}/{ttl}: " + '  '.join(f"{b} {h[1] / h[0]:.0%} ({h[0]})" for b, h in row))

print("\nCOLD STARTS with the context kept (>=20k tokens and >=25% of the prompt written again)")
agg = collections.defaultdict(lambda: [0, 0, 0.0])
for kind, cause, ttl, gap, lost, pre, model, cost, ts, busy, same in events:
    a = agg['main' if kind == 'main' else 'agents', cause]
    a[0] += 1; a[1] += lost; a[2] += cost
for (who, cause), (n, lost, cost) in sorted(agg.items()):
    print(f"  {who:6} {cause:5} events {n:>6}  tokens written again {lost / 1e6:>8,.0f}M  extra ${cost:>8,.0f}  = {cost / grand:.1%} of all spend")
print(f"  context resets (compaction, clear), not counted above: {dict(resets)}")

main_ttl = [e for e in events if e[0] == 'main' and e[1] == 'ttl']
print("\nMAIN SESSIONS, cold after a pause longer than the TTL, by length of the pause")
by = collections.defaultdict(lambda: [0, 0, 0.0, 0])
for e in main_ttl:
    b = by[bucket(e[3])]
    b[0] += 1; b[1] += e[4]; b[2] += e[7]; b[3] += e[9]
for _, name in BUCKETS:
    if by[name][0]:
        n, lost, cost, busy = by[name]
        print(f"  {name:8} events {n:>5}  avg context {lost / n / 1e3:>5,.0f}k  extra ${cost:>7,.0f}  of them while own agents worked: {busy}")
cost_all = sum(e[7] for e in main_ttl)
busy_cost = sum(e[7] for e in main_ttl if e[9])
print(f"  total {len(main_ttl)} events, extra ${cost_all:,.0f} = {cost_all / grand:.1%} of all spend, {cost_all / max(total['main'], 1):.1%} of main-session spend")
print(f"  of that, while the session's own agents were working: ${busy_cost:,.0f} ({sum(1 for e in main_ttl if e[9])} events)")
models = collections.Counter()
for e in main_ttl:
    models[e[6]] += e[7]
print('  by model:', {m: round(c) for m, c in models.most_common(6)})
weeks = collections.Counter()
for e in main_ttl:
    weeks[datetime.fromtimestamp(e[8]).strftime('%Y-%m')] += e[7]
print('  by month:', {m: round(c) for m, c in sorted(weeks.items())})
print('  five costliest:')
for e in sorted(main_ttl, key=lambda e: -e[7])[:5]:
    print(f"    {datetime.fromtimestamp(e[8]):%m-%d %H:%M}  pause {e[3] / 3600:5.1f} h  context {e[5] / 1e3:,.0f}k  {e[6]}  ${e[7]:.2f}")

print("\nWHAT IF every idle main session were pinged every 55 min, for at most K pings (1h TTL sessions only)")
for K in (1, 2, 4, 8, 13, 26, 52):
    spent = saved = pings = 0
    for gap, pre, model, save in gaps_main:
        pr = price(model)
        if not pr or pre < 20000:
            continue
        n = min(K, int(gap // 3300)) if gap != float('inf') else K
        pings += n
        spent += n * pr[1] * pre * pr[0] / 1e6
        if save and gap < 3300 * n + 3600:
            saved += save
    print(f"  K={K:>2} (cache lives ~{(55 * K + 60) / 60:4.1f} h after the last message): pings {pings:>6}, ping cost ${spent:>7,.0f}, rewrites avoided ${saved:>7,.0f}, net ${saved - spent:>+8,.0f}")


# ---- agents (subagents and workflow agents): where the loss is, and what each remedy would have done ----
AG = ('sub', 'wf')
ag_ttl = [e for e in events if e[0] in AG and e[1] == 'ttl']
ag_spend = sum(total[k] for k in AG)
ag_req = sum(total[k, 'n'] for k in AG)
print("\nAGENTS, cold after a pause longer than the TTL, by length of the pause")
by = collections.defaultdict(lambda: [0, 0, 0.0])
for e in ag_ttl:
    b = by[bucket(e[3])]
    b[0] += 1; b[1] += e[4]; b[2] += e[7]
for _, name in BUCKETS:
    if by[name][0]:
        n, lost, cost = by[name]
        print(f"  {name:8} events {n:>5}  avg context {lost / n / 1e3:>5,.0f}k  extra ${cost:>7,.0f}")
cost_ag = sum(e[7] for e in ag_ttl)
print(f"  total {len(ag_ttl)} events, extra ${cost_ag:,.0f} = {cost_ag / max(grand, 1):.1%} of all spend, {cost_ag / max(ag_spend, 1):.1%} of agent spend")
months = collections.defaultdict(lambda: [0, 0.0])
for e in ag_ttl:
    m = months[datetime.fromtimestamp(e[8]).strftime('%Y-%m')]
    m[0] += 1; m[1] += e[7]
print('  by month:', {m: (n, round(c)) for m, (n, c) in sorted(months.items())})

# what if the agents' cache lived an hour (subagentPromptCacheTtl: "1h"): every write costs 2x in place of 1.25x,
# and a pause of under an hour reads the cache
w5 = 0.0
for kind, name, session, recs in threads:
    if kind in AG:
        for r in recs:
            pr = price(r[MODEL])
            if pr:
                w5 += pr[0] * (r[C5] + max(0, r[CC] - r[C5] - r[C1])) / 1e6
gone = [e for e in ag_ttl if e[2] != '1h' and e[3] < 3600]
back = sum(price(e[6])[0] * e[4] * (2 - price(e[6])[1]) / 1e6 for e in gone)
print(f"\nWHAT IF the agents' cache lived 1 hour: writes cost more by ${0.75 * w5:,.0f}, {len(gone)} cold starts gone give back ${back:,.0f}"
      f"  -> net {'saving' if back > 0.75 * w5 else 'LOSS'} ${abs(back - 0.75 * w5):,.0f}")

# what if an agent never waited longer than 4 minutes at a time (checks in between keep the 5-minute cache alive)
for cap, label in ((1800, 'pauses under 30 min'), (1e12, 'every pause where it pays')):
    saved = polls = n = 0
    for e in ag_ttl:
        p, rd = price(e[6])
        k = int(e[3] // 240)
        cost = k * p * rd * e[5] / 1e6
        if e[3] < cap and cost < e[7]:
            saved += e[7]; polls += cost; n += 1
    print(f"WHAT IF agents checked in every 4 min ({label}): {n} cold starts gone give back ${saved:,.0f}, the checks cost ${polls:,.0f} -> net ${saved - polls:,.0f}")

days = max(1, (last - first) / 86400)
main_n, main_cost = len(main_ttl), cost_all
print("\nFOLLOW-UP LINE (compare these between periods)")
print(f"  days {days:.0f} | agents: requests {ag_req}, cold starts {len(ag_ttl)} = {1000 * len(ag_ttl) / max(ag_req, 1):.1f} per 1000 requests, "
      f"extra {cost_ag / max(ag_spend, 1):.1%} of agent spend (${cost_ag:,.0f} of ${ag_spend:,.0f})")
print(f"  main sessions: requests {total['main', 'n']}, cold starts {main_n} = {1000 * main_n / max(total['main', 'n'], 1):.1f} per 1000 requests, "
      f"extra {main_cost / max(total['main'], 1):.1%} of main spend (${main_cost:,.0f} of ${total['main']:,.0f})")
