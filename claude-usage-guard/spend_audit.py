"""Where did the Claude allowance go? A read-only audit of one Claude Code session.

usage:
  python3 spend_audit.py --session-dir DIR --from YYYY-MM-DD --to YYYY-MM-DD --out-dir DIR
                         [--history FILE] [--switch-log FILE] [--account 2] [--bin-hours 3]

DIR is a session folder (.../<session id>/); its main chat is the sibling file <session id>.jsonl.
Reads, never writes, its inputs:
  - workflow steps:  DIR/subagents/workflows/<run>/agent-<id>.jsonl (+ .meta.json, journal.jsonl)
  - run records:     DIR/workflows/<run>.json (for a step's effort, when the record holds it)
  - chat subagents:  DIR/subagents/agent-<id>.jsonl
  - the main chat:   DIR.jsonl, read line by line
  - used percent:    ~/.claude/usage-guard/state_history.jsonl
  - active account:  ~/.claude/usage-guard/cswap.log ("guard-switch A -> B result=switched")
Writes to --out-dir: sizes.json (the size table), audit_<to>.md (the page), audit_data.json (the numbers).
Exit 0 written, 2 an input could not be read (the reason is printed; nothing is written).

Weighted tokens: output and fresh input x1, cache writes x1.25, cache reads x0.1.
Timestamps in transcripts and the history are UTC; the switch log's are the machine's local time.
The window runs from 00:00 UTC of --from to 24:00 UTC of --to.
Standard library only.
"""
import argparse
import datetime as dt
import glob
import json
import math
import os
import re
import sys
import time

WEIGHTS = {"input": 1.0, "output": 1.0, "cache_write": 1.25, "cache_read": 0.1}
USAGE_FIELDS = {"input": "input_tokens", "output": "output_tokens",
                "cache_write": "cache_creation_input_tokens", "cache_read": "cache_read_input_tokens"}
PAUSED = "PAUSED_BY_USAGE_GUARD"
DEFAULT_SIZE = 1.75          # the contract's fallback, in percent of the account's week
MIN_N, MIN_R2 = 8, 0.5
IDLE_GAP_S = 300             # the prompt cache lives about 5 minutes
REWRITE_MIN = 10000          # a cache write this large after an idle gap is a re-write of the context
RUNNING_MINUTES = 60
UNIT = "percent of the account's week"

KIND_WORDS = {
    "plan": "plan", "prereg": "plan",
    "critic": "critic", "close": "critic",
    "build": "build", "wire": "build", "data": "build", "tool": "build", "events": "build",
    "confirm": "build", "rules": "build", "paper": "build",
    "fix": "fix", "repair": "fix",
    "verify": "verify", "check": "verify",
    "read": "read", "refute": "refute", "verdict": "verdict", "synthesis": "synthesis",
}
SWITCH_RE = re.compile(r"^(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)\S*\s+guard-switch\s+(\S+)\s*->\s*(\S+)\s+result=switched\b")


class SpendError(Exception):
    """An input that cannot be read; the message says which and why."""


# ------------------------------------------------------------------ small pieces

def classify_kind(label):
    """The kind of a step, from the last part of its label (after the last colon), lower case. The one reader of
    the rule: the audit writes the size table by it and spend_gate.py looks rows up by it.
    A trailing -rN or -N is dropped; the words are split on - _ and spaces; a word counts as itself or without a
    plural s (tools is tool). fix wins over every other word, then verify; else the last known word; else other."""
    last = (label or "").rsplit(":", 1)[-1].strip().lower()
    last = re.sub(r"-r?\d+$", "", last)
    kinds = []
    for w in re.split(r"[-_\s]+", last):
        cand = w if w in KIND_WORDS else (w[:-1] if w.endswith("s") and w[:-1] in KIND_WORDS else None)
        if cand:
            kinds.append(KIND_WORDS[cand])
    for k in ("fix", "verify"):
        if k in kinds:
            return k
    return kinds[-1] if kinds else "other"


def paused(result):
    """True when a step's result is the shape the usage guard returns for a step it paused: the pause placeholder
    starts the result text, or starts a text or a list item inside it. A finished answer that only mentions the
    word mid-sentence is not a cut."""
    if isinstance(result, str):
        return result.startswith(PAUSED)
    if isinstance(result, dict):
        return any(paused(v) for v in result.values())
    if isinstance(result, list):
        return any(paused(v) for v in result)
    return False


def weighted(u):
    return sum(WEIGHTS[k] * u[k] for k in WEIGHTS)


def parse_ts(s, where):
    if not isinstance(s, str):
        raise SpendError("%s: a usage line has no timestamp" % where)
    try:
        return dt.datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
    except ValueError:
        raise SpendError("%s: timestamp %r is not a date" % (where, s))


