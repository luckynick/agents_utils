"""claude-usage-guard: facts read from what Claude Code wrote - transcripts, workflow
journals and run records - for the never-idle chain.

Shapes (Claude Code 2.1.292, verified on the 2026-10-11 transcripts):
  assistant entry   {"type": "assistant", "timestamp": ISO, "message": {"model": "claude-fable-5-1", ...}}
  limit death       {"type": "assistant", "isApiErrorMessage": true, "message": {"model": "<synthetic>"},
                     "apiError": "usage_limit_reached",
                     "apiErrorParams": {"rate_limit_info": {"rateLimitType": "five_hour", "resetsAt": epoch,
                                                            "overageDisabledReason": "org_level_disabled_until"}}}
                    or "apiError": "model_requires_usage_credits" (a model's weekly allowance; no info)
  account of a call {"type": "attachment", "attachment": {"type": "credential_org", "organizationUuid": ...}}
  model of a session{"type": "attachment", "attachment": {"type": "model", "identity": {"modelId": "claude-opus-5-5"}}}
                    - written at an agent's start, before its first turn (every agent transcript of
                    2026-10-11 has exactly one, within its first ~40 KB, agreeing with its turns; 71
                    of wf40's 96 dead agents died before any real turn), and in the parent at a
                    session start and at each /model change
  journal line      {"type": "started"|"result"|"failed", "key": "v2:...", "agentId": ..., "label", "phase"}
                    - a key with a result is served from cache on resume; the rest re-runs
  tool result       {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": ...,
                    "is_error": bool}]}} - a Workflow call's result arrives within ~2 s
                    ("Workflow launched in background" or "<tool_use_error>...")
  agent transcript  <session dir>/subagents/workflows/<run id>/agent-<agentId>.jsonl
  run record        <session dir>/workflows/<run id>.json  {status, error, scriptPath, script, defaultModel}

The CLI's headline for a limit is not trusted: "You've hit your monthly spend limit" is what
it prints for ANY refusal of an organization whose extra usage is disabled "until" a date
(2026-10-11: it was account 2's five-hour window, or its weekly Fable allowance). The
reason is read from apiError and rate_limit_info instead.

Python 3.9: the hook and the Bash tool run /usr/bin/python3 3.9.6.
"""
from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path

from guard_common import (
    RUN_FINISHED_STATUSES,
    RUN_RECORD_TOLERANCE_SECONDS,
    _last_activity,
    _parse_iso,
    run_record_mtime,
    run_record_status,
    transcript_started_at,
)
import cswap_accounts
from never_idle import LIMIT_ERRORS

SYNTHETIC = "<synthetic>"
_SCRIPT_MODEL_RE = re.compile(r"""model\s*:\s*['"]([A-Za-z0-9._-]+)['"]""")
_EMAIL_RE = re.compile(r"[^\s@'\"<>(),;]+@[^\s@'\"<>(),;]+")


def scrub(text: str) -> str:
    """Never let an e-mail address reach a log or a message."""
    return _EMAIL_RE.sub("<email>", text)


def read_tail(path, nbytes: int = 262144) -> list:
    """The JSON entries in the last nbytes of a .jsonl file (a cut first line dropped)."""
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            start = max(0, size - int(nbytes))
            f.seek(start)
            data = f.read()
    except OSError:
        return []
    lines = data.split(b"\n")
    if start > 0 and lines:
        lines = lines[1:]
    out = []
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            entry = json.loads(line)
        except (ValueError, UnicodeDecodeError):
            continue
        if isinstance(entry, dict):
            out.append(entry)
    return out


def entry_time(entry: dict) -> float | None:
    return _parse_iso(entry.get("timestamp"))


def _model(entry: dict) -> str | None:
    msg = entry.get("message")
    model = msg.get("model") if isinstance(msg, dict) else None
    return model if isinstance(model, str) and model and model != SYNTHETIC else None


_MODEL_SUFFIX_RE = re.compile(r"\[[^\]]*\]$")


