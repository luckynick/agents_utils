"""claude-usage-guard: the run sentinel's registry, its arm-command shape, and the wake
markers the gate leaves for it.

A sentinel (run_sentinel.py) is a zero-token background process a session starts with
the Bash tool (run_in_background: true). Its EXIT is what gives an idle session a turn
- the only thing that reliably does (forensics 2026-10-11 section 12) - so it exits only
when the session has something to do and the active account has room for it.

Registry: <guard dir>/sentinels/<session id>.json, one per session that ever armed one:
  {pid, session_id, session_dir, transcript, started_at, heartbeat_at, state, requests,
   watching, claude_pid, note}
  state: watching | waiting | switching | probing   (alive)
         exited | orphaned | stopped | cleared      (gone)
Entries are never deleted: the auto-resume watcher must never fork a session that uses a
sentinel (it wakes in place; a headless fork would run in parallel with it), alive or not.

<guard dir>/sentinels/<session id>.backstop.json   the session's backstop (run_sentinel.py --backstop):
                                                  outlives the sentinel's wake-ups and wakes the
                                                  session once more when a wake-up turn died or
                                                  never came (role "backstop"; same fields)
<guard dir>/sentinels/<session id>.requests.jsonl  requests appended by a second arm
                                                  (--resume / --paused) for the live one
<guard dir>/sentinels/<session id>.denied.json     the last room-based denial of the session
                                                  (the gate writes it; a denial newer than the
                                                  sentinel's start is a reason to wake)
<guard dir>/sentinels/<session id>.paused.json     the sentinel's --paused arm time; the gate stamps
                                                  cleared_at when it lets a call of the parent through
                                                  after it (the pause is over: no wake for it)
<guard dir>/sentinels/<session id>.report.txt      the last wake-up report (also its stdout)
<guard dir>/probe_blind.json                      a sentinel's probe worked but the parser read nothing
                                                  (kept until a readable probe; idle_check.py reports it)
<guard dir>/workflow_claims.json                  Workflow calls the gate allowed whose run has not
                                                  shown activity yet (one run at a time; written
                                                  under workflow_claims.lock)

Python 3.9: the hook and the Bash tool run /usr/bin/python3 3.9.6.
"""
from __future__ import annotations

import fcntl
import json
import os
import re
import tempfile
import time
from pathlib import Path

import never_idle
from guard_common import (
    RUN_FINISHED_STATUSES,
    RUN_RECORD_TOLERANCE_SECONDS,
    _journal_summary,
    _last_activity,
    guard_dir,
    live_workflow_runs,
    run_record_mtime,
    run_record_status,
    transcript_started_at,
)

SENTINEL_DIR = "sentinels"
SENTINEL_LOG_FILE = "sentinel.log"
NEVER_IDLE_LOG_FILE = "never_idle.log"
FREEZE_FILE = "run_freeze.json"
CLAIMS_FILE = "workflow_claims.json"
CLAIMS_LOCK_FILE = "workflow_claims.lock"
LIVE_STATES = frozenset({"watching", "waiting", "switching", "probing"})
_SESSION_ID_RE = re.compile(r"[A-Za-z0-9_.-]{1,128}")
_RUN_ID_RE = re.compile(r"[A-Za-z0-9_.-]{1,64}")


def registry_dir() -> Path:
    return guard_dir() / SENTINEL_DIR


def valid_session_id(session_id: object) -> bool:
    return isinstance(session_id, str) and bool(_SESSION_ID_RE.fullmatch(session_id)) and session_id not in (".", "..")


BACKSTOP_SUFFIX = ".backstop.json"
PAUSED_SUFFIX = ".paused.json"


def entry_path(session_id: str, role: str = "sentinel") -> Path:
    """<session id>.json for the sentinel, <session id>.backstop.json for its backstop."""
    return registry_dir() / (f"{session_id}{BACKSTOP_SUFFIX}" if role == "backstop" else f"{session_id}.json")


def _read_json(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError, UnicodeDecodeError):
        return None
    return data if isinstance(data, dict) else None


def _write_json_atomic(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".tmp-", suffix=".json")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(data, f, indent=1, sort_keys=True)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def load_entry(session_id: object, role: str = "sentinel") -> dict | None:
    if not valid_session_id(session_id):
        return None
    return _read_json(entry_path(str(session_id), role))


def save_entry(entry: dict) -> None:
    _write_json_atomic(entry_path(str(entry["session_id"]), str(entry.get("role") or "sentinel")), entry)


def registered(session_id: object) -> dict | None:
    """The session's registry entry in any state, its sentinel's or else its backstop's (None
    when it never armed either)."""
    return load_entry(session_id) or load_entry(session_id, "backstop")


def backstop_required(cfg: dict) -> bool:
    return bool(never_idle.setting(cfg, "sentinel_backstop"))


