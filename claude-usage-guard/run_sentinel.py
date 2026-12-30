#!/usr/bin/env python3
"""claude-usage-guard: the run sentinel - the wake-up a session cannot forget.

A zero-token background process the session starts with the Bash tool
(run_in_background: true) BEFORE it launches or resumes a workflow - the gate refuses a
Workflow call without one. Its EXIT gives the idle session a turn: the only thing that
reliably does (forensics 2026-10-11 section 12). So it exits only when

  * there is something to do: a run of the session ended (failed/killed/vanished, or
    completed without a usable parent turn after it - a turn that died on a limit does not
    count), the gate refused the session for lack of room (sentinels/<sid>.denied.json),
    the session's own last turn died on a usage limit (its transcript's last assistant entry
    is the limit error), or it was armed with --paused / --resume <run id>;
  * no run of the session is still in flight (the run's own end will be the event), and the
    session is quiet (its transcript unwritten for sentinel_quiet_seconds: a session that is
    writing is awake - e.g. the very turn that armed this sentinel and is about to resume);
  * and the ACTIVE account has room for at least ONE of those things - each judged on its
    own: a run on the parent's model plus the run's UNFINISHED work (the models of the agents
    a resume runs again, not every pin of its script), anything else on the parent's model -
    scopes.verdict(), the very predicate the gate applies to the resume. Room only on
    another account: it asks guard_switch for the switch, waits until it lands plus the
    credential pickup margin (for a resume also onto an account whose scarce weekly sits
    between the launch floor and the workflow line when none has more). No room anywhere: it
    waits (every --poll seconds, heartbeat on), so the first reset of any account wakes it;
  * and one probe (a single cheap call on the account the parent's turn will use) confirms
    the room.

Then it prints a report - what ended and why (from the transcripts, never the CLI's
headline), the room per account per scope, and the exact next calls - and exits 0. The
parent sees only `Background command "<description>" completed`; the description tells it
to Read the output file, which is this report.

It never calls a tool, never resumes anything itself, never reads credentials, never
shells out to `cswap list`/`status` (it reads cswap's files), never runs more than one
probe per backoff, and exits 3 ("orphaned") when its session's process is gone.

Usage: run_sentinel.py --session <id> --session-dir <dir> [--resume <run id>]... [--paused] [--poll N]

Python 3.9: the hook and the Bash tool run /usr/bin/python3 3.9.6.
"""
from __future__ import annotations

import contextlib
import io
import os
import signal
import subprocess
import sys
import threading
import time
import traceback
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import cswap_accounts  # noqa: E402
import guard_switch  # noqa: E402
import never_idle  # noqa: E402
import scopes  # noqa: E402
import sentinels  # noqa: E402
import transcripts  # noqa: E402
import usage_probe  # noqa: E402
from guard_common import (  # noqa: E402
    RUN_FINISHED_STATUSES,
    _last_activity,
    _script_for_run,
    guard_dir,
    live_workflow_runs,
    load_config,
    load_state,
    run_record_mtime,
    run_record_status,
)

EXIT_WOKE = 0
EXIT_USAGE = 2
EXIT_ORPHANED = 3
# the Claude Code process lookup is shared with the gate, which records each run's host (sentinels.py)
from sentinels import SESSION_PROCESS_NAMES, find_session_process  # noqa: E402,F401
from sentinels import ps_output as _ps  # noqa: E402


def is_sentinel_process(pid) -> bool:
    return "run_sentinel.py" in _ps(["-o", "command=", "-p", str(pid)])


class Want:
    def __init__(self, kind: str, runs=(), why: str = "", models=(), armed_at: float | None = None,
                 launch: str | None = None):
        self.kind = kind            # "workflow" (runs to resume or a script to launch: the launch floor) | "call"
        self.runs = set(runs)
        self.why = why
        self.models = [str(m) for m in models or ()]   # models the refused call ran on, beyond the parent's
        # set for a want the arm itself carried (--resume / --launch / --paused): the turn that armed the
        # sentinel acts on it first (resumes the run), so it is judged only sentinel_arm_hold_seconds later
        self.armed_at = armed_at
        # --launch: a NEW workflow queued for the first room (2026-11-01: a --paused arm was cleared by the
        # session's own next call and nothing woke it at the reset). The session's work does not end it;
        # a run of the session started after the arm does (scan_runs).
        self.launch = launch


class Judged:
    """One reason to wake, judged on its own (verify round 1, F1: the union of every wanted run's
    models kept an Opus build waiting for Fable room)."""

    def __init__(self, want: Want, models, verdict, blocked_by: str = ""):
        self.want = want
        self.models = models
        self.verdict = verdict          # scopes.Verdict, or None when one run at a time holds it
        self.blocked_by = blocked_by

    @property
    def ready(self) -> bool:
        return self.verdict is not None and self.verdict.ok and self.verdict.how != "switch"