def _attached_model(entry: dict) -> str | None:
    """The model a `model` attachment names (claude-opus-5[1m] -> claude-opus-5), or None."""
    if entry.get("type") != "attachment":
        return None
    att = entry.get("attachment")
    if not isinstance(att, dict) or att.get("type") != "model":
        return None
    ident = att.get("identity")
    mid = ident.get("modelId") if isinstance(ident, dict) else None
    return _MODEL_SUFFIX_RE.sub("", mid) if isinstance(mid, str) and mid else None


def is_limit_error(entry: dict) -> bool:
    return bool(entry.get("isApiErrorMessage")) and entry.get("apiError") in LIMIT_ERRORS


def _entry_model(entry: dict) -> str | None:
    """The model an entry shows the session running on: a real assistant turn's, or a `model`
    attachment's (a /model change, an agent's start)."""
    if entry.get("type") == "assistant":
        return _model(entry)
    return _attached_model(entry)


LAST_MODEL_MAX_BYTES = 4 * 1024 * 1024


def last_model(path, tail_bytes: int = 262144, max_bytes: int = LAST_MODEL_MAX_BYTES) -> str | None:
    """The model the transcript's session runs on now: its latest real assistant turn or `model`
    attachment (so a /model change counts before the next turn). When the tail holds neither
    (a long stretch of tool output: 49 of 15 830 gaps in the 2026-10-11 parent transcript were over
    256 KB), it reads further back, up to max_bytes."""
    size = tail_bytes
    while True:
        for line in _tail_lines_reversed(path, size):
            if b'"assistant"' not in line and b'"model"' not in line:
                continue
            try:
                entry = json.loads(line)
            except (ValueError, UnicodeDecodeError):
                continue
            model = _entry_model(entry) if isinstance(entry, dict) else None
            if model:
                return model
        if size >= max_bytes or size >= _file_size(path):
            return None
        size = min(max_bytes, size * 4)


def _file_size(path) -> int:
    try:
        return os.path.getsize(path)
    except OSError:
        return 0


def _tail_lines_reversed(path, nbytes: int) -> list:
    """The complete lines in the last nbytes of a file, last first (raw bytes)."""
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            start = max(0, size - int(nbytes))
            f.seek(start)
            data = f.read()
    except OSError:
        return []
    lines = data.split(b"\n")
    if start > 0 and lines:
        lines = lines[1:]
    return [x for x in reversed(lines) if x.strip()]


def agent_model(path, head_bytes: int = 131072) -> str | None:
    """The model an agent runs on: the `model` attachment at the head of its transcript (written
    before its first turn, so it names the model of an agent that died before any real turn),
    else its last real turn."""
    try:
        with open(path, "rb") as f:
            head = f.read(int(head_bytes))
    except OSError:
        return None
    for line in head.split(b"\n"):
        if b'"model"' not in line or b'"attachment"' not in line:
            continue
        try:
            entry = json.loads(line)
        except (ValueError, UnicodeDecodeError):
            continue
        model = _attached_model(entry) if isinstance(entry, dict) else None
        if model:
            return model
    return last_model(path, 65536, 65536)


_TOOL_RESULT_RE = re.compile(rb'"type"\s*:\s*"tool_result"')
FIRST_CALL_MAX_BYTES = 8 * 1024 * 1024


def first_tool_call(path, max_bytes: int = FIRST_CALL_MAX_BYTES) -> bool:
    """No tool result in the agent's transcript yet: the call being judged is its first (its admission
    under the research cap, gate._admission). A refused call writes a result too, so only the first call
    is ever one. Read from the head until the first result (an agent's first result follows its prompt
    and first turn); a transcript that cannot be read, or holds none in max_bytes, is not a first call."""
    tail = b""
    try:
        with open(path, "rb") as f:
            read = 0
            while read < max_bytes:
                chunk = f.read(262144)
                if not chunk:
                    return True
                if _TOOL_RESULT_RE.search(tail + chunk):
                    return False
                tail = chunk[-64:]
                read += len(chunk)
    except (OSError, TypeError):
        return False
    return False


def models_in(path, tail_bytes: int = 65536) -> set:
    return {m for m in (_model(e) for e in read_tail(path, tail_bytes) if e.get("type") == "assistant") if m}