def watcher_skip_reason(session_id: str, info: dict, cfg: dict) -> str | None:
    """Why the auto-resume watcher must NOT fork this paused session (None: it forks it).
    One function for the watcher's decision and the gate's promise, so the pause text can
    never promise a fork the watcher will not do (RC14, 2026-10-11 17:13 and 21:47)."""
    reg = registered(session_id)
    if reg is not None:
        return (f"it uses a usage-guard sentinel (pid {reg.get('pid', '?')}, state {reg.get('state', '?')}), "
                "which wakes it in place; a headless fork would run in parallel with it")
    if info.get("self_scheduled"):
        tool = info.get("self_scheduled_tool") or "ScheduleWakeup"
        at = info.get("self_scheduled_at")
        when = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(at)) if isinstance(at, (int, float)) else "?"
        return f"it scheduled its own wake-up ({tool} at {when}); a headless fork would run in parallel with it"
    if info.get("workflows") and cfg.get("auto_resume_with_workflows", "skip") != "fork":
        runs = ", ".join(info["workflows"]) if isinstance(info["workflows"], dict) else "?"
        return (f"workflow run(s) {runs} were in flight and can only be resumed from the original session "
                "(resumeFromRunId is same-session); it continues when someone returns to it")
    return None


def save_entry_fields(session_id: str, **fields) -> None:
    entry = load_entry(session_id) or {"session_id": session_id}
    entry.update(fields)
    save_entry(entry)


def all_entries(role: str = "sentinel") -> list:
    """Every session's sentinel entry (role "backstop": every backstop entry)."""
    out = []
    try:
        paths = sorted(registry_dir().glob("*.json"))
    except OSError:
        paths = []
    for p in paths:
        if p.name.endswith((".denied.json", PAUSED_SUFFIX)) or (p.name.endswith(BACKSTOP_SUFFIX) != (role == "backstop")):
            continue
        e = _read_json(p)
        if isinstance(e, dict) and e.get("session_id"):
            out.append(e)
    return out


def pid_alive(pid) -> bool:
    try:
        pid = int(pid)
    except (TypeError, ValueError, OverflowError):
        return False
    if pid <= 1:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except (OSError, OverflowError):                   # an out-of-range pid is no process (verify r2, cost-1)
        return False
    return True


def entry_alive(entry: dict | None, cfg: dict, now: float) -> bool:
    """A live sentinel: a live state, its process running, its heartbeat fresh, and the session
    process it serves (session_pid, when it found one) still there - after a VS Code reload or
    a CLI crash its exit would wake nobody, so it is not the session's sentinel any more."""
    if not isinstance(entry, dict) or entry.get("state") not in LIVE_STATES or not pid_alive(entry.get("pid")):
        return False
    if entry.get("session_pid") is not None and not pid_alive(entry.get("session_pid")):
        return False
    hb = entry.get("heartbeat_at")
    return isinstance(hb, (int, float)) and now - float(hb) <= never_idle.number(cfg, "sentinel_stale_seconds")


def live_entry(session_id: object, cfg: dict, now: float, grace: float = 0.0, role: str = "sentinel") -> dict | None:
    """The session's live sentinel (or backstop), waiting up to `grace` seconds for one just armed."""
    deadline = time.time() + max(0.0, grace)
    while True:
        entry = load_entry(session_id, role)
        if entry_alive(entry, cfg, time.time() if grace else now):
            return entry
        if time.time() >= deadline:
            return None
        time.sleep(0.1)


# --- the arm shape -----------------------------------------------------------------------

ARM_MARKER = "usage-guard-sentinel"
# Paths in the arm command: no shell metacharacter, quote, expansion or whitespace - the arm
# runs in every state, paused included, so nothing may ride on it ("$(...)/.." would still
# resolve to the right path).
_PATH = r"[A-Za-z0-9_./:@%+=,-]+"
_PATH_RE = re.compile(_PATH)
ARM_RE = re.compile(
    r"\s*#\s*usage-guard-sentinel[ \t]*\n[ \t]*python3 (?P<script>" + _PATH + r") --session (?P<session>[A-Za-z0-9_.-]{1,128})"
    r" --session-dir (?P<session_dir>" + _PATH + r")"
    r"(?P<flags>(?: --resume [A-Za-z0-9_.-]{1,64}| --launch " + _PATH + r"| --paused| --backstop| --poll \d{1,3})*)\s*")
_FLAG_RE = re.compile(r" --resume ([A-Za-z0-9_.-]{1,64})| --launch (" + _PATH + r")| (--paused)| (--backstop)| --poll (\d{1,3})")


def armable(session_dir: object) -> bool:
    """Can this session's arm command be written in the arm shape at all? (A session dir or
    package path with a space or a shell character cannot; such a session is never asked for
    a sentinel rather than locked out of Workflow.)"""
    return (isinstance(session_dir, str) and bool(_PATH_RE.fullmatch(session_dir))
            and bool(_PATH_RE.fullmatch(str(sentinel_script()))))


def looks_like_arm(command: object) -> bool:
    """A Bash command that means to be the sentinel (its first line is the marker)."""
    if not isinstance(command, str):
        return False
    first = command.lstrip().split("\n", 1)[0]
    return first.startswith("#") and ARM_MARKER in first


def parse_arm(command: object) -> dict | None:
    if not isinstance(command, str):
        return None
    m = ARM_RE.fullmatch(command)
    if not m:
        return None
    resume, launch, paused, backstop, poll = [], [], False, False, None
    for r, lw, p, b, n in _FLAG_RE.findall(m.group("flags")):
        if r:
            resume.append(r)
        elif lw:
            launch.append(lw)
        elif p:
            paused = True
        elif b:
            backstop = True
        elif n:
            poll = int(n)
    return {"script": m.group("script"), "session": m.group("session"), "session_dir": m.group("session_dir"),
            "resume": resume, "launch": launch, "paused": paused, "backstop": backstop, "poll": poll}