def _lines(path):
    """Yield (line number, parsed object). A malformed line is an error, except the
    last line of a file still being written (no newline at its end)."""
    try:
        f = open(path, "r", encoding="utf-8")
    except OSError as e:
        raise SpendError("cannot open %s: %s" % (path, e.strerror))
    with f:
        n = 0
        for raw in f:
            n += 1
            if not raw.strip():
                continue
            try:
                yield n, json.loads(raw)
            except ValueError:
                if not raw.endswith("\n"):
                    return          # the live file's unfinished last line
                raise SpendError("%s line %d is not valid JSON" % (path, n))


def read_transcript(path, t0, t1):
    """Usage messages of one transcript inside [t0, t1), each message id once."""
    seen = {}
    for n, r in _lines(path):
        m = r.get("message") if isinstance(r, dict) else None
        if not isinstance(m, dict) or "usage" not in m:
            continue
        where = "%s line %d" % (path, n)
        if m.get("model") == "<synthetic>":
            continue
        u = m["usage"]
        if not isinstance(u, dict):
            raise SpendError("%s: usage is not an object" % where)
        vals = {}
        for k, field in USAGE_FIELDS.items():
            v = u.get(field)
            if not isinstance(v, (int, float)) or isinstance(v, bool) or v < 0:
                raise SpendError("%s: usage field %s is missing or not a number" % (where, field))
            vals[k] = v
        mid = m.get("id")
        if not mid:
            raise SpendError("%s: a usage message has no id" % where)
        t = parse_ts(r.get("timestamp"), where)
        if not (t0 <= t < t1):
            continue
        rec = {"id": mid, "ts": t, "model": m.get("model") or "unknown", "effort": r.get("effort")}
        rec.update(vals)
        seen[mid] = rec           # a repeated id is the same answer written twice: keep one
    return sorted(seen.values(), key=lambda x: x["ts"])


def read_journal(path):
    """Steps of one run: agentId, key, label, status finished | cut | no_result."""
    steps, order, results = {}, [], {}
    for n, r in _lines(path):
        if not isinstance(r, dict):
            raise SpendError("%s line %d is not an object" % (path, n))
        t = r.get("type")
        if t == "started":
            aid = r.get("agentId")
            if not aid:
                raise SpendError("%s line %d: a STARTED record has no agentId" % (path, n))
            steps[aid] = {"agentId": aid, "key": r.get("key"), "label": r.get("label") or "",
                          "phase": r.get("phase")}
            order.append(aid)
        elif t == "result":
            results.setdefault(("a", r.get("agentId")), r)
            results.setdefault(("k", r.get("key")), r)
    out = []
    for aid in order:
        s = steps[aid]
        res = results.get(("a", aid)) or results.get(("k", s["key"]))
        if res is None:
            s["status"] = "no_result"
        elif paused(res.get("result")):
            s["status"] = "cut"
        else:
            s["status"] = "finished"
        out.append(s)
    return out


def read_history(path):
    rows = []
    for n, r in _lines(path):
        try:
            sd = r["windows"]["seven_day"]
            rows.append((float(r["t"]), float(sd["used_percentage"]), float(sd["resets_at"])))
        except (KeyError, TypeError, ValueError):
            raise SpendError("%s line %d: no t / windows.seven_day.used_percentage / resets_at" % (path, n))
    rows.sort()
    return rows


def read_switches(path):
    try:
        f = open(path, "r", encoding="utf-8", errors="replace")
    except OSError as e:
        raise SpendError("cannot open %s: %s" % (path, e.strerror))
    out = []
    with f:
        for line in f:
            m = SWITCH_RE.search(line)
            if m:
                t = dt.datetime.fromisoformat(m.group(1)).timestamp()   # local time
                out.append((t, m.group(2), m.group(3)))
    out.sort()
    return out


def active_account(t, switches):
    acc = None
    for st, _frm, to in switches:
        if st <= t:
            acc = to
        else:
            break
    return acc


# ------------------------------------------------------------------ fit

def _solve(a, b):
    """Gaussian elimination; None when singular."""
    n = len(b)
    m = [row[:] + [b[i]] for i, row in enumerate(a)]
    for c in range(n):
        p = max(range(c, n), key=lambda r: abs(m[r][c]))
        if abs(m[p][c]) < 1e-12:
            return None
        m[c], m[p] = m[p], m[c]
        for r in range(n):
            if r != c:
                f = m[r][c] / m[c][c]
                for k in range(c, n + 1):
                    m[r][k] -= f * m[c][k]
    return [m[i][n] / m[i][i] for i in range(n)]


def _r2(ys, preds):
    if len(ys) < 2:
        return None
    mean = sum(ys) / len(ys)
    sst = sum((y - mean) ** 2 for y in ys)
    if sst == 0:
        return None
    return 1 - sum((y - p) ** 2 for y, p in zip(ys, preds)) / sst