def turn_after(path, t: float, tail_bytes: int = 262144) -> str | None:
    """The fate of the session's turn(s) after moment t, from its last assistant entry newer
    than t: "usable" (a real reply), "died" (an API error - a dead turn writes to the
    transcript too, so file times cannot tell, RC2), or None (no assistant entry yet)."""
    after = [e for e in read_tail(path, tail_bytes)
             if e.get("type") == "assistant" and (entry_time(e) or 0.0) > t]
    if not after:
        return None
    return "died" if after[-1].get("isApiErrorMessage") else "usable"


def usable_turn_after(path, t: float, tail_bytes: int = 262144) -> bool:
    """Did the session get a turn that worked after moment t? False when no assistant entry
    is newer than t, or the last such entry is an API error (the turn died on a limit)."""
    return turn_after(path, t, tail_bytes) == "usable"


def account_for_org(org: str | None, cfg: dict) -> str | None:
    """The cswap account number whose organization made a call (usage.json / sequence.json)."""
    if not org:
        return None
    d = cswap_accounts.cswap_dir(cfg)
    if d is None:
        return None
    hits = set()
    usage = cswap_accounts._read_json(d / "cache" / "usage.json") or {}
    for num, row in (usage.get("accounts") or {}).items():
        if isinstance(row, dict) and row.get("organizationUuid") == org:
            hits.add(str(num))
    seq = cswap_accounts._read_json(d / "sequence.json") or {}
    for num, rec in (seq.get("accounts") or {}).items():
        if isinstance(rec, dict) and rec.get("organizationUuid") == org:
            hits.add(str(num))
    return hits.pop() if len(hits) == 1 else None


def family(model: str | None) -> str | None:
    """claude-fable-5-1 -> Fable; fable -> Fable."""
    if not model:
        return None
    m = model.lower()
    if m.startswith("claude-"):
        m = m[len("claude-"):]
    name = re.split(r"[-_.\d]", m, maxsplit=1)[0]
    return name.capitalize() if name else None


def _when(epoch) -> str:
    if not isinstance(epoch, (int, float)):
        return "reset time unknown"
    return time.strftime("%a %H:%M", time.localtime(float(epoch)))


def describe_limit(entry: dict, model: str | None, account: str | None) -> str:
    """One honest sentence for a limit death."""
    who = f"account {account}'s" if account else "the active account's"
    if entry.get("apiError") == "model_requires_usage_credits":
        fam = family(model) or "model"
        return (f"{who} weekly {fam} allowance was used up (the CLI's 'monthly spend limit ... Switch to "
                f"another model' wording means this model's weekly allowance; no money cap is involved; other "
                f"models kept working on that account)")
    info = ((entry.get("apiErrorParams") or {}).get("rate_limit_info") or {})
    kind = info.get("rateLimitType")
    if kind == "five_hour":
        label = "five-hour window"
    elif kind == "seven_day":
        label = "weekly window"
    elif isinstance(kind, str) and kind.startswith("seven_day_"):
        label = f"weekly {family(kind[len('seven_day_'):]) or kind} allowance"
    else:
        label = f"{kind or 'usage'} limit"
    text = f"{who} {label} (resets {_when(info.get('resetsAt'))})"
    if info.get("overageDisabledReason") in ("org_level_disabled_until", "org_spend_cap_reached"):
        text += ("; the CLI called it 'monthly spend limit' only because extra usage is disabled for that "
                 "organization - no money cap is involved")
    return text


def limit_reason(path, cfg: dict, tail_bytes: int = 262144) -> str | None:
    """Why the last limit death in a transcript happened, or None when there is none."""
    entries = read_tail(path, tail_bytes)
    for i in range(len(entries) - 1, -1, -1):
        e = entries[i]
        if not is_limit_error(e):
            continue
        model, org = _death_context(entries, i)
        return describe_limit(e, model, account_for_org(org, cfg))
    return None


def last_limit_death(path, tail_bytes: int = 16384) -> dict | None:
    """The transcript's LAST entry when it is a limit error: the agent died on a limit."""
    entries = read_tail(path, tail_bytes)
    return entries[-1] if entries and is_limit_error(entries[-1]) else None