def sentinel_script() -> Path:
    return Path(__file__).resolve().parent / "run_sentinel.py"


def arm_command(session_id: str, session_dir: str, resume=(), paused: bool = False, backstop: bool = False,
                launch=()) -> str:
    flags = ("".join(f" --resume {r}" for r in resume) + "".join(f" --launch {p}" for p in launch)
             + (" --paused" if paused else "") + (" --backstop" if backstop else ""))
    return (f"# usage-guard-sentinel\npython3 {sentinel_script()} --session {session_id} "
            f"--session-dir {session_dir}{flags}")


def arm_call_text(cfg: dict, session_id: str, session_dir: str, resume=(), paused: bool = False,
                  backstop: bool = False, launch=()) -> str:
    """The exact Bash call that arms this session's sentinel (or its backstop)."""
    if backstop:
        return ("Arm the usage-guard backstop with ONE Bash tool call: run_in_background: true, description "
                f"\"{never_idle.setting(cfg, 'sentinel_description')}\", and exactly this command:\n"
                f"{arm_command(session_id, session_dir, backstop=True)}\n"
                "(It costs no tokens and outlives the sentinel's wake-ups: it wakes this session once more only "
                "when a wake-up turn of the sentinel died or never came. When it completes, Read its output file "
                "and do what it says.)")
    return ("Arm the usage-guard sentinel with ONE Bash tool call: run_in_background: true, description "
            f"\"{never_idle.setting(cfg, 'sentinel_description')}\", and exactly this command:\n"
            f"{arm_command(session_id, session_dir, resume, paused, launch=launch)}\n"
            "(It costs no tokens while it waits. When it completes - you get only 'Background command ... "
            "completed' - Read its output file and do what it says.)")


def missing_arm_text(cfg: dict, session_id: str, session_dir: str, now: float, resume=(), paused: bool = False,
                     grace: float = 0.0) -> str:
    """The arm call(s) this session still needs: its sentinel and - when sentinel_backstop is on -
    its backstop, for whichever has no live process. "" when both are live."""
    parts = []
    if live_entry(session_id, cfg, now, grace) is None:
        parts.append(arm_call_text(cfg, session_id, session_dir, resume, paused))
    if backstop_required(cfg) and live_entry(session_id, cfg, now, grace, role="backstop") is None:
        parts.append(arm_call_text(cfg, session_id, session_dir, backstop=True))
    return " ALSO: ".join(parts)


def arm_problem(payload: dict, tool_input: dict, ctx: dict, cfg: dict, attribution: dict | None) -> str | None:
    """Why this Bash call is not an acceptable sentinel arm for the calling session, or None."""
    session_id = ctx.get("session_id") or payload.get("session_id")
    session_dir = ctx.get("session_dir")
    if not valid_session_id(session_id) or not session_dir:
        return ("usage-guard: a sentinel needs the session's id and transcript path, and this call carries "
                "neither; it cannot be armed from here.")
    parsed = parse_arm(tool_input.get("command"))
    resume = parsed["resume"] if parsed else []
    launch = parsed["launch"] if parsed else []
    paused = parsed["paused"] if parsed else False
    backstop = parsed["backstop"] if parsed else False
    right = arm_call_text(cfg, session_id, session_dir, () if backstop else resume, False if backstop else paused,
                          backstop, () if backstop else launch)

    def refuse(why: str) -> str:
        return f"usage-guard: not a valid sentinel arm - {why}. {right}"

    if attribution and attribution.get("kind") in ("workflow", "plain"):
        return ("usage-guard: only the parent session can arm its sentinel (a subagent's background exit wakes "
                "the subagent, not the session). Do not arm one from a subagent.")
    if parsed is None:
        return refuse("the command is not exactly the sentinel shape (one marker line, one python3 line, no "
                      "other commands)")
    try:
        same_script = Path(parsed["script"]).resolve() == sentinel_script()
    except OSError:
        same_script = False
    if not same_script:
        return refuse(f"the script must be {sentinel_script()}")
    if parsed["session"] != session_id:
        return refuse(f"--session must be this session's id ({session_id})")
    try:
        same_dir = Path(parsed["session_dir"]).resolve() == Path(session_dir).resolve()
    except OSError:
        same_dir = False
    if not same_dir:
        return refuse(f"--session-dir must be this session's directory ({session_dir})")
    carried = ", ".join(sorted(str(k) for k in tool_input)) or "nothing"
    if never_idle.setting(cfg, "sentinel_require_background") and tool_input.get("run_in_background") is not True:
        return refuse("it must run with run_in_background: true (in the foreground it would block this session; "
                      f"this call's tool_input carried: {carried})")
    if never_idle.setting(cfg, "sentinel_require_description") and \
            tool_input.get("description") != never_idle.setting(cfg, "sentinel_description"):
        return refuse("the description must be exactly the one below (it is all you see when it completes; "
                      f"this call's tool_input carried: {carried})")
    if backstop and (resume or paused or launch):
        return refuse("the backstop takes no --resume, --launch or --paused (it waits for the sentinel's wake-ups, "
                      "not for work)")
    import transcripts
    for rid in resume:
        if not transcripts.run_exists(session_dir, rid):
            return refuse(f"--resume {rid}: this session has no workflow run {rid}")
    for path in launch:
        if not path.endswith(".js"):
            return refuse(f"--launch {path}: not a workflow script (a .js file)")
        if not Path(path).is_file():
            return refuse(f"--launch {path}: the script does not exist")
    if parsed["poll"] is not None and not 1 <= parsed["poll"] <= 300:
        return refuse("--poll must be 1-300 seconds")
    return None