IDLE_MILLION, BUSY_MILLION = 0.05, 5.0   # a slice where this session spent under / at least this
TRACK_TOL, TRACK_JUMP = 1.0, 20.0   # points: a series may wobble down 1 and rise at most 20 between readings


def split_tracks(history):
    """The history file mixes readings of more than one account, sometimes under the same
    reset time. Split it into continuous series: same reset time, each reading close above
    the series' last one. Returns lists of (t, pct, resets_at)."""
    def miss(tr, row):
        # distance from the value the series' recent slope expects at this time
        first, last = tr[max(0, len(tr) - 4)], tr[-1]
        slope = max(last[1] - first[1], 0.0) / (last[0] - first[0]) if last[0] > first[0] else 0.0
        return abs(row[1] - (last[1] + slope * (row[0] - last[0])))

    tracks = []
    for row in history:
        best = None
        for tr in tracks:
            last = tr[-1]
            if last[2] == row[2] and last[1] - TRACK_TOL <= row[1] <= last[1] + TRACK_JUMP:
                if best is None or miss(tr, row) < miss(best, row):
                    best = tr
        if best is None:
            tracks.append([row])
        else:
            best.append(row)
    return tracks


def _slice(t, t0, span, nb):
    """Index of the slice (t0 + k*span, t0 + (k+1)*span] that holds t; a time on an edge
    belongs to the slice it ends."""
    return min(max(int(math.ceil((t - t0) / span)) - 1, 0), nb - 1)


def fit_bins(history, switches, events, account, t0, t1, bin_hours):
    """Fixed time slices of bin_hours from t0, kept when `account` was active through the
    whole slice (switch log) and the history read it. A slice's points = the sum of rises
    inside every continuous series (split_tracks), so a jump from one account's series to
    another's is never read as spend; an idle account's flat series adds nothing.
    Returns [(y points, {model: million weighted tokens})]."""
    span = bin_hours * 3600.0
    sw_times = [s[0] for s in switches]
    nb = int(math.ceil((t1 - t0) / span))
    rise = [0.0] * nb
    seen = [False] * nb
    bad = [False] * nb
    for tr in split_tracks(history):
        for a, b in zip(tr, tr[1:]):
            if not (t0 < b[0] <= t1):
                continue
            k = _slice(b[0], t0, span, nb)
            if b[0] - a[0] > span:
                bad[k] = True          # a long silence: its rise cannot be placed in time
                continue
            rise[k] += b[1] - a[1]
            seen[k] = True
    x = [dict() for _ in range(nb)]
    for t, model, w in events:
        if t0 < t <= t1:
            k = _slice(t, t0, span, nb)
            x[k][model] = x[k].get(model, 0.0) + w / 1e6
    out = []
    for k in range(nb):
        s, e = t0 + k * span, min(t0 + (k + 1) * span, t1)
        if not seen[k] or bad[k] or e - s < span:
            continue
        if active_account(s, switches) != account or any(s < st <= e for st in sw_times):
            continue
        y = max(rise[k], 0.0)
        if y > 0 or any(v > 0 for v in x[k].values()):
            out.append((y, x[k]))
    return out


def fit_rates(history, switches, events, account, t0, t1, bin_hours=3):
    bins = fit_bins(history, switches, events, account, t0, t1, bin_hours)
    n = len(bins)
    ys = [y for y, _ in bins]
    xs = [sum(x.values()) for _, x in bins]
    idle = [y for y, x in zip(ys, xs) if x < IDLE_MILLION and y > 0]
    busy = [(y, x) for y, x in zip(ys, xs) if x >= BUSY_MILLION]
    bp, bm = sum(y for y, _ in busy), sum(x for _, x in busy)
    res = {"n": n, "points_per_million_weighted_tokens": None, "r2": None, "ok": False,
           "per_model": None, "per_model_r2": None, "per_model_ok": False,
           "idle": {"n": len(idle), "points": sum(idle)},
           "busy": {"n": len(busy), "points": bp, "million": bm, "ratio": bp / bm if bm else None}}
    if n == 0:
        return res
    sxx = sum(x * x for x in xs)
    if sxx > 0:
        k = sum(x * y for x, y in zip(xs, ys)) / sxx
        res["points_per_million_weighted_tokens"] = k
        res["r2"] = _r2(ys, [k * x for x in xs])
        res["ok"] = bool(n >= MIN_N and res["r2"] is not None and res["r2"] >= MIN_R2 and k > 0)
    models = sorted({m for _, x in bins for m, v in x.items() if v > 0})
    if models:
        a = [[sum(x.get(mi, 0) * x.get(mj, 0) for _, x in bins) for mj in models] for mi in models]
        b = [sum(x.get(mi, 0) * y for y, x in bins) for mi in models]
        coef = _solve(a, b)
        if coef is not None:
            res["per_model"] = dict(zip(models, coef))
            res["per_model_r2"] = _r2(ys, [sum(c * x.get(m, 0) for m, c in zip(models, coef)) for _, x in bins])
            res["per_model_ok"] = bool(n >= MIN_N and res["per_model_r2"] is not None
                                       and res["per_model_r2"] >= MIN_R2 and all(c > 0 for c in coef))
    return res