def script_models(text: str) -> set:
    """Models a workflow script pins: model: 'fable' / model: "opus"."""
    return set(_SCRIPT_MODEL_RE.findall(text or ""))


# --- workflow runs -----------------------------------------------------------------------

def parent_transcript(session_dir) -> Path:
    d = Path(str(session_dir))
    return d.parent / f"{d.name}.jsonl"


def run_dir(session_dir, run_id: str) -> Path:
    return Path(str(session_dir)) / "subagents" / "workflows" / run_id


def run_record(session_dir, run_id: str) -> dict:
    try:
        rec = json.loads((Path(str(session_dir)) / "workflows" / f"{run_id}.json").read_text())
    except (OSError, ValueError, UnicodeDecodeError):
        return {}
    return rec if isinstance(rec, dict) else {}


def run_exists(session_dir, run_id: str) -> bool:
    return (Path(str(session_dir)) / "workflows" / f"{run_id}.json").exists() or run_dir(session_dir, run_id).is_dir()


def journal_sets(rdir: Path) -> dict:
    started, done, failed = [], set(), set()
    try:
        text = (Path(rdir) / "journal.jsonl").read_text()
    except OSError:
        text = ""
    for line in text.splitlines():
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        aid, typ = rec.get("agentId"), rec.get("type")
        if not aid:
            continue
        if typ == "started" and aid not in started:
            started.append(aid)
        elif typ == "result":
            done.add(aid)
        elif typ == "failed":
            failed.add(aid)
    return {"started": started, "done": done, "failed": failed}


def incarnation_start(session_dir, run_id: str) -> float:
    """When the run's current incarnation began: the later of the time its terminal record was written
    when the run was resumed after it (activity newer than the record) and the time the gate let the
    resume that started it through (sentinels.resumed_at: a host that dies mid-run writes no record), else 0."""
    import sentinels
    last = _last_activity(run_dir(session_dir, run_id))
    since = 0.0
    if run_record_status(Path(str(session_dir)), run_id) in RUN_FINISHED_STATUSES:
        rec_mtime = run_record_mtime(Path(str(session_dir)), run_id)
        since = rec_mtime if rec_mtime < last - RUN_RECORD_TOLERANCE_SECONDS else 0.0
    return max(since, sentinels.resumed_at(session_dir, run_id, last))


def agents_in_flight(session_dir, run_id: str) -> list:
    """[(agent id, started_at, transcript path)] of the run's current incarnation that the
    journal shows started and not finished, earliest first."""
    rdir = run_dir(session_dir, run_id)
    sets = journal_sets(rdir)
    since = incarnation_start(session_dir, run_id)
    out = []
    for aid in sets["started"]:
        if aid in sets["done"] or aid in sets["failed"]:
            continue
        path = rdir / f"agent-{aid}.jsonl"
        started = transcript_started_at(path) if path.exists() else None
        if started is not None and since and started < since - 1.0:
            continue
        out.append((aid, started, path))
    out.sort(key=lambda x: (x[1] is None, x[1] or 0.0))
    return out