# --- what the gate leaves for the sentinel ------------------------------------------------

def denial_path(session_id: str) -> Path:
    return registry_dir() / f"{session_id}.denied.json"


def write_denial(session_id: object, decision: str, tool: str, resume_run: str | None, models, now: float) -> None:
    """The session was refused for lack of room (or one-run): a reason for its sentinel to wake
    once the refused work can proceed."""
    if not valid_session_id(session_id):
        return
    try:
        _write_json_atomic(denial_path(str(session_id)), {
            "at": now, "decision": decision, "tool": tool, "resume_run": resume_run,
            "models": list(models) if models is not None else None})
    except OSError:
        pass


def load_denial(session_id: str) -> dict | None:
    return _read_json(denial_path(session_id)) if valid_session_id(session_id) else None


def clear_denial(session_id: object, now: float, workflow: bool) -> bool:
    """The gate let a call of the session's PARENT through after a room refusal: the session works
    again, so that refusal is no reason to wake it (verify round 1, refute F4). A refused Workflow
    call is cleared only by an allowed Workflow call (other work does not resume the run). The
    refused turn's own reply makes no call, so it clears nothing. Any such call also clears the
    session's --paused arm (paused_path; verification round 3, refute F4). True when the refusal
    was cleared."""
    if not valid_session_id(session_id):
        return False
    _clear_marker(paused_path(str(session_id)), now)
    try:
        marker = load_denial(str(session_id))
        at = marker.get("at") if marker else None
        if not isinstance(at, (int, float)) or at >= now or marker.get("cleared_at"):
            return False
        if marker.get("tool") == "Workflow" and not workflow:
            return False
        marker["cleared_at"] = now
        _write_json_atomic(denial_path(str(session_id)), marker)
        return True
    except OSError:
        return False


def paused_path(session_id: str) -> Path:
    return registry_dir() / f"{session_id}{PAUSED_SUFFIX}"


def write_paused(session_id: str, at: float) -> None:
    """The sentinel holds a --paused want armed at `at`: the gate clears it (cleared_at) when it lets
    a call of the session's parent through after that - the session works again, so the pause is no
    reason to wake it (verification round 3, refute F4)."""
    if not valid_session_id(session_id):
        return
    try:
        _write_json_atomic(paused_path(session_id), {"at": float(at)})
    except OSError:
        pass


def paused_cleared_at(session_id: str, armed_at: float) -> float | None:
    """When the gate let a call of the parent through after the --paused arm of `armed_at`, else None."""
    m = _read_json(paused_path(session_id)) if valid_session_id(session_id) else None
    at, cleared = (m or {}).get("at"), (m or {}).get("cleared_at")
    if isinstance(at, (int, float)) and isinstance(cleared, (int, float)) and cleared >= at >= armed_at - 0.001:
        return float(cleared)
    return None


def _clear_marker(path: Path, now: float) -> None:
    """Stamp cleared_at on a marker written before now and not cleared since. A stat when there is none."""
    try:
        if not path.exists():
            return
        m = _read_json(path)
        at = (m or {}).get("at")
        if not isinstance(at, (int, float)) or at >= now or isinstance(m.get("cleared_at"), (int, float)):
            return
        m["cleared_at"] = now
        _write_json_atomic(path, m)
    except OSError:
        pass


# --- a probe the parser cannot read (verification round 3, N3) ------------------------------

PROBE_BLIND_FILE = "probe_blind.json"


def note_blind_probe(detail: str, now: float) -> None:
    """The sentinel's probe worked (exit 0) but gave no rate-limit event the parser knows: kept until a
    probe gives a reading, so the outside check (idle_check.py) tells the owner."""
    try:
        path = guard_dir() / PROBE_BLIND_FILE
        prev = _read_json(path) or {}
        first = prev.get("first_at") if isinstance(prev.get("first_at"), (int, float)) else now
        _write_json_atomic(path, {"first_at": first, "last_at": now, "count": int(prev.get("count") or 0) + 1,
                                  "detail": str(detail)[:240]})
    except (OSError, ValueError, TypeError):
        pass


def clear_blind_probe() -> None:
    try:
        (guard_dir() / PROBE_BLIND_FILE).unlink()
    except OSError:
        pass


def load_blind_probe() -> dict | None:
    return _read_json(guard_dir() / PROBE_BLIND_FILE)


def requests_path(session_id: str) -> Path:
    return registry_dir() / f"{session_id}.requests.jsonl"


def append_request(session_id: str, request: dict) -> None:
    registry_dir().mkdir(parents=True, exist_ok=True)
    with open(requests_path(session_id), "a") as f:
        f.write(json.dumps(request) + "\n")


def read_requests(session_id: str) -> list:
    try:
        lines = requests_path(session_id).read_text().splitlines()
    except OSError:
        return []
    out = []
    for line in lines:
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if isinstance(rec, dict):
            out.append(rec)
    return out


# --- runs in flight anywhere (one run at a time) -------------------------------------------