# ------------------------------------------------------------------ gathering

def _sum(msgs):
    tot = {k: 0 for k in WEIGHTS}
    for m in msgs:
        for k in WEIGHTS:
            tot[k] += m[k]
    return tot


def _by_model(msgs):
    out = {}
    for m in msgs:
        out[m["model"]] = out.get(m["model"], 0.0) + weighted(m)
    return out


def rewrites(msgs):
    """Cache re-writes after an idle gap: (count, tokens). Only the part of the write that
    the context already held before the gap counts; new material would be written anyway."""
    c, tok = 0, 0
    for prev, m in zip(msgs, msgs[1:]):
        if m["ts"] - prev["ts"] > IDLE_GAP_S and m["cache_write"] >= REWRITE_MIN:
            before = prev["input"] + prev["cache_read"] + prev["cache_write"]
            c += 1
            tok += min(m["cache_write"], before)
    return c, tok


def rerun_waste(steps):
    """Finished steps that ran again later with the same journal key (the same prompt):
    (count, weighted tokens of the earlier runs). A changed prompt may be a deliberate re-run."""
    seen, n, w = {}, 0, 0.0
    for s in sorted([s for s in steps if s["status"] == "finished"], key=lambda s: s["first_ts"]):
        k = (s["run"], s["label"], s["key"])
        if k in seen:
            n += 1
            w += seen[k]
        seen[k] = s["weighted"]
    return n, w


def _effort_from_record(record_path):
    if not os.path.exists(record_path):
        return None, {}
    try:
        with open(record_path, "r", encoding="utf-8") as f:
            rec = json.load(f)
    except (OSError, ValueError) as e:
        raise SpendError("cannot read run record %s: %s" % (record_path, e))
    eff = {}
    for p in rec.get("workflowProgress") or []:
        if isinstance(p, dict) and p.get("type") == "workflow_agent" and p.get("agentId") and p.get("effort"):
            eff[p["agentId"]] = p["effort"]
    return rec.get("status"), eff


def _meta(path):
    if not os.path.exists(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError) as e:
        raise SpendError("cannot read %s: %s" % (path, e))


def _mode(values):
    counts = {}
    for v in values:
        if v:
            counts[v] = counts.get(v, 0) + 1
    return max(sorted(counts), key=lambda v: counts[v]) if counts else None


def gather(session_dir, t0, t1, now):
    session_dir = os.path.abspath(session_dir)
    if not os.path.isdir(session_dir):
        raise SpendError("session folder %s does not exist" % session_dir)
    main_path = session_dir.rstrip("/") + ".jsonl"
    if not os.path.isfile(main_path):
        raise SpendError("main chat %s does not exist" % main_path)
    steps, transcripts = [], []
    wf_root = os.path.join(session_dir, "subagents", "workflows")
    for run_dir in sorted(glob.glob(os.path.join(wf_root, "*"))):
        if not os.path.isdir(run_dir):
            continue
        run = os.path.basename(run_dir)
        jpath = os.path.join(run_dir, "journal.jsonl")
        if not os.path.isfile(jpath):
            raise SpendError("run %s has no journal.jsonl" % run_dir)
        journal = read_journal(jpath)
        rec_path = os.path.join(session_dir, "workflows", run + ".json")
        rec_status, rec_eff = _effort_from_record(rec_path)
        has_record = os.path.exists(rec_path)
        in_journal = {s["agentId"]: s for s in journal}
        agent_files = sorted(glob.glob(os.path.join(run_dir, "agent-*.jsonl")))
        ids = [os.path.basename(p)[len("agent-"):-len(".jsonl")] for p in agent_files]
        for aid in list(in_journal) + [a for a in ids if a not in in_journal]:
            tpath = os.path.join(run_dir, "agent-%s.jsonl" % aid)
            meta = _meta(os.path.join(run_dir, "agent-%s.meta.json" % aid))
            msgs = read_transcript(tpath, t0, t1) if os.path.exists(tpath) else []
            js = in_journal.get(aid)
            if js is None:
                label, status = meta.get("description") or "", "not_in_journal"
            else:
                label, status = js["label"], js["status"]
                if status == "no_result":
                    fresh = os.path.exists(tpath) and now - os.path.getmtime(tpath) < RUNNING_MINUTES * 60
                    status = "running" if (fresh and not has_record) else "cut"
            if aid in rec_eff:
                effort, src = rec_eff[aid], "run record"
            elif meta.get("effort"):
                effort, src = meta["effort"], "meta file"
            else:
                effort = _mode(m["effort"] for m in msgs)
                src = "transcript" if effort else "unknown"
                effort = effort or "unknown"
            if not msgs:
                continue
            bym = _by_model(msgs)
            model = max(sorted(bym), key=lambda k: bym[k])
            transcripts.append(msgs)
            steps.append({"run": run, "agentId": aid, "label": label, "key": js["key"] if js else None,
                          "kind": classify_kind(label),
                          "status": status, "model": model, "effort": effort, "effort_source": src,
                          "first_ts": msgs[0]["ts"], "last_ts": msgs[-1]["ts"], "messages": len(msgs),
                          "tokens": _sum(msgs), "weighted": sum(bym.values()), "by_model": bym,
                          "rewrites": rewrites(msgs)})
    chat_subs = []
    for tpath in sorted(glob.glob(os.path.join(session_dir, "subagents", "agent-*.jsonl"))):
        msgs = read_transcript(tpath, t0, t1)
        if msgs:
            transcripts.append(msgs)
            chat_subs.append({"tokens": _sum(msgs), "weighted": sum(_by_model(msgs).values()),
                              "by_model": _by_model(msgs), "rewrites": rewrites(msgs)})
    main = read_transcript(main_path, t0, t1)
    transcripts.append(main)
    return steps, chat_subs, main, transcripts