class Sentinel:
    def __init__(self, session_id: str, session_dir: str, resume: list, paused: bool, poll: float | None,
                 backstop: bool = False, launch=()):
        self.sid = session_id
        # "backstop": armed once, it outlives the sentinel's wake-ups and wakes the session once more
        # when a wake-up turn died or never came (verify round 1, F5)
        self.role = "backstop" if backstop else "sentinel"
        self.woke_at = None                 # backstop: the sentinel's wake-up it is backing up
        self.session_dir = str(Path(session_dir))
        self.cfg = load_config()
        self.poll = float(poll) if poll else never_idle.number(self.cfg, "sentinel_poll_seconds")
        self.started_at = time.time()
        self.transcript = transcripts.parent_transcript(self.session_dir)
        self.session_pid = find_session_process()
        self.wants = {}
        for rid in resume:
            self.wants[f"resume:{rid}"] = Want("workflow", [rid], f"armed to wait until run {rid} can be resumed",
                                               armed_at=self.started_at)
        for path in launch:
            self.add_launch(path, "armed", self.started_at)
        if paused:
            self.wants["paused"] = Want("call", (), "armed while the session was paused", armed_at=self.started_at)
        self.runs_at_arm = set(self.run_ids())   # a run not in it started after the arm: it ends every --launch
        self.runs = {}              # run id -> {"live": bool, "seen_live": bool, "mtime": float}
        self.ended = {}             # run id -> description of how it ended
        self.unseen = {}            # run id -> record mtime: completed, but the parent's turn died or never came
        self.last_denial_at = self.started_at
        self.denied_at = None               # the refusal behind wants["denied"]
        self.parent_death_at = self.started_at
        self.requests_seen = len(sentinels.read_requests(self.sid))
        self.last_probe_at = 0.0
        self.probe_failures = []            # times of the probes that failed in a row (unread_probe_header)
        self.switch_to = None
        self.switch_requested_at = 0.0
        self.landed_at = None
        self.state = "watching"
        self.waiting_since = None           # since when it has had a reason to wake but no room
        self.note = ""
        self.lock = threading.RLock()       # the SIGTERM handler may interrupt a write
        self.stop = threading.Event()

    def add_launch(self, path: str, how: str, at: float) -> None:
        self.wants[f"launch:{path}"] = Want("workflow", (), f"{how} to launch workflow {path} at the first room",
                                            armed_at=at, launch=path)

    def run_ids(self) -> list:
        try:
            return sorted(p.name for p in (Path(self.session_dir) / "subagents" / "workflows").iterdir() if p.is_dir())
        except OSError:
            return []

    # --- registry ------------------------------------------------------------------------
    def log(self, msg: str) -> None:
        try:
            path = guard_dir() / sentinels.SENTINEL_LOG_FILE
            with open(path, "a") as f:
                f.write(transcripts.scrub(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {self.role} {os.getpid()} "
                                          f"session {self.sid}: {msg}") + "\n")
            if path.stat().st_size > 4 * 1024 * 1024:
                path.write_text("\n".join(path.read_text().splitlines()[-20000:]) + "\n")
        except OSError:
            pass

    def write_entry(self, state: str | None = None, **extra) -> None:
        with self.lock:
            if state:
                if state in ("waiting", "switching", "probing") and self.waiting_since is None:
                    self.waiting_since = time.time()
                elif state == "watching":
                    self.waiting_since = None
                self.state = state
            entry = {"pid": os.getpid(), "session_id": self.sid, "session_dir": self.session_dir, "role": self.role,
                     "transcript": str(self.transcript), "started_at": self.started_at, "heartbeat_at": time.time(),
                     "state": self.state, "note": self.note, "poll": self.poll, "session_pid": self.session_pid,
                     "wants": [w.why for w in self.wants.values()], "ended": self.ended,
                     "waiting_since": self.waiting_since}
            entry.update(extra)
            sentinels.save_entry(entry)

    def heartbeat(self) -> None:
        while not self.stop.wait(max(1.0, min(self.poll, 30.0))):
            try:
                self.write_entry()
            except Exception:  # noqa: BLE001 - the main loop reports errors
                pass

    def register(self) -> bool:
        """False when another live sentinel holds this session (our request is handed over)."""
        now = time.time()
        old = sentinels.load_entry(self.sid, self.role)
        if old and old.get("pid") != os.getpid() and old.get("state") in sentinels.LIVE_STATES \
                and sentinels.pid_alive(old.get("pid")):
            if sentinels.entry_alive(old, self.cfg, now) and self.role == "backstop":
                print(f"usage-guard backstop: already armed for this session (pid {old.get('pid')}, state "
                      f"{old.get('state')}). Nothing to do now.")
                return False
            if sentinels.entry_alive(old, self.cfg, now):
                req = {"at": now, "resume": sorted(rid for k, w in self.wants.items() if k.startswith("resume:")
                                                   for rid in w.runs),
                       "launch": sorted(w.launch for w in self.wants.values() if w.launch),
                       "paused": "paused" in self.wants, "from_pid": os.getpid()}
                sentinels.append_request(self.sid, req)
                print(f"usage-guard sentinel: already armed for this session (pid {old.get('pid')}, state "
                      f"{old.get('state')}); this arm's request (resume {req['resume'] or 'none'}, launch "
                      f"{req['launch'] or 'none'}, paused {req['paused']}) was handed to it. Nothing to do now: it "
                      "wakes this session when needed.")
                return False
            if is_sentinel_process(old.get("pid")):
                gone = old.get("session_pid") is not None and not sentinels.pid_alive(old.get("session_pid"))
                why = (f"its session process {old.get('session_pid')} is gone" if gone else
                       f"heartbeat {now - float(old.get('heartbeat_at') or 0):.0f} s old")
                try:
                    os.kill(int(old["pid"]), signal.SIGTERM)
                except OSError:
                    pass
                # Write only once it is gone: its SIGTERM handler (or a heartbeat in flight)
                # must not overwrite the entry that names this sentinel.
                deadline = time.time() + 3.0
                while sentinels.pid_alive(old.get("pid")) and time.time() < deadline:
                    time.sleep(0.1)
                self.write_entry("watching", replaced=old.get("pid"))
                self.log(f"replaced sentinel pid {old.get('pid')} ({why})")
        self.write_entry("watching")
        if "paused" in self.wants and self.role == "sentinel":
            sentinels.write_paused(self.sid, self.wants["paused"].armed_at)
        self.log(f"armed (poll {self.poll:.0f} s, session process {self.session_pid or 'unknown'}, wants: "
                 f"{'; '.join(w.why for w in self.wants.values()) or 'none yet'})")
        return True

    # --- the backstop -----------------------------------------------------------------------
    def scan_primary(self, now: float) -> None:
        """Backstop: the session's sentinel woke it (exited, or crashed - its exit gave a turn too)
        and the session has had no usable turn since: that turn died, or none came within
        backstop_grace_seconds. A live sentinel again (re-armed), or a usable turn, settles it."""
        e = sentinels.load_entry(self.sid)
        alive = sentinels.entry_alive(e, self.cfg, now)
        at = None
        if e and not alive:
            if e.get("state") == "exited":
                at = e.get("exited_at")
            elif e.get("state") in sentinels.LIVE_STATES or str(e.get("note") or "").startswith("crashed"):
                at = e.get("heartbeat_at")          # killed or crashed: its process ended about then
        fate = transcripts.turn_after(self.transcript, float(at)) if isinstance(at, (int, float)) else "usable"
        if fate == "usable" or (fate is None and now - float(at) < never_idle.number(self.cfg, "backstop_grace_seconds")):
            if "backstop" in self.wants:
                self.log("the session is fine again (a live sentinel, or a usable turn after the wake-up)")
                del self.wants["backstop"]
                self.woke_at = None
            return
        if "backstop" not in self.wants:
            when = time.strftime("%H:%M:%S", time.localtime(float(at)))
            self.woke_at = float(at)
            self.wants["backstop"] = Want("call", (), (
                f"the sentinel woke this session at {when} and the session's turn died"
                + (f" ({transcripts.limit_reason(self.transcript, self.cfg, 65536)})"
                   if transcripts.limit_reason(self.transcript, self.cfg, 65536) else "")
                if fate == "died" else
                f"the sentinel woke this session at {when} and no turn came within "
                f"{never_idle.number(self.cfg, 'backstop_grace_seconds'):.0f} s"))
            self.log(self.wants["backstop"].why)

    def orphaned(self) -> bool:
        if self.session_pid:
            return not sentinels.pid_alive(self.session_pid)
        return os.getppid() == 1

    # --- reasons to wake ------------------------------------------------------------------
    def collect_requests(self) -> None:
        reqs = sentinels.read_requests(self.sid)
        for req in reqs[self.requests_seen:]:
            at = float(req["at"]) if isinstance(req.get("at"), (int, float)) else time.time()
            for rid in req.get("resume") or []:
                self.wants[f"resume:{rid}"] = Want("workflow", [rid], f"a second arm asked to wait for run {rid}",
                                                   armed_at=at)
            for path in req.get("launch") or []:
                self.add_launch(path, "a second arm asked", at)
            if req.get("paused"):
                self.wants["paused"] = Want("call", (), "a second arm said the session is paused", armed_at=at)
                sentinels.write_paused(self.sid, at)
        self.requests_seen = len(reqs)

    def scan_paused(self) -> None:
        """The --paused want ends when the gate has let a call of the session's parent through after the
        arm (sentinels.paused_cleared_at): the session works again, so its old pause is no reason to wake
        it - as with a room refusal (verify round 3, refute F4: once the owner continued on a model with
        room, the session was woken for a pause that was over)."""
        w = self.wants.get("paused")
        if w is None or w.armed_at is None:
            return
        cleared = sentinels.paused_cleared_at(self.sid, w.armed_at)
        if cleared is not None:
            del self.wants["paused"]
            self.log(f"the gate let a call of this session through at {time.strftime('%H:%M:%S', time.localtime(cleared))}, "
                     "after its --paused arm: it works again; no wake for that pause")

    def scan_runs(self, now: float) -> None:
        run_ids = self.run_ids()
        new = [rid for rid in run_ids if rid not in self.runs_at_arm]
        if new:
            # the session started a run after the arm: the queued launch happened (one run at a time: or
            # another run took the slot - either way the session is awake and the run's end is the event)
            for key in [k for k, w in self.wants.items() if w.launch]:
                self.log(f"run {new[0]} of this session started after the arm; dropping: {self.wants[key].why}")
                del self.wants[key]
            self.runs_at_arm.update(new)
        live ={r["run_id"] for r in live_workflow_runs(Path(self.session_dir), self.cfg, now)}
        for rid in run_ids:
            prev = self.runs.get(rid, {"seen_live": False, "mtime": 0.0})
            status = run_record_status(Path(self.session_dir), rid)
            mtime = run_record_mtime(Path(self.session_dir), rid)
            is_live = rid in live
            if is_live:
                # It runs (again, e.g. resumed meanwhile): its end is the next event, so every
                # reason tied to an earlier end of it - or to resuming it - goes.
                for key in [k for k, w in self.wants.items() if rid in w.runs]:
                    self.log(f"run {rid} is running again; dropping: {self.wants[key].why}")
                    del self.wants[key]
                self.ended.pop(rid, None)
                self.unseen.pop(rid, None)
            ended = None
            if not is_live and status in RUN_FINISHED_STATUSES and mtime > self.started_at and mtime > prev["mtime"]:
                ended = status
            elif not is_live and prev["seen_live"] and not (status in RUN_FINISHED_STATUSES and mtime > self.started_at) \
                    and self.stale_end(rid, now):
                ended = "stale"
            seen_mtime = max(prev["mtime"], mtime)
            if ended and not self.on_run_ended(rid, ended, mtime, now):
                seen_mtime = prev["mtime"]                  # undecided: look at this end again next poll
            self.runs[rid] = {"seen_live": (prev["seen_live"] or is_live) and ended != "stale",
                              "mtime": seen_mtime, "live": is_live}
        self.recheck_unseen()

    def stale_end(self, rid: str, now: float) -> bool:
        """A run seen live that went quiet with no record has ENDED (crashed or killed) only when it has
        written nothing for sentinel_stale_run_seconds AND a limit event happened in it (an agent of its
        current incarnation died on a usage limit) or a pause episode explains its silence: one of a
        window that binds the run's unfinished work, started by its last write (its agents were refused
        at the line). Otherwise it may still be running: an agent inside one long tool call writes
        nothing until the call returns (verify round 2, refute F3: a quiet run was declared ended after
        the gate's 30-min liveness window and the session told to resume it; verify round 3, refute F3:
        any window's episode, a Fable-weekly one for an Opus run, ended it). A run whose host is known (owner,
        2026-10-28) needs neither: it has ended as soon as that Claude Code process is gone or the machine
        booted after its last write, and never while that process lives (sentinels.run_host)."""
        if any(r["run_id"] == rid for r in sentinels.unended_runs(self.session_dir, self.cfg, now)):
            return False                                   # its host lives, or (unknown host) it wrote recently
        last = _last_activity(transcripts.run_dir(self.session_dir, rid))
        if sentinels.run_host_state(self.session_dir, rid, last, self.cfg) == "dead":
            return True
        since = transcripts.incarnation_start(self.session_dir, rid)
        if transcripts.run_limit_death(self.session_dir, rid, since) is not None:
            return True
        try:
            last = _last_activity(transcripts.run_dir(self.session_dir, rid))
            models = sorted(transcripts.resume_models(self.session_dir, rid)
                            or transcripts.run_models(self.session_dir, rid)) or None
            return any(scopes.applies(name, models) and float(ep["started_at"]) <= last
                       and not (isinstance(ep.get("resets_at"), (int, float)) and now >= float(ep["resets_at"]))
                       for name, ep in scopes.load_episodes().items())
        except Exception:  # noqa: BLE001 - no episode readable: no evidence
            return False

    def on_run_ended(self, rid: str, status: str, mtime: float, now: float) -> bool:
        """Record why the end of run rid wakes the session. False = not decided yet: a completed
        run whose parent turn on the Workflow notification has written nothing so far."""
        when = time.strftime("%H:%M:%S", time.localtime(mtime)) if mtime else "?"
        if status == "completed":
            fate = transcripts.turn_after(self.transcript, mtime)
            if fate == "usable":
                self.log(f"run {rid} completed at {when} and the session had a usable turn after it; no wake needed")
                return True
            if fate is None and now - mtime < never_idle.number(self.cfg, "sentinel_completed_grace_seconds"):
                return False
            self.unseen[rid] = mtime
        last = _last_activity(transcripts.run_dir(self.session_dir, rid))
        how = {"stale": f"stopped writing without a record after a limit event (crashed or killed?) - its last write "
                        f"was at {time.strftime('%H:%M:%S', time.localtime(last))}, "
                        f"{never_idle.number(self.cfg, 'sentinel_stale_run_seconds') / 60:.0f}+ min ago",
               "completed": f"completed at {when}, but the session got no usable turn after it (its turn died or "
                            "never came)"}.get(status, f"{status} at {when}")
        self.ended[rid] = how
        self.wants[f"run:{rid}"] = Want("workflow", [rid], f"run {rid} {how}")
        self.log(f"run {rid} {how}")
        self.note_deaths(transcripts.run_allowance_deaths(self.session_dir, rid,
                                                          skip_ids=set(scopes.load_noted_deaths())))
        return True

    def note_deaths(self, deaths: list) -> None:
        """Agents (or the parent) that died on a model's weekly allowance: that allowance of the
        account they ran on counts as used up until cswap reads it again (verify round 1, refute F2:
        with cswap auto down, an old reading woke the session into the same wall). Each death once,
        on the account that made the call (verify round 2, refute F4)."""
        if deaths and scopes.note_allowance_deaths(deaths, self.cfg):
            self.log("recorded a death on a model's weekly allowance: " + "; ".join(
                f"{d.get('model') or '?'} at {time.strftime('%H:%M:%S', time.localtime(d['at']))}"
                for d in deaths if isinstance(d.get("at"), (int, float))))

    def recheck_unseen(self) -> None:
        """A completed run judged unseen (its parent turn died or never came) has been seen
        after all once a working turn follows (someone typed): that reason goes."""
        for rid, mtime in list(self.unseen.items()):
            if transcripts.turn_after(self.transcript, mtime) == "usable":
                self.wants.pop(f"run:{rid}", None)
                self.ended.pop(rid, None)
                del self.unseen[rid]
                self.log(f"run {rid}: the session has had a working turn since it completed; no wake needed")

    def scan_parent(self) -> None:
        """The session's own turn died on a usage limit after this sentinel started (the last
        assistant entry of its transcript is a limit error - e.g. the guard's reading still
        showed room): a limit event like a run's death, so wake the session when there is room.
        A working turn after it (someone typed) cancels that."""
        entries = transcripts.read_tail(self.transcript, 65536)
        last = next((e for e in reversed(entries) if e.get("type") == "assistant"), None)
        if last is None:
            return
        t = transcripts.entry_time(last) or 0.0
        if transcripts.is_limit_error(last) and t > self.started_at and t > self.parent_death_at:
            self.parent_death_at = t
            reason = transcripts.limit_reason(self.transcript, self.cfg, 65536) or "a usage limit"
            self.wants["parent-died"] = Want("call", (), f"this session's last turn died at "
                                                         f"{time.strftime('%H:%M:%S', time.localtime(t))} on {reason}")
            self.log(self.wants["parent-died"].why)
            death = transcripts.allowance_death(self.transcript)
            self.note_deaths([death] if death else [])
        elif "parent-died" in self.wants and not last.get("isApiErrorMessage") and t > self.parent_death_at:
            del self.wants["parent-died"]
            self.log("the session has a working turn again; its dead turn needs no wake-up")

    def scan_denial(self) -> None:
        """The gate refused the session's parent (sentinels/<id>.denied.json, newer than this
        sentinel): wake it when that work can proceed - unless the gate has since let a call of the
        parent through (cleared_at: it works again; verify round 1, refute F4)."""
        marker = sentinels.load_denial(self.sid)
        if not marker:
            return
        at, cleared = marker.get("at"), marker.get("cleared_at")
        settled = isinstance(cleared, (int, float)) and isinstance(at, (int, float)) and cleared >= at
        if isinstance(at, (int, float)) and at > self.last_denial_at:
            self.last_denial_at = float(at)
            if settled:
                return
            rid = marker.get("resume_run")
            kind = "workflow" if rid or marker.get("tool") == "Workflow" else "call"
            models = marker.get("models") if isinstance(marker.get("models"), list) else ()
            self.wants["denied"] = Want(kind, [rid] if rid else (),
                                        f"the guard refused this session at {time.strftime('%H:%M:%S', time.localtime(at))} "
                                        f"({marker.get('decision')}, {marker.get('tool')}"
                                        + (f", resume of {rid}" if rid else "") + ")", models)
            self.denied_at = float(at)
            self.log(self.wants["denied"].why)
        elif settled and "denied" in self.wants and self.denied_at is not None and at == self.denied_at:
            del self.wants["denied"]
            self.log(f"the gate let a call of this session through at "
                     f"{time.strftime('%H:%M:%S', time.localtime(cleared))}, after its refusal: it works again; no wake "
                     "for that refusal")

    # --- room ------------------------------------------------------------------------------
    def want_models(self, w: Want, parent: str | None):
        """The models a want's work runs on: the parent's (the wake-up turn runs on it), the models
        the refused call ran on, and for a run its UNFINISHED work (transcripts.resume_models: the
        agents a resume runs again - not every pin of its script). None when the parent's model is
        unknown (then every model allowance must have room)."""
        if parent is None:
            return None
        models = {parent} | set(w.models)
        for rid in w.runs:
            models |= transcripts.resume_models(self.session_dir, rid)
        if w.launch:
            # as the gate judges a fresh Workflow call (scopes.caller_models): the parent's model and every pin
            try:
                models |= transcripts.script_models(Path(w.launch).read_text())
            except OSError:
                pass
        return sorted(models)

    def held(self, w: Want, now: float) -> bool:
        hold = never_idle.number(self.cfg, "sentinel_arm_hold_seconds")
        return w.armed_at is not None and now - w.armed_at < hold

    def judge(self, now: float, room, windows: list, switching: bool) -> list:
        """Every reason to wake, each on its own (verify round 1, F1): a run that can resume is not
        held back by another that cannot. The gate's own predicate (scopes.verdict), with the
        relaxed switch targets for a resume (the switch lands before the session wakes)."""
        parent = transcripts.last_model(self.transcript)
        others = None
        out = []
        for w in self.wants.values():
            if self.held(w, now):
                continue
            models = self.want_models(w, parent)
            if w.kind == "workflow" and never_idle.setting(self.cfg, "one_run_at_a_time"):
                if others is None:
                    others = sentinels.runs_in_flight(self.cfg, now, exclude_session=self.sid)
                limit = sentinels.max_runs(self.cfg)
                if len(others) >= limit:
                    o = others[0]
                    how = "may still be running" if o.get("quiet") else "is in flight"
                    rule = "(one run at a time)" if limit <= 1 else f"(at most {limit} runs at a time)"
                    out.append(Judged(w, models, None, f"run {o['run_id']} of session {o['session_id']} {how} "
                                                       + rule))
                    continue
            v = scopes.verdict(w.kind, windows, room, models, self.cfg, False, now, switching=switching,
                               relaxed_targets=True)
            out.append(Judged(w, models, v))
        return out

    @staticmethod
    def wait_reason(j: Judged) -> str:
        if j.verdict is None:
            return j.blocked_by
        v = j.verdict
        if v.how == "cswap" and not v.ok:
            return (f"account {v.standby.number} has room; at the hard ceiling the work waits for cswap to switch to it "
                    "(guard switching is off or held after a fight)")
        if v.how == "switch":
            return f"room on account {v.standby.number}: switching there first"
        free = v.first_free
        return ("no account has room for " + scopes.models_label(j.models)
                + (f"; the first frees at {time.strftime('%a %H:%M', time.localtime(free['at']))} "
                   f"(account {free['account']})" if free else ""))

    def session_active(self, now: float) -> float | None:
        """Seconds since the session's transcript was written, when that is within
        sentinel_quiet_seconds: a session that is writing is awake (e.g. the turn that armed this
        sentinel and is about to resume a run) - a wake-up would only queue behind it."""
        quiet = never_idle.number(self.cfg, "sentinel_quiet_seconds")
        try:
            age = now - self.transcript.stat().st_mtime
        except OSError:
            return None
        return age if quiet > 0 and 0 <= age < quiet else None

    def try_wake(self, now: float):
        """A report when the session should wake now, else the state to wait in."""
        live = live_workflow_runs(Path(self.session_dir), self.cfg, now)
        if live:
            self.note = f"run {live[0]['run_id']} of this session is still in flight; its end is the event"
            return "watching"
        quiet = sentinels.unended_runs(self.session_dir, self.cfg, now)
        if quiet:
            # no end yet and written within sentinel_stale_run_seconds: it may still be running (an agent
            # inside a long tool call); its end - or stale_end - is the event (verify round 2, refute F3)
            self.note = (f"run {quiet[0]['run_id']} of this session may still be running ("
                         + sentinels.unended_text(quiet[0], self.cfg) + "); its end is the event")
            return "watching"
        claimed =[c for c in sentinels.pending_claims(self.cfg, now) if c.get("session_id") == self.sid]
        if claimed:
            # the gate allowed a Workflow call of this session and its run has not written yet: it is
            # starting, and its end will be the event (sentinels.claim_workflow)
            self.note = (f"a Workflow call of this session ({claimed[0].get('resume_run') or 'a new run'}) was allowed "
                         f"at {time.strftime('%H:%M:%S', time.localtime(float(claimed[0]['at'])))}; its run is starting")
            return "watching"
        if all(self.held(w, now) for w in self.wants.values()):
            first = min(w.armed_at for w in self.wants.values())
            self.note = ("armed with --resume/--launch/--paused: the turn that armed it acts on that first (it judges them from "
                         + time.strftime("%H:%M:%S", time.localtime(
                             first + never_idle.number(self.cfg, "sentinel_arm_hold_seconds"))) + ")")
            return "watching"
        # A session that is writing is not woken (the exit would only queue behind its turn) - but the
        # SWITCH to the account with room does not wait for it: that turn may launch or resume the run
        # itself, and on the active account the gate would refuse it (2026-11-30 11:12: the parent, mid-turn
        # since before account 1's reset, resumed a run on account 2 at its research cap).
        active = self.session_active(now)
        active_note = None if active is None else (
            f"the session is active (its transcript was written {active:.0f} s ago); a wake-up waits "
            f"until it has been quiet for {never_idle.number(self.cfg, 'sentinel_quiet_seconds'):.0f} s")
        room = scopes.load_room(self.cfg, now)
        windows = scopes.active_windows(load_state(), room, self.cfg, now)
        switching = guard_switch.switching_enabled(self.cfg, now)
        judged = self.judge(now, room, windows, switching)
        if self.landed_at is None and self.switch_to is not None and room is not None and room.active == self.switch_to:
            self.landed_at = now          # dated when first seen, active session or not: the settle wait runs from it
        if not any(j.ready for j in judged):
            sw = next((j for j in judged if j.verdict is not None and j.verdict.how == "switch"), None)
            if sw is None and active_note:
                self.note = active_note
                return "watching"
            if sw is not None:
                v = sw.verdict
                retry = never_idle.number(self.cfg, "guard_switch_retry_seconds")
                if self.switch_to != v.standby.number or now - self.switch_requested_at >= retry:
                    # first ask, or the switch has not landed (a failed `cswap switch`): ask (again)
                    res = guard_switch.request(v.standby.number, f"sentinel of session {self.sid}", v.target_models,
                                               self.cfg, now, relaxed=v.relaxed)
                    if self.switch_to != v.standby.number or res["requested"]:
                        self.log(f"room on account {v.standby.number}, not on the active account "
                                 f"{room.active if room else '?'}, for: {sw.want.why}: switch "
                                 f"{'requested' if res['requested'] else 'not requested (' + res['why'] + ')'}")
                    if self.switch_to != v.standby.number or res["requested"]:
                        # a request refused (a helper on its way, the retry wait after a failed switch)
                        # is asked again at the next poll, not a whole retry wait later
                        self.switch_requested_at = now
                    self.switch_to, self.landed_at = v.standby.number, None
                self.note = (f"switching to account {v.standby.number}"
                             + (f" ({active_note})" if active_note else ""))
                return "switching"
            self.note = "; ".join(sorted({self.wait_reason(j) for j in judged}))
            return "waiting"
        if active_note:
            self.note = active_note
            return "watching"
        # ready: room on the active account for at least one reason, or (guard switching off or held)
        # below the hard ceiling with cswap's own standby - the gate lets the work run there meanwhile.
        last_switch = max([t for t in (room.last_guard_switch_at if room else None,
                                       room.view.last_switch_at if room else None) if isinstance(t, (int, float))]
                          or [0.0])
        pickup = never_idle.number(self.cfg, "sentinel_pickup_seconds")
        settle_from = max(last_switch, self.landed_at or 0.0)
        if now - settle_from < pickup:
            self.note = f"account {room.active if room else '?'} is active; waiting {pickup:.0f} s for the switch to settle"
            return "switching"
        if self.role == "backstop" and self.woke_at is not None:
            settle = never_idle.number(self.cfg, "backstop_settle_seconds")
            if now - self.woke_at < settle:
                self.note = (f"the wake-up at {time.strftime('%H:%M:%S', time.localtime(self.woke_at))} got no usable "
                             f"turn; the second one waits until {settle:.0f} s after it (the session may not have "
                             "picked up the switched account yet: 40 s - 6 min seen)")
                return "waiting"
        if now - self.last_probe_at < never_idle.number(self.cfg, "sentinel_probe_backoff_seconds"):
            return "waiting"
        self.last_probe_at = now
        self.write_entry("probing")
        windows_probe, kind, detail = self.probe_once()
        header = None
        if windows_probe is None:
            self.probe_failures.append(now)
            if kind == "blind":
                sentinels.note_blind_probe(detail, now)      # the outside check reports it (verify round 3, N3)
            header = self.unread_probe_header(kind, detail, room, now)
            if header is None:
                self.note = (f"the probe failed {len(self.probe_failures)} time(s) in a row ({detail or 'no detail'}); "
                             "the active account may be exhausted or offline")
                self.log(f"probe failed (no usage reading from the CLI: {detail or 'no detail'}); waiting")
                return "waiting"
            self.log("waking without a readable probe: " + header)
            sentinels.log_decision("sentinel-wake-unread-probe", "-", self.sid, self.cfg, header[:300])
        else:
            self.probe_failures = []
            sentinels.clear_blind_probe()
        now = time.time()
        live = live_workflow_runs(Path(self.session_dir), self.cfg, now)
        if live or any(c.get("session_id") == self.sid for c in sentinels.pending_claims(self.cfg, now)):
            self.note = "a run of this session started meanwhile; its end is the event"
            return "watching"
        room = scopes.load_room(self.cfg, now)
        windows = scopes.active_windows(load_state(), room, self.cfg, now)
        judged = self.judge(now, room, windows, guard_switch.switching_enabled(self.cfg, now))
        if not any(j.ready for j in judged):
            self.note = "the probe shows no room on the active account after all"
            self.log("probe shows no room: " + "; ".join(sorted({self.wait_reason(j) for j in judged})))
            return "waiting"
        if windows_probe is None:
            probe_text = "UNREAD - see the first line"
        else:
            probe_text = ", ".join(f"{k} {scopes.pct_text(w['used_percentage'])}" for k, w in sorted(windows_probe.items()))
        if self.role == "backstop":
            report = self.backstop_report(room, probe_text, now)
        else:
            report = self.report(judged, room, windows, probe_text, now)
        return (header + "\n\n" + report) if header else report

    def probe_once(self) -> tuple:
        """(windows, None, "") on a reading; (None, kind, detail) when the probe gave none - kind "blind":
        the CLI call worked (exit 0) but its output carried no rate-limit event the parser knows (a CLI
        output change: waiting cannot fix it), else "failed" (timeout or an error exit: an outage, or an
        exhausted account). usage_probe.probe says which only on stderr; the live hook's probe module is
        left as it is (verify round 2, refute F1)."""
        buf = io.StringIO()
        try:
            with contextlib.redirect_stderr(buf):
                windows = usage_probe.probe(self.cfg)
        except Exception as exc:  # noqa: BLE001 - a crashing probe is a failed probe
            return None, "failed", f"the probe raised {exc}"
        if windows is not None:
            return windows, None, ""
        detail = " ".join(buf.getvalue().split())[:240]
        blind = "no rate_limit_event" in detail and "(rc=0)" in detail
        return None, "blind" if blind else "failed", detail

    def unread_probe_header(self, kind: str, detail: str, room, now: float) -> str | None:
        """The first line of a report that wakes the session without a readable probe, or None to keep
        waiting. The probe is not a single point of failure (verify round 2, refute F1: ~450 blind probes
        in the guard's history, multi-hour timeout stretches): a blind probe wakes at once on the room the
        other readings show; failed probes wake once sentinel_probe_fail_exit_count of them in a row span
        sentinel_probe_fail_exit_seconds while cswap's fresh reading of the active account shows room. The
        room is judged on the newer of cswap's reading and the guard's snapshot (scopes.active_windows: a
        probe that cannot be read froze the snapshot), and the line names that reading (verification
        round 3, refute F1)."""
        acct = room.accounts.get(room.active) if room is not None else None
        fresh = acct is not None and acct.fresh(now, room.max_age)
        judged = scopes.core_reading(load_state(), room, self.cfg, now)
        n, first = len(self.probe_failures), self.probe_failures[0]
        tail = "; this turn may die - the backstop wakes you again."
        if kind == "blind":
            return (f"usage-guard {self.role}: the probe could not read a usage reading - the CLI call worked (exit 0) "
                    "but its output carried no rate-limit event this guard can parse (a CLI output change? tell the "
                    f"owner: usage_probe.parse_rate_limit_events); room per {judged}" + tail)
        count = int(never_idle.number(self.cfg, "sentinel_probe_fail_exit_count"))
        span = never_idle.number(self.cfg, "sentinel_probe_fail_exit_seconds")
        if n >= count and now - first >= span and fresh:
            return (f"usage-guard {self.role}: the probe failed {n} times since "
                    f"{time.strftime('%H:%M:%S', time.localtime(first))} ({detail or 'no detail'}); room per {judged}"
                    + tail)
        return None

    def backstop_report(self, room, probe_text: str, now: float) -> str:
        primary = sentinels.registry_dir() / f"{self.sid}.report.txt"
        why = self.wants["backstop"].why if "backstop" in self.wants else "the sentinel's wake-up got no usable turn"
        lines = [f"usage-guard backstop (pid {os.getpid()}) for session {self.sid}: WAKE UP AGAIN - {why}. "
                 f"Account {room.active if room else '?'} has room now.", "",
                 f"Probe: ok at {time.strftime('%H:%M:%S', time.localtime(now))} on account "
                 f"{room.active if room else '?'} ({probe_text}).", "", "NEXT, in this order:"]
        if primary.exists():
            lines.append(f"1. Read {primary} - the sentinel's report from that wake-up - and do what it says (it "
                         "starts by arming the sentinel again; its room numbers are older than this probe).")
        else:
            lines.append(f"1. No sentinel report is kept: python3 {Path(__file__).resolve().parent / 'room.py'} shows "
                         "the room; resume this session's failed workflow runs (arm the sentinel first).")
        lines.append("2. " + sentinels.arm_call_text(self.cfg, self.sid, self.session_dir, backstop=True)
                     + " (This backstop has exited now.)")
        return "\n".join(lines) + "\n"

    def report(self, judged: list, room, windows, probe_text: str, now: float) -> str:
        ready = [j for j in judged if j.ready]
        lines = [f"usage-guard sentinel (pid {os.getpid()}) for session {self.sid}: WAKE UP - "
                 f"there is work to do and account {room.active if room else '?'} has room for it.", "", "Why:"]
        cswap = next((j.verdict for j in ready if j.verdict.how == "cswap"), None)
        if cswap is not None:
            lines[0] += (f" (It is over the guard's line for this work but below the hard ceiling; guard switching "
                         f"is off or held, so cswap switches to account {cswap.standby.number} by itself, as the gate "
                         "allows.)")
        for w in self.wants.values():
            lines.append(f"- {w.why}")
            for rid in sorted(w.runs):
                for reason in self.run_reasons(rid):
                    lines.append(f"    {reason}")
        lines += ["", "Can go now:"]
        for j in ready:
            lines.append(f"- {j.want.why}: room for {scopes.models_label(j.models)}"
                         + (" (a scarce weekly allowance sits between the launch floor and the pause line and no "
                            "account has more: room for one batch; the line still binds every call)"
                            if j.verdict.relaxed else ""))
        waiting = [j for j in judged if not j.ready]
        if waiting:
            lines += ["", "Not yet (the sentinel of step 1 waits for these):"]
            lines += [f"- {j.want.why}: {self.wait_reason(j)}" for j in waiting]
        first = ready[0].models if ready else None
        lines += ["", "Room now: " + (scopes.room_text(room, windows, first, self.cfg, False, now) if room else
                                      "no cswap data; the probe confirmed room on the active account"),
                  f"Probe: ok at {time.strftime('%H:%M:%S', time.localtime(now))} on account "
                  f"{room.active if room else '?'} ({probe_text}).", "", "NEXT, in this order:"]
        wanted = sorted({rid for w in self.wants.values() for rid in w.runs
                         if transcripts.run_record(self.session_dir, rid).get("status") != "completed"})
        launches = [j.want.launch for j in ready if j.want.launch]
        # the launch made now ends its want; every other queued launch is carried by the next sentinel
        queued = sorted(w.launch for w in self.wants.values() if w.launch and w.launch != (launches or [None])[0])
        lines += ["1. " + sentinels.arm_call_text(self.cfg, self.sid, self.session_dir, resume=wanted, launch=queued)
                  + (" (Every run still to resume is named with --resume: the one you resume now runs, and its end is "
                     "the next event; the sentinel waits for the others.)" if wanted else "")
                  + (" (Every workflow still queued is named with --launch.)" if queued else "")]
        if sentinels.backstop_required(self.cfg) and sentinels.live_entry(self.sid, self.cfg, now,
                                                                           role="backstop") is None:
            lines.append("1b. " + sentinels.arm_call_text(self.cfg, self.sid, self.session_dir, backstop=True))
        go = sorted({rid for j in ready for rid in j.want.runs})
        room_py = Path(__file__).resolve().parent / "room.py"
        per_run = {rid: j.models for j in ready for rid in j.want.runs if j.models
                   and transcripts.run_record(self.session_dir, rid).get("status") != "completed"}
        if per_run:
            for rid in go:
                if rid in per_run:
                    lines.append(f"2. python3 {room_py} --batch --models {','.join(per_run[rid])}   (agents per batch "
                                 f"for run {rid}'s args.batch - its unfinished work's models; add --stages N for a "
                                 "pipeline of N stages)")
        else:
            lines.append(f"2. python3 {room_py} --batch   (agents per batch for args.batch; add --stages N for a "
                         "pipeline of N stages)")
        for rid in go:
            rec = transcripts.run_record(self.session_dir, rid)
            script = rec.get("scriptPath") or _script_for_run(Path(self.session_dir), rid) or "<the run's script>"
            if rec.get("status") == "completed":
                lines.append(f"3. Run {rid} completed: read its result (Workflow notification / record) before "
                             "deciding anything; resume it only if work is missing.")
            else:
                lines.append(f"3. Workflow({{scriptPath: \"{script}\", resumeFromRunId: \"{rid}\", "
                             "args: {batch: <room.py --batch>}}) - cached agents are not re-run; one run at a time.")
        if len([r for r in go if transcripts.run_record(self.session_dir, r).get("status") != "completed"]) > 1:
            lines.append("   One run at a time: resume ONE of these now (the owner's order decides which); the sentinel "
                         "of step 1 waits for the others.")
        for path in launches[:1]:
            lines.append(f"3. Workflow({{scriptPath: \"{path}\", args: {{batch: <room.py --batch>}}}}) - launch the "
                         "queued workflow now (one run at a time: resume or launch ONE run; the owner's order decides "
                         "which).")
        for j in waiting:
            for rid in sorted(j.want.runs):
                lines.append(f"   Not now: run {rid} - {self.wait_reason(j)}.")
            if j.want.launch:
                lines.append(f"   Not now: launch {j.want.launch} - {self.wait_reason(j)}.")
        if not go and not launches:
            lines.append("3. Continue the paused task (arm the sentinel first whenever a workflow will run).")
        return "\n".join(lines) + "\n"

    def run_reasons(self, rid: str) -> list:
        """Why the run's agents died, from their transcripts (deduplicated)."""
        rdir = transcripts.run_dir(self.session_dir, rid)
        seen = {}
        try:
            files = sorted(rdir.glob("agent-*.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True)[:60]
        except OSError:
            files = []
        for p in files:
            if transcripts.last_limit_death(p) is None:
                continue
            reason = transcripts.limit_reason(p, self.cfg, 65536)
            if reason:
                seen[reason] = seen.get(reason, 0) + 1
        out = [f"{n} agent(s) died on {reason}" for reason, n in seen.items()]
        if not out:
            err = transcripts.run_record(self.session_dir, rid).get("error")
            if err:
                out.append("record error (CLI text, unverified): " + transcripts.scrub(str(err).splitlines()[0][:300]))
        return out

    # --- the loop --------------------------------------------------------------------------
    def run(self) -> int:
        if not self.register():
            return EXIT_WOKE
        hb = threading.Thread(target=self.heartbeat, daemon=True)
        hb.start()
        try:
            while True:
                now = time.time()
                if self.orphaned():
                    self.note = "the session's process is gone; nothing to wake"
                    self.write_entry("orphaned")
                    self.log("orphaned: the session's process is gone; exiting")
                    print("usage-guard sentinel: orphaned (the session's process is gone); nothing to wake.")
                    return EXIT_ORPHANED
                self.cfg = load_config()
                if self.role == "backstop":
                    self.scan_primary(now)
                else:
                    self.collect_requests()
                    self.scan_runs(now)
                    self.scan_denial()
                    self.scan_paused()
                    self.scan_parent()
                state = "watching"
                if self.wants:
                    outcome = self.try_wake(now)
                    if outcome not in ("watching", "waiting", "switching", "probing"):
                        report = outcome
                        name = f"{self.sid}.backstop-report.txt" if self.role == "backstop" else f"{self.sid}.report.txt"
                        try:
                            (sentinels.registry_dir() / name).write_text(report)
                        except OSError:
                            pass
                        self.note = "woke the session"
                        self.write_entry("exited", exited_at=time.time())
                        self.log("woke the session: " + "; ".join(w.why for w in self.wants.values()))
                        sys.stdout.write(report)
                        sys.stdout.flush()
                        return EXIT_WOKE
                    state = outcome
                else:
                    self.note = ""
                self.write_entry(state)
                time.sleep(self.poll)
        except Exception as exc:  # noqa: BLE001 - fail loud: the exit itself wakes the session
            self.log("crashed: " + traceback.format_exc().replace("\n", " | "))
            self.write_entry("stopped", note=f"crashed: {exc}")
            print(f"usage-guard {self.role} CRASHED ({exc}); this session has NO {self.role} now. Arm a new one "
                  "before the next Workflow call:\n" + sentinels.arm_call_text(self.cfg, self.sid, self.session_dir,
                                                                             backstop=self.role == "backstop"))
            return 1
        finally:
            self.stop.set()


def main(argv: list) -> int:
    def values(flag: str) -> list:
        return [argv[i + 1] for i, a in enumerate(argv) if a == flag and i + 1 < len(argv)]

    sid = (values("--session") or [None])[0]
    sdir = (values("--session-dir") or [None])[0]
    poll = (values("--poll") or [None])[0]
    if not sentinels.valid_session_id(sid) or not sdir or not Path(sdir).parent.is_dir():
        print("usage: run_sentinel.py --session <id> --session-dir <dir> [--resume <run id>]... "
              "[--launch <workflow script>]... [--paused] [--poll N]"
              "\n       run_sentinel.py --session <id> --session-dir <dir> --backstop [--poll N]", file=sys.stderr)
        return EXIT_USAGE
    backstop = "--backstop" in argv
    if backstop and (values("--resume") or values("--launch") or "--paused" in argv):
        print("run_sentinel.py: the backstop takes no --resume, --launch or --paused", file=sys.stderr)
        return EXIT_USAGE
    s = Sentinel(sid, sdir, values("--resume"), "--paused" in argv, float(poll) if poll else None, backstop=backstop,
                 launch=values("--launch"))

    def on_term(_signum, _frame):
        s.note = f"stopped by SIGTERM (replaced by a newer {s.role}, or stopped by hand)"
        try:
            current = sentinels.load_entry(s.sid, s.role) or {}
            if current.get("pid") == os.getpid():
                s.write_entry("stopped")
        finally:
            print(f"usage-guard {s.role}: stopped (SIGTERM). If no other {s.role} is armed for this session, arm one "
                  "before the next Workflow call.")
            sys.stdout.flush()
            os._exit(0)

    signal.signal(signal.SIGTERM, on_term)
    return s.run()


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