def max_runs(cfg: dict) -> int:
    """How many workflow runs may be in flight machine-wide (max_runs_at_a_time, at least 1)."""
    value = cfg.get("max_runs_at_a_time") if isinstance(cfg, dict) else None
    if value is None:
        value = never_idle.DEFAULTS.get("max_runs_at_a_time", 1)
    try:
        return max(1, int(value))
    except (TypeError, ValueError):
        return 1


def runs_in_flight(cfg: dict, now: float, exclude_session: str | None = None, claims: bool = True) -> list:
    """Workflow runs in flight in any session that ever armed a sentinel: judged on the
    session's journals and transcripts (live_workflow_runs), never on the registry's word - then
    the runs that may still be running (unended_runs: no end, written within sentinel_stale_run_seconds -
    an agent inside a long tool call writes nothing until it returns; verification round 3, refute F2),
    unless the registry knows the session's process is gone (its runs ended with it) - plus (claims) the
    Workflow calls the gate allowed whose run has not shown activity yet."""
    out = []
    for e in all_entries():
        if e.get("session_id") == exclude_session or not e.get("session_dir"):
            continue
        live = live_workflow_runs(Path(str(e["session_dir"])), cfg, now)
        for run in live:
            out.append({"session_id": e["session_id"], "pid": e.get("pid"), "state": e.get("state"),
                        "alive": entry_alive(e, cfg, now), "run_id": run["run_id"],
                        "last_activity": run["last_activity"], "status": run.get("status")})
        gone = e.get("session_pid") is not None and not pid_alive(e.get("session_pid"))
        ids = {r["run_id"] for r in live}
        for q in unended_runs(e["session_dir"], cfg, now):
            if gone and q.get("host") != "alive":
                continue                      # its runs ended with that process - unless another one hosts it
            if q["run_id"] not in ids:
                out.append({"session_id": e["session_id"], "pid": e.get("pid"), "state": e.get("state"),
                            "alive": entry_alive(e, cfg, now), "run_id": q["run_id"],
                            "last_activity": q["last_activity"], "status": "may still be running", "quiet": q})
    if claims:
        out += [claim_block(c) for c in pending_claims(cfg, now) if c.get("session_id") != exclude_session]
    return out


# --- claims: a Workflow call the gate allowed, until its run shows up -------------------------
# The gate sees a run only once its directory has activity, and two Workflow calls in one message
# can both be judged before the first run writes anything (verify round 1, F3). So every Workflow
# call the gate allows is recorded - under a lock, together with the check - and counts as a run
# in flight until a run of its session shows activity after it (then the run itself counts), its
# tool result says it failed to launch, or workflow_claim_seconds pass.

def _load_claims() -> list:
    data = _read_json(guard_dir() / CLAIMS_FILE) or {}
    claims = data.get("claims")
    return [c for c in claims if isinstance(c, dict)] if isinstance(claims, list) else []


def claim_state(c: dict, cfg: dict, now: float) -> str:
    """pending | started (a run of its session shows activity after it) | void (its tool result is
    an error: nothing launched) | lapsed."""
    at = c.get("at")
    if not isinstance(at, (int, float)):
        return "void"
    sdir = c.get("session_dir")
    if sdir and any(r["last_activity"] > at for r in live_workflow_runs(Path(str(sdir)), cfg, now)):
        return "started"
    if c.get("transcript") and c.get("tool_use_id"):
        import transcripts
        if transcripts.tool_result_status(c["transcript"], c["tool_use_id"]) == "error":
            return "void"
    if now - at > never_idle.number(cfg, "workflow_claim_seconds"):
        return "lapsed"
    return "pending"


def pending_claims(cfg: dict, now: float) -> list:
    return [c for c in _load_claims() if claim_state(c, cfg, now) == "pending"]


def claim_block(c: dict) -> dict:
    """A pending claim in the shape of runs_in_flight's rows."""
    return {"session_id": c.get("session_id"), "pid": None, "state": "launching", "alive": True,
            "run_id": c.get("resume_run") or "a new run", "last_activity": c.get("at"), "status": "launching",
            "claim": True, "lapses_at": c.get("lapses_at")}


def _flock(f, timeout: float) -> bool:
    deadline = time.time() + timeout
    while True:
        try:
            fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except OSError:
            if time.time() >= deadline:
                return False
            time.sleep(0.02)


def claim_workflow(session_id: str, session_dir: str | None, transcript: str | None, resume_run: str | None,
                   tool_use_id: str | None, cfg: dict, now: float) -> dict | None:
    """Under the claims lock: the pending claim that keeps this Workflow call from starting (in
    runs_in_flight's row shape), or None once this call's claim is recorded."""
    d = guard_dir()
    d.mkdir(parents=True, exist_ok=True)
    with open(d / CLAIMS_LOCK_FILE, "a") as lock:
        if not _flock(lock, 3.0):
            return {"session_id": "?", "pid": None, "state": "lock busy", "run_id": "(unknown: the one-run lock "
                    "stayed busy for 3 s)", "last_activity": now, "status": "?", "claim": True, "lapses_at": now}
        try:
            keep = [c for c in _load_claims() if claim_state(c, cfg, now) == "pending"]
            blocking = [c for c in keep if not (tool_use_id and c.get("tool_use_id") == tool_use_id)]
            limit = max_runs(cfg)
            if limit > 1:
                # one run per session still: this session's other pending call blocks by itself; the
                # calls and runs of other sessions block once they fill max_runs_at_a_time (the runs
                # are counted here too, under the lock: one of them may have started since the gate looked)
                own = [c for c in blocking if c.get("session_id") == session_id]
                if own:
                    return claim_block(own[0])
                others = runs_in_flight(cfg, now, exclude_session=session_id, claims=False)
                others += [claim_block(c) for c in blocking]
                if len(others) >= limit:
                    return others[0]
            elif blocking:
                return claim_block(blocking[0])
            keep.append({"session_id": session_id, "session_dir": session_dir, "transcript": transcript,
                         "resume_run": resume_run, "tool_use_id": tool_use_id, "at": now,
                         "lapses_at": now + never_idle.number(cfg, "workflow_claim_seconds")})
            _write_json_atomic(d / CLAIMS_FILE, {"claims": keep})
            return None
        finally:
            try:
                fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass


# --- a run's host: the Claude Code process it runs in (owner, 2026-10-28) --------------------
# A workflow runs inside the Claude Code process that launched (or resumed) it, so whether a run with
# no end can still be running is a fact about that process, not about a clock: a run that last wrote
# before the machine booted is dead, a run whose host process is gone is dead, and a run whose host is
# alive may still be inside a long tool call however quiet it is. The gate records the host when it lets
# a Workflow call through (record_run_host); sentinel_stale_run_seconds is only the fallback for a run
# whose host is unknown. A pid counts as the host only while its start time matches the recorded one
# (pids are reused).

SESSION_PROCESS_NAMES = ("claude",)
RUN_HOST_FILE = "run_hosts.json"
HOST_START_TOLERANCE_SECONDS = 2.0
BOOT_TIME_ENV = "CLAUDE_USAGE_GUARD_BOOT_TIME"     # tests pin the boot time; unset in production


def ps_output(args: list) -> str:
    import subprocess
    try:
        return subprocess.run(["ps", *args], capture_output=True, text=True, timeout=5,
                              env=dict(os.environ, LC_ALL="C")).stdout
    except (OSError, subprocess.TimeoutExpired):
        return ""


def find_session_process() -> int | None:
    """The nearest ancestor that is the Claude Code process (its exit orphans us)."""
    pid = os.getppid()
    for _ in range(12):
        if pid <= 1:
            return None
        out = ps_output(["-o", "ppid=,comm=", "-p", str(pid)]).strip()
        if not out:
            return None
        parts = out.split(None, 1)
        if len(parts) < 2:
            return None
        if os.path.basename(parts[1].strip()) in SESSION_PROCESS_NAMES:
            return pid
        try:
            pid = int(parts[0])
        except ValueError:
            return None
    return None


_PID_INFO: dict = {}                               # pid -> (read at, (started, name) or None)
PID_INFO_TTL_SECONDS = 20.0                        # one ps per distinct host per check, not one per run


def process_info(pid) -> tuple | None:
    """(started, name) of process pid as ps reports them, or None when ps cannot tell (it failed, or the
    pid is not running - callers ask pid_alive first)."""
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return None
    now = time.time()
    hit = _PID_INFO.get(pid)
    if hit and now - hit[0] < PID_INFO_TTL_SECONDS:
        return hit[1]
    out = ps_output(["-o", "lstart=,comm=", "-p", str(pid)]).strip()
    info = None
    if len(out) > 24:                                  # lstart is 24 characters: 'Wed Oct 28 18:57:01 2026'
        try:
            info = (time.mktime(time.strptime(out[:24], "%a %b %d %H:%M:%S %Y")), os.path.basename(out[24:].strip()))
        except ValueError:
            info = None
    _PID_INFO[pid] = (now, info)
    return info


def process_started(pid) -> float | None:
    """When process pid started (seconds since the epoch), or None if ps cannot tell."""
    info = process_info(pid)
    return info[0] if info else None


_BOOT_TIME: list = []                              # read once per process: the gate runs on every tool call


def boot_time() -> float | None:
    """When the machine booted (seconds since the epoch), or None if it cannot be read."""
    pinned = os.environ.get(BOOT_TIME_ENV)
    if pinned:
        try:
            return float(pinned)
        except ValueError:
            return None
    if not _BOOT_TIME:
        import subprocess
        try:
            out = subprocess.run(["sysctl", "-n", "kern.boottime"], capture_output=True, text=True,
                                 timeout=5).stdout
        except (OSError, subprocess.TimeoutExpired):
            out = ""
        m = re.search(r"sec\s*=\s*(\d+)", out)
        _BOOT_TIME.append(float(m.group(1)) if m else None)
    return _BOOT_TIME[0]


def _load_hosts() -> list:
    data = _read_json(guard_dir() / RUN_HOST_FILE) or {}
    rows = data.get("hosts")
    return [r for r in rows if isinstance(r, dict)] if isinstance(rows, list) else []


def record_run_host(session_dir, run_id, pid, started: float | None, now: float, transcript: str | None = None,
                    tool_use_id: str | None = None) -> None:
    """The gate let a Workflow call through from Claude Code process pid (None: it found none): the run it
    starts or resumes (run_id None: a new launch, bound to its run like a batch) runs in that process. A
    row with pid None still matters: it retires the previous incarnation's host (verify r1, C3)."""
    try:
        rows = [r for r in _load_hosts()
                if isinstance(r.get("at"), (int, float)) and now - float(r["at"]) < 7 * 86400][-1000:]
        rows.append({"session_dir": str(session_dir), "run_id": run_id,
                     "pid": int(pid) if pid is not None else None, "started": started, "at": now,
                     "transcript": transcript, "tool_use_id": tool_use_id})
        _write_json_atomic(guard_dir() / RUN_HOST_FILE, {"hosts": rows})
    except (OSError, TypeError, ValueError):
        pass