# ------------------------------------------------------------------ numbers

def _pct(vals, q):
    v = sorted(vals)
    if not v:
        return None
    pos = (len(v) - 1) * q
    lo, hi = int(math.floor(pos)), int(math.ceil(pos))
    return v[lo] + (v[hi] - v[lo]) * (pos - lo)


def _r(x, nd=3):
    return None if x is None else round(x, nd)


def build(session_dir, frm, to, history_path, switch_path, account="2", bin_hours=3, now=None):
    now = time.time() if now is None else now
    t0 = dt.datetime.combine(frm, dt.time(0), tzinfo=dt.timezone.utc).timestamp()
    t1 = dt.datetime.combine(to + dt.timedelta(days=1), dt.time(0), tzinfo=dt.timezone.utc).timestamp()
    steps, chat_subs, main, transcripts = gather(session_dir, t0, t1, now)
    history = read_history(history_path)
    switches = read_switches(switch_path)
    events = [(m["ts"], m["model"], weighted(m)) for msgs in transcripts for m in msgs]
    fit = fit_rates(history, switches, events, account, t0, t1, bin_hours)

    main_w = sum(weighted(m) for m in main)
    subs_w = sum(c["weighted"] for c in chat_subs)
    steps_w = sum(s["weighted"] for s in steps)
    total = steps_w + subs_w + main_w
    grand = sum(weighted(m) for msgs in transcripts for m in msgs)   # independent recount

    # rates for sizes: the per-model fit when it holds, else the single number
    rates = None
    if fit["ok"]:
        if fit["per_model_ok"]:
            rates, rate_src = dict(fit["per_model"]), "per-model fit"
        else:
            rates, rate_src = None, "single fit"
    else:
        rate_src = "none"

    def size_of(s):
        if not fit["ok"]:
            return None
        k = fit["points_per_million_weighted_tokens"]
        return sum(w / 1e6 * (rates.get(m, k) if rates else k) for m, w in s["by_model"].items())

    for s in steps:
        s["size"] = size_of(s)

    groups, me = {}, {}
    for s in steps:
        if s["status"] != "finished":
            continue
        groups.setdefault((s["model"], s["effort"], s["kind"]), []).append(s["size"])
        me.setdefault(s["model"], {}).setdefault(s["effort"], []).append(s["size"])
    sizes = []
    for (model, eff, kind), vals in sorted(groups.items()):
        good = [v for v in vals if v is not None]
        sizes.append({"model": model, "effort": eff, "kind": kind, "n": len(vals),
                      "median": _r(_pct(good, 0.5)), "p90": _r(_pct(good, 0.9)),
                      "max": _r(max(good)) if good else None})
    by_me = {m: {e: {"n": len(v), "median": _r(_pct([x for x in v if x is not None], 0.5)),
                     "p90": _r(_pct([x for x in v if x is not None], 0.9))}
                 for e, v in sorted(d.items())} for m, d in sorted(me.items())}
    finished_sizes = [s["size"] for s in steps if s["status"] == "finished" and s["size"] is not None]
    default = round(_pct(finished_sizes, 0.5), 2) if (fit["ok"] and finished_sizes) else DEFAULT_SIZE

    per = fit["per_model"] or {}
    note = ("least squares through zero over %d time slices of %s h while account %s was active (switch log); a "
            "slice's points are the rises inside each continuous series of the history (it mixes accounts), so a "
            "jump between series or across a reset is never read as spend; r2 is the usual 1 - residual/total "
            "(below 0 means worse than a flat guess). "
            "Per model: %s (r2 %s, %s). %s Other chats and headless runs on the same account add noise: in %d "
            "slices the week rose %.0f points while this session spent under %.2f M. Busy slices (%.0f M or more "
            "here): %d, %.0f points for %.0f M, ratio %s per million, a hint only. default is %s." % (
                fit["n"], bin_hours, account,
                ", ".join("%s %.3f" % (m, c) for m, c in sorted(per.items())) or "none",
                _r(fit["per_model_r2"]), "holds" if fit["per_model_ok"] else "does not hold",
                ("Sizes use the %s." % rate_src) if fit["ok"] else
                "fit.ok is false: every size is null, read default.",
                fit["idle"]["n"], fit["idle"]["points"], IDLE_MILLION, BUSY_MILLION,
                fit["busy"]["n"], fit["busy"]["points"], fit["busy"]["million"], _r(fit["busy"]["ratio"]),
                "the median of finished steps" if fit["ok"] and finished_sizes else "the contract's fallback"))
    sizes_json = {
        "built_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        "window": [frm.isoformat(), to.isoformat()],
        "unit": UNIT,
        "fit": {"points_per_million_weighted_tokens": _r(fit["points_per_million_weighted_tokens"], 4),
                "r2": _r(fit["r2"], 3), "n": int(fit["n"]), "ok": bool(fit["ok"]), "note": note},
        "sizes": sizes,
        "by_model_effort": by_me,
        "default": default,
    }

    # ---- shares
    def agg(key):
        out = {}
        for s in steps:
            out[key(s)] = out.get(key(s), 0.0) + s["weighted"]
        return out

    by_run = agg(lambda s: s["run"])
    by_kind = agg(lambda s: s["kind"])
    by_me_w = agg(lambda s: "%s / %s" % (s["model"], s["effort"]))
    for m in main:
        k = "%s / %s (main chat)" % (m["model"], m["effort"] or "unknown")
        by_me_w[k] = by_me_w.get(k, 0.0) + weighted(m)
    for c in chat_subs:
        for m, w in c["by_model"].items():
            k = "%s (chat subagents)" % m
            by_me_w[k] = by_me_w.get(k, 0.0) + w
    cut = [s for s in steps if s["status"] == "cut"]
    cut_redone = [s for s in cut if any(o["status"] == "finished" and o["run"] == s["run"]
                                        and o["label"] == s["label"] and o["first_ts"] > s["first_ts"]
                                        for o in steps)]
    rerun_n, rerun_w = rerun_waste(steps)

    rounds = {}
    for s in steps:
        grp = s["run"] + (" " + s["label"].rsplit(":", 1)[0] if ":" in s["label"] else "")
        r = rounds.setdefault(grp, {"fix": 0, "verify": 0, "build": 0})
        if s["kind"] in r:
            r[s["kind"]] += 1

    main_rw = rewrites(main)
    step_rw = (sum(s["rewrites"][0] for s in steps) + sum(c["rewrites"][0] for c in chat_subs),
               sum(s["rewrites"][1] for s in steps) + sum(c["rewrites"][1] for c in chat_subs))
    excess = WEIGHTS["cache_write"] - WEIGHTS["cache_read"]
    eff_src = {}
    for s in steps:
        eff_src[s["effort_source"]] = eff_src.get(s["effort_source"], 0) + 1

    savings = [
        {"name": "cut steps", "weighted": sum(s["weighted"] for s in cut),
         "evidence": ["%d steps were cut (started, then stopped by the usage guard or never finished)" % len(cut),
                      "%d of them ran again later under the same label, so they were paid twice: %.1f M weighted tokens"
                      % (len(cut_redone), sum(s["weighted"] for s in cut_redone) / 1e6)],
         "do": "launch or resume a run only when the room left covers its size from sizes.json; a cut step "
               "is paid for and then run again"},
        {"name": "main chat cache re-writes after idle gaps", "weighted": excess * main_rw[1],
         "evidence": ["%d times the operator chat woke after more than %d minutes and wrote the context it already "
                      "had to the cache again: %.1f M tokens at 1.25 instead of 0.1" % (
                          main_rw[0], IDLE_GAP_S // 60, main_rw[1] / 1e6)],
         "do": "fewer wake-ups in the operator chat: wait for an event (one wake when a run ends or a file "
               "appears) instead of polling on a clock; each wake re-reads the same context at the dear rate"},
        {"name": "step cache re-writes after idle gaps", "weighted": excess * step_rw[1],
         "evidence": ["%d times a workflow step or a chat helper went quiet for more than %d minutes (a long "
                      "command or a wait) and wrote the context it already had to the cache again: %.1f M tokens"
                      % (step_rw[0], IDLE_GAP_S // 60, step_rw[1] / 1e6)],
         "do": "inside steps, run jobs longer than 5 minutes in the background and check them in under 5 "
               "minutes, or end the step and let a later step read the result"},
        {"name": "finished steps run again", "weighted": rerun_w,
         "evidence": ["%d steps that had already finished ran again with the very same prompt (same journal key); "
                      "the count is the first, thrown-away run" % rerun_n],
         "do": "replay finished results from the journal on resume instead of re-running them"},
    ]
    savings.sort(key=lambda x: -x["weighted"])

    parts = steps_w + subs_w + main_w
    check = {"parts_sum_within_1pct": abs(parts - grand) <= 0.01 * max(grand, 1),
             "by_run_plus_rest": abs(sum(by_run.values()) + subs_w + main_w - grand) <= 0.01 * max(grand, 1),
             "by_kind_plus_rest": abs(sum(by_kind.values()) + subs_w + main_w - grand) <= 0.01 * max(grand, 1),
             "by_model_effort": abs(sum(by_me_w.values()) - grand) <= 0.01 * max(grand, 1)}
    data = {
        "window": [frm.isoformat(), to.isoformat()], "weights": WEIGHTS,
        "total_weighted": total, "recount_weighted": grand,
        "total_tokens": {k: sum(s["tokens"][k] for s in steps) + sum(c["tokens"][k] for c in chat_subs)
                         + _sum(main)[k] for k in WEIGHTS},
        "main_chat": {"weighted": main_w, "messages": len(main), "rewrites": main_rw},
        "chat_subagents": {"weighted": subs_w, "count": len(chat_subs)},
        "workflow_steps": {"weighted": steps_w, "count": len(steps)},
        "by_run": by_run, "by_kind": by_kind, "by_model_effort": by_me_w,
        "cut": {"count": len(cut), "weighted": sum(s["weighted"] for s in cut),
                "redone_count": len(cut_redone), "redone_weighted": sum(s["weighted"] for s in cut_redone)},
        "rounds": rounds, "effort_sources": eff_src, "savings": savings, "check": check,
        "fit": {k: v for k, v in fit.items()},
        "first_step_ts": min((s["first_ts"] for s in steps), default=None),
        "steps": [{k: v for k, v in s.items() if k != "rewrites"} for s in steps],
    }
    return sizes_json, data


# ------------------------------------------------------------------ the page

def _m(w):
    return "%.1f M" % (w / 1e6)


def _share(w, total):
    return "%.1f%%" % (100.0 * w / total) if total else "n/a"


def _points(w, sizes_json):
    f = sizes_json["fit"]
    if not f["ok"]:
        return ""
    return ", about %.1f points of the week" % (w / 1e6 * f["points_per_million_weighted_tokens"])


def render(sizes_json, data):
    T = data["total_weighted"]
    f = sizes_json["fit"]
    L = []
    a = L.append
    a("# Where the Claude allowance went, %s to %s" % tuple(data["window"]))
    a("")
    a("Unit: weighted tokens. Output and fresh input count 1, cache writes 1.25, cache reads 0.1. M = million.")
    tt = data["total_tokens"]
    a("Total: %s weighted tokens (raw: %s output, %s fresh input, %s cache writes, %s cache reads)." % (
        _m(T), _m(tt["output"]), _m(tt["input"]), _m(tt["cache_write"]), _m(tt["cache_read"])))
    if f["ok"]:
        a("Fit: %.3f points of the account's week per million weighted tokens (r2 %.2f over %d time slices "
          "of 3 hours or more). It holds." % (f["points_per_million_weighted_tokens"], f["r2"], f["n"]))
    else:
        a("Fit: %s points of the account's week per million weighted tokens, but r2 is %s over %d time slices "
          "(1 is a perfect match, 0 or less is no better than a flat guess). It does NOT hold: the week "
          "also rose when this session spent nothing, so no token count here is turned into points, and "
          "sizes.json carries only the fallback default." % (
              f["points_per_million_weighted_tokens"], f["r2"], f["n"]))
    fd = data["fit"]
    a("In %d of those slices the week rose %.0f points in all while this session spent under %.2f M: other "
      "chats and headless runs spent then." % (fd["idle"]["n"], fd["idle"]["points"], IDLE_MILLION))
    if fd["busy"]["n"]:
        a("A hint only, not a fit: in the %d slices where this session spent %.0f M or more, the week rose %.0f "
          "points for %.0f M weighted tokens, %.2f points per million (too few slices to trust)." % (
              fd["busy"]["n"], BUSY_MILLION, fd["busy"]["points"], fd["busy"]["million"], fd["busy"]["ratio"]))
    a("")
    a("## Who spent it")
    a("- Main chat (the operator): %s, %s (%d answers)." % (
        _m(data["main_chat"]["weighted"]), _share(data["main_chat"]["weighted"], T), data["main_chat"]["messages"]))
    a("- Workflow steps: %s, %s (%d steps)." % (
        _m(data["workflow_steps"]["weighted"]), _share(data["workflow_steps"]["weighted"], T),
        data["workflow_steps"]["count"]))
    a("- Helpers started from the chat: %s, %s (%d helpers)." % (
        _m(data["chat_subagents"]["weighted"]), _share(data["chat_subagents"]["weighted"], T),
        data["chat_subagents"]["count"]))
    a("")
    a("## By run")
    for k, v in sorted(data["by_run"].items(), key=lambda kv: -kv[1]):
        a("- %s: %s, %s" % (k, _m(v), _share(v, T)))
    a("")
    a("## By kind of step (workflow steps only)")
    for k, v in sorted(data["by_kind"].items(), key=lambda kv: -kv[1]):
        a("- %s: %s, %s" % (k, _m(v), _share(v, T)))
    a("")
    a("## By model and effort")
    for k, v in sorted(data["by_model_effort"].items(), key=lambda kv: -kv[1])[:8]:
        a("- %s: %s, %s" % (k, _m(v), _share(v, T)))
    src = data["effort_sources"]
    a("Effort of a step came from: %s." % ", ".join("%s %d" % kv for kv in sorted(src.items())))
    a("")
    c = data["cut"]
    a("## Cut steps")
    a("%d steps were cut. They cost %s, %s of the total%s. %d of them ran again later (%s)." % (
        c["count"], _m(c["weighted"]), _share(c["weighted"], T), _points(c["weighted"], sizes_json),
        c["redone_count"], _m(c["redone_weighted"])))
    a("")
    a("## Fix and verify rounds per build")
    rows = [(k, v) for k, v in sorted(data["rounds"].items()) if v["fix"] or v["verify"]]
    for k, v in rows[:10]:
        a("- %s: %d build, %d fix, %d verify" % (k, v["build"], v["fix"], v["verify"]))
    if not rows:
        a("- no fix or verify steps in the window")
    a("")
    a("## The three largest savings that cost no quality")
    for i, s in enumerate(data["savings"][:3], 1):
        a("%d. %s: %s, %s of the total%s." % (i, s["name"], _m(s["weighted"]), _share(s["weighted"], T),
                                             _points(s["weighted"], sizes_json)))
        for e in s["evidence"]:
            a("   - %s" % e)
        a("   - What to do: %s." % s["do"])
    a("")
    a("## What the numbers cannot show")
    a("They see one session folder: other chats, headless runs and the other account are outside it; workflow "
      "step files begin %s; and tokens say nothing about how good an answer was." % (
          dt.datetime.fromtimestamp(data["first_step_ts"], dt.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
          if data["first_step_ts"] else "nowhere in the window"))
    chk = data["check"]
    a("Check: the parts add up to the total within 1%%: %s." % ("yes" if all(chk.values()) else "NO " + str(chk)))
    return L[:80]


# ------------------------------------------------------------------ command line

def _day(s):
    try:
        return dt.date.fromisoformat(s)
    except ValueError:
        raise argparse.ArgumentTypeError("%r is not YYYY-MM-DD" % s)


def main(argv=None):
    ap = argparse.ArgumentParser(description="Measure where the Claude allowance went (read-only).")
    ap.add_argument("--session-dir", required=True)
    ap.add_argument("--from", dest="frm", required=True, type=_day)
    ap.add_argument("--to", required=True, type=_day)
    ap.add_argument("--out-dir", required=True)
    ap.add_argument("--history", default=os.path.expanduser("~/.claude/usage-guard/state_history.jsonl"))
    ap.add_argument("--switch-log", default=os.path.expanduser("~/.claude/usage-guard/cswap.log"))
    ap.add_argument("--account", default="2", help="the account's number in the switch log")
    ap.add_argument("--bin-hours", type=float, default=3.0)
    a = ap.parse_args(argv)
    if a.to < a.frm:
        print("spend_audit: --to is before --from", file=sys.stderr)
        return 2
    try:
        sizes_json, data = build(a.session_dir, a.frm, a.to, a.history, a.switch_log, a.account, a.bin_hours)
    except SpendError as e:
        print("spend_audit: %s" % e, file=sys.stderr)
        return 2
    os.makedirs(a.out_dir, exist_ok=True)
    with open(os.path.join(a.out_dir, "sizes.json"), "w") as f:
        json.dump(sizes_json, f, indent=1)
        f.write("\n")
    with open(os.path.join(a.out_dir, "audit_data.json"), "w") as f:
        json.dump(data, f, indent=1, default=str)
        f.write("\n")
    page = os.path.join(a.out_dir, "audit_%s.md" % a.to.strftime("%Y%m%d"))
    with open(page, "w") as f:
        f.write("\n".join(render(sizes_json, data)) + "\n")
    print(page)
    return 0


if __name__ == "__main__":
    sys.exit(main())