def open_tool_call(rdir, max_transcripts: int = 30) -> dict | None:
    """The latest tool call of a run's agents that has no result yet - an agent whose transcript ends
    in its tool_use entry is inside that call: {"agent", "tool", "at"}, or None."""
    try:
        files = sorted(Path(rdir).glob("agent-*.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True)
    except OSError:
        files = []
    best = None
    for p in files[:max_transcripts]:
        entries = read_tail(p, 65536)
        last = entries[-1] if entries else None
        msg = last.get("message") if isinstance(last, dict) and last.get("type") == "assistant" else None
        content = msg.get("content") if isinstance(msg, dict) else None
        uses = [c for c in content if isinstance(c, dict) and c.get("type") == "tool_use"] \
            if isinstance(content, list) else []
        at = entry_time(last) if uses else None
        if uses and isinstance(at, (int, float)) and (best is None or at > best["at"]):
            best = {"agent": p.stem[len("agent-"):], "tool": str(uses[-1].get("name") or "tool"), "at": at}
    return best


def run_limit_death(session_dir, run_id: str, since: float = 0.0) -> dict | None:
    """The earliest agent of the run that died on a usage limit after `since`:
    {"at", "agent", "entry"}, or None."""
    rdir = run_dir(session_dir, run_id)
    best = None
    try:
        files = list(rdir.glob("agent-*.jsonl"))
    except OSError:
        files = []
    for p in files:
        try:
            if p.stat().st_mtime < since:
                continue
        except OSError:
            continue
        death = last_limit_death(p)
        if death is None:
            continue
        at = entry_time(death) or p.stat().st_mtime
        if at < since:
            continue
        if best is None or at < best["at"]:
            best = {"at": at, "agent": p.stem[len("agent-"):], "entry": death, "path": str(p)}
    return best


def run_models(session_dir, run_id: str, max_transcripts: int = 60) -> set:
    """Models the run uses anywhere: its agents' turns, its script's pins, the record's default
    (room.py --explain; the fallback of resume_models)."""
    models = set()
    rdir = run_dir(session_dir, run_id)
    try:
        files = sorted(rdir.glob("agent-*.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True)
    except OSError:
        files = []
    for p in files[:max_transcripts]:
        models |= models_in(p)
    rec = run_record(session_dir, run_id)
    if isinstance(rec.get("defaultModel"), str):
        models.add(rec["defaultModel"])
    script_text = rec.get("script") if isinstance(rec.get("script"), str) else ""
    path = rec.get("scriptPath")
    if isinstance(path, str) and path:
        try:
            script_text += "\n" + Path(path).read_text()
        except OSError:
            pass
    return models | script_models(script_text)


def unfinished_agents(session_dir, run_id: str) -> list:
    """[(cache key, agent id, transcript path)] of the run's work that has no result: what a resume
    runs again (a key with a result line is served from cache). Per key the latest started agent;
    lines without a key count by their agent id."""
    try:
        text = (run_dir(session_dir, run_id) / "journal.jsonl").read_text()
    except OSError:
        return []
    latest, done = {}, set()
    for line in text.splitlines():
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if not isinstance(rec, dict) or not rec.get("agentId"):
            continue
        key = rec.get("key") or rec["agentId"]
        if rec.get("type") == "started":
            latest.pop(key, None)                      # keep launch order: the latest start goes last
            latest[key] = rec["agentId"]
        elif rec.get("type") == "result":
            done.add(key)
    rdir = run_dir(session_dir, run_id)
    return [(k, aid, rdir / f"agent-{aid}.jsonl") for k, aid in latest.items() if k not in done]


def resume_models(session_dir, run_id: str) -> set:
    """Models a resume of the run starts with: those of its unfinished agents (verify round 1, F1:
    every pin of a script made an Opus build phase "Fable work"). An EMPTY set when the journal shows
    steps and none is unfinished (the run stopped between two steps): finished steps come from the
    resume cache, and the step to come is judged by its own model at its first tool call
    (gate._admission). Unknown - no step in the journal, or an unfinished agent whose model cannot be
    read - falls back to every model the run uses (run_models)."""
    if not journal_sets(run_dir(session_dir, run_id))["started"]:
        return run_models(session_dir, run_id)
    models = set()
    for _key, _aid, path in unfinished_agents(session_dir, run_id):
        m = agent_model(path)
        if not m:
            return run_models(session_dir, run_id)
        models.add(m)
    return models


def tool_result_status(path, tool_use_id: str, tail_bytes: int = 262144) -> str | None:
    """The result the session got for one of its tool calls: "error" (is_error true), "ok", or None
    (no result in the transcript's tail yet)."""
    if not isinstance(tool_use_id, str) or not tool_use_id:
        return None
    needle = tool_use_id.encode()
    for line in _tail_lines_reversed(path, tail_bytes):
        if needle not in line or b"tool_result" not in line:
            continue
        try:
            entry = json.loads(line)
        except (ValueError, UnicodeDecodeError):
            continue
        msg = entry.get("message") if isinstance(entry, dict) else None
        content = msg.get("content") if isinstance(msg, dict) else None
        for c in content if isinstance(content, list) else []:
            if isinstance(c, dict) and c.get("type") == "tool_result" and c.get("tool_use_id") == tool_use_id:
                return "error" if c.get("is_error") else "ok"
    return None


def _death_context(entries: list, i: int) -> tuple:
    """(model, organization) of the turn that died at entries[i]: the last real model or `model`
    attachment and the last credential_org before it."""
    model, org = None, None
    for prev in reversed(entries[:i]):
        if model is None:
            model = _entry_model(prev)
        att = prev.get("attachment") if prev.get("type") == "attachment" else None
        if org is None and isinstance(att, dict) and att.get("type") == "credential_org":
            org = att.get("organizationUuid")
        if model and org:
            break
    return model, org


ORG_MAX_BYTES = 16 * 1024 * 1024


def last_org(path, tail_bytes: int = 262144, max_bytes: int = ORG_MAX_BYTES) -> str | None:
    """The organization of the transcript's latest credential_org attachment, however far back (up to
    max_bytes). The CLI writes one at an agent's start and at an account switch only - not per call:
    of 8 real allowance deaths, the 4 agents that worked before dying had theirs 806-1038 KB back, and
    5 of the parent's last 8 deaths 158-991 KB back (verification round 2, refute F4)."""
    size = tail_bytes
    while True:
        for line in _tail_lines_reversed(path, size):
            if b"credential_org" not in line:
                continue
            try:
                entry = json.loads(line)
            except (ValueError, UnicodeDecodeError):
                continue
            att = entry.get("attachment") if isinstance(entry, dict) and entry.get("type") == "attachment" else None
            if isinstance(att, dict) and att.get("type") == "credential_org" and isinstance(att.get("organizationUuid"), str):
                return att["organizationUuid"]
        if size >= max_bytes or size >= _file_size(path):
            return None
        size = min(max_bytes, size * 4)


def death_id(path, at) -> str:
    """A death's identity: the transcript and the death's time (scopes records each death once)."""
    return f"{Path(str(path)).resolve()}@{float(at):.3f}" if isinstance(at, (int, float)) else str(path)


def allowance_death(path, tail_bytes: int = 65536, skip_ids=()) -> dict | None:
    """When the transcript's last entry is a death on a model's weekly allowance
    (model_requires_usage_credits): {"at", "model", "org", "id"}; else None. The model and the
    organization are the ones of the turn that died, read as far back as they were written (an
    agent's model from the attachment at its head; the org from the latest credential_org), never
    left to whoever notes the death (verification round 2, refute F4 and R7)."""
    last = _tail_lines_reversed(path, 16384)[:1]
    if not last or b"model_requires_usage_credits" not in last[0]:
        return None                                   # cheap: only the last line can be the death
    entries = read_tail(path, tail_bytes)
    if not entries or entries[-1].get("apiError") != "model_requires_usage_credits" \
            or not entries[-1].get("isApiErrorMessage"):
        return None
    at = entry_time(entries[-1])
    ident = death_id(path, at)
    if ident in skip_ids:
        return None                                   # recorded already (scopes.load_noted_deaths)
    model, org = _death_context(entries, len(entries) - 1)
    if model is None:
        model = agent_model(path) if Path(str(path)).name.startswith("agent-") else last_model(path)
    if not isinstance(org, str):
        org = last_org(path)
    return {"at": at, "model": model, "org": org if isinstance(org, str) else None, "id": ident}


def run_allowance_deaths(session_dir, run_id: str, since: float = 0.0, max_transcripts: int = 120,
                         skip_ids=()) -> list:
    """Every agent of the run whose transcript ends in a death on a model's weekly allowance, written
    after `since`: [{"at", "model", "org", "id", "agent"}] - without the deaths in skip_ids."""
    out = []
    try:
        files = sorted(run_dir(session_dir, run_id).glob("agent-*.jsonl"), key=lambda p: p.stat().st_mtime,
                       reverse=True)
    except OSError:
        files = []
    for p in files[:max_transcripts]:
        try:
            if p.stat().st_mtime < since:
                continue
        except OSError:
            continue
        death = allowance_death(p, skip_ids=skip_ids)
        if death is not None:
            death["agent"] = p.stem[len("agent-"):]
            out.append(death)
    return out