def host_process_state(pid, started) -> str:
    """'alive' or 'dead' for a recorded host: gone, now another program (a reused pid: not a Claude Code
    process, or another start time) is dead; a pid that lives but that ps cannot describe stays alive -
    a live host must never be judged gone, that would start a second copy of its run (verify r1, C2)."""
    if not pid_alive(pid):
        return "dead"
    info = process_info(pid)
    if info is None:
        return "alive"
    st, name = info
    if name not in SESSION_PROCESS_NAMES:
        return "dead"
    if isinstance(started, (int, float)) and abs(st - float(started)) > HOST_START_TOLERANCE_SECONDS:
        return "dead"
    return "alive"


def run_host(session_dir, run_id: str, last_activity: float, cfg: dict, hosts: list | None = None) -> tuple:
    """(state, host pid): state 'dead' (it last wrote before the machine booted, or its host is gone),
    'alive' (its host process runs) or 'unknown' (no host known: sentinel_stale_run_seconds decides)."""
    boot = boot_time()
    if boot is not None and last_activity < boot:
        return "dead", None
    rows = [r for r in (hosts if hosts is not None else _load_hosts()) if not _never_started(r, run_id, last_activity)]
    row = _bound_row(rows, session_dir, run_id, cfg)
    if row is None or row.get("pid") is None:
        return "unknown", None
    return host_process_state(row.get("pid"), row.get("started")), row.get("pid")


def _never_started(row: dict, run_id: str, last_activity: float) -> bool:
    """A row naming the run that is newer than the run's last activity, for a Workflow call that did not
    launch: a resume the gate let through whose call failed must not hand the dead run to the caller's
    process (verify r1, C1) - but a resume that launched and has not written yet keeps its host (verify r2,
    D1). The call's own result decides; with no call recorded, or no result, the row's silence does."""
    at = row.get("at")
    if row.get("run_id") != run_id or not isinstance(at, (int, float)) or float(at) <= last_activity + 1.0:
        return False
    if row.get("transcript") and row.get("tool_use_id"):
        import transcripts
        return transcripts.tool_result_status(row["transcript"], row["tool_use_id"]) != "ok"
    return True


def resumed_at(session_dir, run_id: str, last_activity: float) -> float:
    """When the gate last let a resume of run_id through that launched (a row naming the run, not
    _never_started), else 0: the start of the run's current incarnation even when the previous one's host
    died without writing a record (2026-10-29: its agents still counted in flight and froze the resume)."""
    times = [float(r["at"]) for r in _load_hosts()
             if r.get("session_dir") == str(session_dir) and r.get("run_id") == run_id
             and isinstance(r.get("at"), (int, float)) and not _never_started(r, run_id, last_activity)]
    return max(times, default=0.0)


def run_host_state(session_dir, run_id: str, last_activity: float, cfg: dict, hosts: list | None = None) -> str:
    return run_host(session_dir, run_id, last_activity, cfg, hosts)[0]


# --- runs that may still be running (verification round 2, refute F3) ------------------------
# The gate's liveness heuristic (live_workflow_runs: written within workflow_live_window_seconds)
# calls a run that went quiet "not live" - but an agent inside one long tool call writes nothing until
# the call returns. A run with no end (no terminal record at least as fresh as its activity, no finish
# marker) that wrote within sentinel_stale_run_seconds may still be running: its resume would start a
# second copy of it. The sentinel calls such a run ended only after that window AND with a limit event
# in it or a pause episode in effect (run_sentinel.Sentinel.stale_end).

def unended_runs(session_dir, cfg: dict, now: float) -> list:
    """[{"run_id", "last_activity", "last_call"}] of the session's runs with no end that may still be
    running, latest first (live ones included): those whose host process is alive however quiet, and
    those with no recorded host that wrote within sentinel_stale_run_seconds - never one that last wrote
    before the machine booted or whose host process is gone (run_host_state)."""
    if not session_dir:
        return []
    sdir = Path(str(session_dir))
    window = never_idle.number(cfg, "sentinel_stale_run_seconds")
    try:
        dirs = [d for d in (sdir / "subagents" / "workflows").iterdir() if d.is_dir()]
    except OSError:
        return []
    hosts = [h for h in _load_hosts() if h.get("session_dir") == str(sdir)]
    out = []
    for d in dirs:
        last = _last_activity(d)
        hosted = any(h.get("run_id") in (d.name, None) for h in hosts)
        if now - last > window and not hosted:
            continue                          # cheapest test first: every session's runs are read (runs_in_flight)
        state, host_pid = run_host(sdir, d.name, last, cfg, hosts)
        if state == "dead" or (now - last > window and state != "alive"):
            continue
        if run_record_status(sdir, d.name) in RUN_FINISHED_STATUSES \
                and run_record_mtime(sdir, d.name) >= last - RUN_RECORD_TOLERANCE_SECONDS:
            continue
        if _journal_summary(d)["finished"]:
            continue
        import transcripts
        out.append({"run_id": d.name, "last_activity": last, "last_call": transcripts.open_tool_call(d),
                    "host": state, "host_pid": host_pid})
    out.sort(key=lambda r: r["last_activity"], reverse=True)
    return out


def unended_text(run: dict, cfg: dict) -> str:
    """How a run with no end looks: its last write and, when an agent's last entry is a tool call, that call."""
    seen = time.strftime("%H:%M:%S", time.localtime(float(run["last_activity"])))
    call = run.get("last_call")
    return (f"it has no end record and last wrote at {seen}"
            + (f"; agent {call['agent']}'s last entry is a {call['tool']} call made at "
               f"{time.strftime('%H:%M:%S', time.localtime(call['at']))} - it may still be in that call"
               if call else "")
            + (f"; the Claude Code process {run['host_pid']} it runs in is alive" if run.get("host") == "alive" else ""))


# --- a run's batch: what the gate let it start with (verification round 2, tests F1) ------------
# A Workflow call the gate allows with a batch - room for one batch in the weekly band, or the call's
# own args.batch - runs at most that many agents at once until the run ends (the gate refuses its
# agents beyond it, as beyond max_agents_in_flight). A resume names its run; a new launch is bound to
# the session's first run whose agents start after the call.

RUN_BATCH_FILE = "run_batches.json"


def _load_batches() -> list:
    data = _read_json(guard_dir() / RUN_BATCH_FILE) or {}
    rows = data.get("batches")
    return [r for r in rows if isinstance(r, dict)] if isinstance(rows, list) else []


def record_run_batch(session_dir, run_id, batch: int, now: float) -> None:
    try:
        rows = [r for r in _load_batches()
                if isinstance(r.get("at"), (int, float)) and now - float(r["at"]) < 7 * 86400][-200:]
        rows.append({"session_dir": str(session_dir), "run_id": run_id, "batch": int(batch), "at": now})
        _write_json_atomic(guard_dir() / RUN_BATCH_FILE, {"batches": rows})
    except OSError:
        pass


def run_batch(session_dir, run_id: str, cfg: dict) -> int | None:
    """The batch the gate let this run's current incarnation start with, or None."""
    best = _bound_row(_load_batches(), session_dir, run_id, cfg)
    return int(best["batch"]) if best and int(best.get("batch") or 0) >= 1 else None


def _bound_row(rows: list, session_dir, run_id: str, cfg: dict) -> dict | None:
    """The latest of the gate's per-call rows (a batch, a host) that belongs to this run's current
    incarnation: one naming the run, or a new launch's row (run_id None) whose agents started within
    workflow_claim_seconds after it."""
    import transcripts
    since = transcripts.incarnation_start(session_dir, run_id)
    rdir = transcripts.run_dir(session_dir, run_id)
    starts = []
    try:
        for p in rdir.glob("agent-*.jsonl"):
            t = transcript_started_at(p)
            if isinstance(t, (int, float)) and t >= since - 1.0:
                starts.append(float(t))
    except OSError:
        pass
    first = min(starts) if starts else None
    claim_window = never_idle.number(cfg, "workflow_claim_seconds")
    best = None
    for r in rows:
        at = r.get("at")
        if r.get("session_dir") != str(session_dir) or not isinstance(at, (int, float)) or at < since - 1.0:
            continue
        mine = r.get("run_id") == run_id
        launched = (r.get("run_id") is None and first is not None and since == 0.0
                    and at - 1.0 <= first <= at + claim_window)
        if (mine or launched) and (best is None or at > best["at"]):
            best = r
    return best


# --- run freeze: a limit pauses a phase, never thins it -------------------------------------

def load_freezes() -> dict:
    data = _read_json(guard_dir() / FREEZE_FILE) or {}
    return {k: v for k, v in data.items() if isinstance(v, dict)}


def freeze_run(run_id: str, at: float, reason: str) -> None:
    if not _RUN_ID_RE.fullmatch(str(run_id)):
        return
    data = load_freezes()
    if run_id in data and float(data[run_id].get("at", 0.0)) <= at:
        return
    data[run_id] = {"at": at, "reason": reason, "recorded_at": time.time()}
    try:
        _write_json_atomic(guard_dir() / FREEZE_FILE, data)
    except OSError:
        pass


# --- the never-idle decision log ------------------------------------------------------------

def log_decision(decision: str, tool: str, session_id: object, cfg: dict, detail: str = "") -> None:
    """One line per never-idle decision in <guard dir>/never_idle.log. Bounded; never raises."""
    try:
        d = guard_dir()
        d.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y-%m-%dT%H:%M:%S")
        import transcripts
        line = transcripts.scrub(f"{stamp} decision={decision} tool={tool or '-'} session={session_id or '-'} "
                                 f"{detail}".rstrip().replace("\n", " ")) + "\n"
        path = d / NEVER_IDLE_LOG_FILE
        with open(path, "a") as f:
            f.write(line)
        if path.stat().st_size > never_idle.number(cfg, "never_idle_log_max_bytes"):
            keep = int(never_idle.number(cfg, "never_idle_log_keep_lines"))
            lines = path.read_text().splitlines()[-keep:]
            path.write_text("\n".join(lines) + "\n")
    except Exception:  # noqa: BLE001 - diagnostics never block the gate
        pass
