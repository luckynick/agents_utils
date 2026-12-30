#!/usr/bin/env python3
"""claude-usage-guard: the never-idle drill - the whole chain, autonomously, on scratch state.

  python3 never_idle_drill.py --scratch DIR [--gate PATH] [--real-check [--real-* ...]] [--keep]

Exit 0 every scenario passed (SKIPPED counts as passed and says why), 1 a scenario failed
(its proof lines are printed), 2 the drill could not run.

Everything lives under --scratch: a guard dir per scenario (CLAUDE_USAGE_GUARD_DIR), cswap's
files in their real shape (CLAUDE_USAGE_GUARD_CSWAP_DIR), a fake `cswap` (records argv,
rewrites sequence.json on `switch N --json`, can undo a switch like a fighting daemon), a
fake `claude` (the probe's stream-json), scratch session dirs with journals, transcripts
and run records. The live guard dir, the live hook, the real cswap daemon and the real
accounts are never touched by the scenarios.

The gate under test is --gate, by default the scratch working copy while it exists
(scratch/gate.py beside this file), else this package's.

Scenarios: the 2026-10-11 trap; the five-hour line with a standby and the cooldown; a fight
with the daemon; the sentinel and backstop requirement and one run at a time; the batch cap;
finished results at the hard ceiling; the end-to-end wake with a switch - the drill then acts as
the parent: it Reads the sentinel's output file and follows its NEXT steps through the gate; all
accounts exhausted until the first reset; the messages; every module compiles under the hook's
python (/usr/bin/python3, 3.9); 2026-10-11 07:11 - two failed runs (an Opus build and Fable
generators) on the account cswap switched to (five-hour 0%, Fable weekly 87%): the session is
woken at once, both runs can go, the drill resumes one and the second is refused (one run at a
time); a wake-up turn that died - the backstop wakes the session again (verify round 1).

--real-check (read-only on the owner's real state; it cannot switch accounts: guard_switch is
off in its scratch config and cswap_bin is a fake that records calls - the drill asserts zero
switch invocations):
  (a) room.py --json against the real cswap files;
  (b) a real sentinel on a scratch copy of a real run (record + agent transcripts + the tail of
      the parent transcript): the record is touched, and when the real active account has room
      the sentinel runs ONE real probe (one cheap call) and exits with the run's real reason;
      when it has none the step prints SKIPPED and why;
  (c) the scratch gate refuses a real-shaped Workflow call without a sentinel and allows it with one.

Python 3.9: the hook and the Bash tool run /usr/bin/python3 3.9.6.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
SCRATCH_OVERLAY = HERE / "scratch"
HOOK_PYTHON = "/usr/bin/python3"
MARKER = ".never_idle_drill"
DESCRIPTION = "usage-guard sentinel: when it completes, Read its output file and do what it says"
OPUS, FABLE = "claude-opus-5-5", "claude-fable-5-1"
HOUR = 3600.0
MODULES = ("gate.py", "guard_common.py", "cswap_accounts.py", "usage_probe.py", "statusline.py", "resume_watcher.py",
           "never_idle.py", "scopes.py", "sentinels.py", "transcripts.py", "guard_switch.py", "run_sentinel.py",
           "room.py", "install_never_idle.py", "idle_check.py", "never_idle_drill.py")

FAKE_CSWAP = '''#!/usr/bin/env python3
import json, pathlib, subprocess, sys, time
HERE = pathlib.Path(__file__).resolve().parent
CSWAP_DIR = pathlib.Path(%(cswap_dir)r)
with open(HERE / "cswap_calls.jsonl", "a") as f:
    f.write(json.dumps({"argv": sys.argv[1:], "t": time.time()}) + "\\n")
control_path = HERE / "control.json"
control = json.loads(control_path.read_text()) if control_path.exists() else {}
args = sys.argv[1:]
if args[:1] == ["switch"] and len(args) > 1 and args[1].isdigit():
    seq_path = CSWAP_DIR / "sequence.json"
    seq = json.loads(seq_path.read_text())
    old = seq.get("activeAccountNumber")
    seq["activeAccountNumber"] = int(args[1])
    seq_path.write_text(json.dumps(seq))
    moved = str(old) != args[1]
    print(json.dumps({"schemaVersion": 1, "switched": moved, "from": {"number": old}, "to": {"number": int(args[1])},
                      "reason": "switched" if moved else "already-active", "warnings": []}))
    undo = control.get("undo_after")
    if undo is not None and moved:
        code = ("import json, pathlib, sys, time; time.sleep(float(sys.argv[1])); p = pathlib.Path(sys.argv[2]); "
                "s = json.loads(p.read_text()); s['activeAccountNumber'] = int(sys.argv[3]); p.write_text(json.dumps(s))")
        subprocess.Popen([sys.executable, "-c", code, str(undo), str(seq_path), str(old)], start_new_session=True,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
sys.exit(0)
'''

FAKE_CLAUDE = '''#!/usr/bin/env python3
import json, os, pathlib, sys
HERE = pathlib.Path(__file__).resolve().parent
with open(HERE / "claude_calls.jsonl", "a") as f:
    f.write(json.dumps({"argv": sys.argv[1:]}) + "\\n")
print(json.dumps({"type": "rate_limit_event", "rate_limit_info": {"status": "allowed", "unifiedWindows": {
    "five_hour": {"utilization": %(five)r, "resetsAt": %(reset)r},
    "seven_day": {"utilization": %(seven)r, "resetsAt": %(reset)r}}}}))
'''


def iso(t: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(t)) + ".%03dZ" % int((t % 1) * 1000)


def iso_utc(t: float) -> str:
    return datetime.fromtimestamp(t, timezone.utc).isoformat()


def cswap_row(five: float, seven: float, age: float = 30.0, five_reset_in: float = 3600.0,
              seven_reset_in: float = 3 * 86400.0, scoped=(), org: str | None = None) -> dict:
    now = time.time()
    row = {"authDeadStrikes": 0, "lastError": None, "backoffUntil": None, "fetchedAt": now - age,
           "lastGood": {"five_hour": {"pct": five, "resets_at": iso_utc(now + five_reset_in)},
                        "seven_day": {"pct": seven, "resets_at": iso_utc(now + seven_reset_in)},
                        "scoped": [{"name": n, "pct": p, "resets_at": iso_utc(now + seven_reset_in)} for n, p in scoped]}}
    if org:
        row["organizationUuid"] = org
    return row


def assistant(model: str, t: float, tool_use_id: str | None = None) -> dict:
    content = ([{"type": "tool_use", "id": tool_use_id, "name": "Bash", "input": {"command": "ls"}}] if tool_use_id
               else [{"type": "text", "text": "ok"}])
    return {"type": "assistant", "timestamp": iso(t), "message": {"model": model, "role": "assistant", "content": content}}


def limit_death(t: float, resets_at: float, reason: str = "org_level_disabled_until") -> dict:
    return {"type": "assistant", "timestamp": iso(t), "isApiErrorMessage": True, "apiError": "usage_limit_reached",
            "apiErrorParams": {"rate_limit_info": {"status": "rejected", "resetsAt": resets_at,
                                                   "rateLimitType": "five_hour", "overageDisabledReason": reason}},
            "message": {"model": "<synthetic>", "role": "assistant",
                        "content": [{"type": "text", "text": "You've hit your monthly spend limit"}]}}


def jsonl(path: Path, entries) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(e) + "\n" for e in entries))


class Fail(Exception):
    pass


class Drill:
    def __init__(self, scratch: Path, gate: Path, keep: bool):
        self.scratch = scratch
        self.gate = gate
        self.keep = keep
        self.procs = []
        self.denials = []        # every deny text the scenarios saw (scenario 9 reads them)
        self.results = []

    # --- builders -------------------------------------------------------------------------
    def env(self, guard: Path, extra: dict | None = None) -> dict:
        env = dict(os.environ, CLAUDE_USAGE_GUARD_DIR=str(guard), CLAUDE_USAGE_GUARD_CSWAP_DIR=str(guard / "cswap"))
        env.update(extra or {})
        return env

    def place(self, name: str) -> Path:
        d = self.scratch / name
        if d.exists():
            shutil.rmtree(d)
        d.mkdir(parents=True)
        return d

    def guard(self, base: Path, five: float = 10.0, seven: float = 30.0, seven_reset_in: float = 3 * 86400.0,
              rows: dict | None = None, active: str = "1", settings: dict | None = None,
              cfg: dict | None = None, control: dict | None = None, probe=(5.0, 20.0),
              last_switch_at: float | None = None, snapshot_account: str | None = None) -> Path:
        guard = base / "guard"
        (guard / "cswap" / "cache").mkdir(parents=True)
        bins = base / "bin"
        bins.mkdir()
        (bins / "cswap").write_text(FAKE_CSWAP % {"cswap_dir": str(guard / "cswap")})
        (bins / "claude").write_text(FAKE_CLAUDE % {"five": probe[0] / 100.0, "seven": probe[1] / 100.0,
                                                     "reset": time.time() + 4 * HOUR})
        for b in ("cswap", "claude"):
            (bins / b).chmod(0o755)
        if control:
            (bins / "control.json").write_text(json.dumps(control))
        config = {"never_idle": True, "auto_resume": False, "attribution_retries": 0, "workflow_probe_stale_seconds": 0,
                  "workflow_threshold": 0.88, "workflow_pause_lead_seconds": 120, "sentinel_poll_seconds": 1,
                  "sentinel_pickup_seconds": 2, "sentinel_probe_backoff_seconds": 2, "sentinel_arm_grace_seconds": 1,
                  "sentinel_quiet_seconds": 1, "sentinel_arm_hold_seconds": 5, "backstop_settle_seconds": 2,
                  "backstop_grace_seconds": 3,
                  "guard_switch_fight_seconds": 4, "cswap_bin": str(bins / "cswap"), "claude_bin": str(bins / "claude")}
        config.update(cfg or {})
        (guard / "config.json").write_text(json.dumps(config))
        (guard / "state.json").write_text(json.dumps({
            "captured_at": time.time(), "source": "probe", "cswap_account": snapshot_account or active,
            "windows": {"five_hour": {"used_percentage": five, "resets_at": time.time() + 3 * HOUR},
                        "seven_day": {"used_percentage": seven, "resets_at": time.time() + seven_reset_in}}}))
        if rows is not None:
            self.cswap(guard, active, rows, settings if settings is not None else {"threshold": 97.0}, last_switch_at)
        return guard

    def cswap(self, guard: Path, active: str, rows: dict, settings: dict, last_switch_at: float | None = None) -> None:
        d = guard / "cswap"
        (d / "cache").mkdir(parents=True, exist_ok=True)
        (d / "cache" / "usage.json").write_text(json.dumps({"schemaVersion": 2, "accounts": rows}))
        (d / "sequence.json").write_text(json.dumps({"activeAccountNumber": int(active),
                                                     "sequence": sorted(int(n) for n in rows),
                                                     "accounts": {n: {"uuid": f"u{n}"} for n in rows}}))
        (d / "autoswitch_state.json").write_text(json.dumps({"schemaVersion": 1, "lastSwitchAt": last_switch_at}))
        (d / "settings.json").write_text(json.dumps({"schemaVersion": 1, "autoswitch": settings}))

    def session(self, base: Path, sid: str = "sess-1", run_id: str = "wf_drill-001", agents=(), live: bool = True,
                parent_model: str = OPUS, with_run: bool = True) -> dict:
        """agents: [(model, started_ago_s, tool_use_id, died_ago_s | None)]; with_run False: no run at all."""
        proj = base / "projects" / "-drill"
        sdir = proj / sid
        rdir = sdir / "subagents" / "workflows" / run_id
        sdir.mkdir(parents=True)
        jsonl(proj / f"{sid}.jsonl", [{"type": "user", "timestamp": iso(time.time() - 900)},
                                      assistant(parent_model, time.time() - 60)])
        if not with_run:
            return {"session_id": sid, "session_dir": str(sdir), "transcript": str(proj / f"{sid}.jsonl"),
                    "run_id": None, "run_dir": None}
        rdir.mkdir(parents=True)
        journal = [{"type": "launched"}]
        now = time.time()
        for i, (model, ago, tid, died) in enumerate(agents):
            entries = [{"type": "user", "timestamp": iso(now - ago)}, assistant(model, now - ago + 1, tid)]
            if died is not None:
                entries.append(limit_death(now - died, now + 2 * HOUR))
            jsonl(rdir / f"agent-a{i}.jsonl", entries)
            journal.append({"type": "started", "agentId": f"a{i}", "label": f"agent {i}", "phase": "P"})
            if died is not None:
                journal.append({"type": "failed", "agentId": f"a{i}"})
        jsonl(rdir / "journal.jsonl", journal)
        scripts = sdir / "workflows" / "scripts"
        scripts.mkdir(parents=True)
        (scripts / f"drill-{run_id}.js").write_text("export const meta = {name: 'drill'}\n")
        if not live:
            old = time.time() - 4 * HOUR
            for p in [rdir, *rdir.iterdir()]:
                os.utime(p, (old, old))
        return {"session_id": sid, "session_dir": str(sdir), "transcript": str(proj / f"{sid}.jsonl"),
                "run_id": run_id, "run_dir": rdir}

    def record(self, s: dict, status: str) -> Path:
        d = Path(s["session_dir"]) / "workflows"
        d.mkdir(parents=True, exist_ok=True)
        p = d / f"{s['run_id']}.json"
        p.write_text(json.dumps({"runId": s["run_id"], "status": status, "error": "You've hit your monthly spend limit",
                                 "scriptPath": str(Path(s["session_dir"]) / "workflows" / "scripts" /
                                                   f"drill-{s['run_id']}.js")}))
        return p

    def payload(self, s: dict, tool: str, tool_input: dict | None = None, tool_use_id: str | None = None) -> str:
        p = {"tool_name": tool, "tool_input": tool_input if tool_input is not None else {"command": "ls"},
             "session_id": s["session_id"], "cwd": "/", "transcript_path": s["transcript"]}
        if tool_use_id:
            p["tool_use_id"] = tool_use_id
        return json.dumps(p)

    def decide(self, guard: Path, payload: str) -> str | None:
        proc = subprocess.run([sys.executable, str(self.gate)], input=payload, capture_output=True, text=True,
                              env=self.env(guard), timeout=30)
        if proc.returncode != 0:
            raise Fail(f"the gate exited {proc.returncode}: {proc.stderr.strip()[:300]}")
        out = proc.stdout.strip()
        if not out:
            return None
        reason = json.loads(out)["hookSpecificOutput"]["permissionDecisionReason"]
        self.denials.append(reason)
        return reason

    def calls(self, base: Path) -> list:
        p = base / "bin" / "cswap_calls.jsonl"
        return [json.loads(x)["argv"] for x in p.read_text().splitlines()] if p.exists() else []

    def probes(self, base: Path) -> int:
        p = base / "bin" / "claude_calls.jsonl"
        return len(p.read_text().splitlines()) if p.exists() else 0

    def start_sentinel(self, guard: Path, command_args: list, out: Path) -> subprocess.Popen:
        f = open(out, "w")
        proc = subprocess.Popen([sys.executable, *command_args], stdout=f, stderr=subprocess.STDOUT,
                                stdin=subprocess.DEVNULL, env=self.env(guard))
        self.procs.append(proc)
        return proc

    def sentinel_args(self, s: dict, *flags: str) -> list:
        return [str(HERE / "run_sentinel.py"), "--session", s["session_id"], "--session-dir", s["session_dir"], *flags]

    def entry(self, guard: Path, sid: str, role: str = "sentinel") -> dict:
        p = guard / "sentinels" / (f"{sid}.backstop.json" if role == "backstop" else f"{sid}.json")
        try:
            return json.loads(p.read_text())
        except (OSError, ValueError):
            return {}

    def add_run(self, s: dict, run_id: str, agents) -> dict:
        """Another failed run of session s: agents [(model, started_ago_s, died_ago_s)], each with the
        `model` attachment (as Claude Code writes it before an agent's first turn) and a five-hour death."""
        sdir = Path(s["session_dir"])
        rdir = sdir / "subagents" / "workflows" / run_id
        now = time.time()
        journal = [{"type": "launched"}]
        for i, (model, ago, died) in enumerate(agents):
            jsonl(rdir / f"agent-{run_id[-2:]}{i}.jsonl", [
                {"type": "user", "timestamp": iso(now - ago)},
                {"type": "attachment", "timestamp": iso(now - ago + 0.1),
                 "attachment": {"type": "model", "identity": {"modelId": model}}},
                assistant(model, now - ago + 1), limit_death(now - died, now + 2 * HOUR)])
            journal.append({"type": "started", "key": f"v2:{run_id}:{i}", "agentId": f"{run_id[-2:]}{i}",
                            "label": f"agent {i}", "phase": "P"})
            journal.append({"type": "failed", "key": f"v2:{run_id}:{i}", "agentId": f"{run_id[-2:]}{i}"})
        jsonl(rdir / "journal.jsonl", journal)
        scripts = sdir / "workflows" / "scripts"
        scripts.mkdir(parents=True, exist_ok=True)
        (scripts / f"drill-{run_id}.js").write_text("export const meta = {name: 'drill'}\nawait agent('c', {model: 'fable'})\n")
        rec = sdir / "workflows" / f"{run_id}.json"
        rec.parent.mkdir(parents=True, exist_ok=True)
        rec.write_text(json.dumps({"runId": run_id, "status": "failed", "error": "You've hit your session limit",
                                   "scriptPath": str(scripts / f"drill-{run_id}.js")}))
        old = now - 900                                   # the run died an hour ago (06:08-06:11), its record
        for f in [rdir, *rdir.iterdir()]:                 # after its last write - long before this arm
            os.utime(f, (old, old))
        os.utime(rec, (old + 60, old + 60))
        return {"run_id": run_id, "run_dir": rdir}

    def arm_from(self, g: Path, s: dict, text: str, out: Path, backstop: bool = False):
        """Follow an arm call a refusal or a report prescribes: the gate must allow it; then start it."""
        pattern = (r"(# usage-guard-sentinel\npython3 \S+ --session \S+ --session-dir \S+ --backstop)" if backstop else
                   r"(# usage-guard-sentinel\npython3 \S+ --session \S+ --session-dir \S+(?: --resume \S+| --paused)*)\n")
        m = re.search(pattern, text)
        self.expect(m is not None, f"no {'backstop' if backstop else 'sentinel'} arm call in: {text[:300]}")
        arm = {"command": m.group(1), "description": DESCRIPTION, "run_in_background": True}
        self.expect(self.decide(g, self.payload(s, "Bash", arm)) is None, "an arm call the gate prescribed was refused")
        proc = self.start_sentinel(g, m.group(1).split("\n", 1)[1].split()[1:], out)
        role = "backstop" if backstop else "sentinel"
        self.expect(bool(self.wait(lambda: self.entry(g, s["session_id"], role).get("state") in
                                   ("watching", "waiting", "switching"), 10)), f"the {role} did not register")
        return proc

    @staticmethod
    def wait(pred, timeout: float, step: float = 0.2):
        deadline = time.time() + timeout
        v = pred()
        while not v and time.time() < deadline:
            time.sleep(step)
            v = pred()
        return v

    def armed(self, guard: Path, sid: str) -> bool:
        return bool(self.wait(lambda: self.entry(guard, sid).get("state") in ("watching", "waiting", "switching"), 10))

    @staticmethod
    def expect(cond: bool, what: str) -> None:
        if not cond:
            raise Fail(what)

    # --- scenarios ------------------------------------------------------------------------
    def s1_trap(self) -> str:
        base = self.place("01_trap")
        rows = {"1": cswap_row(4.0, 88.0, seven_reset_in=7 * HOUR, scoped=[("Fable", 40.0)]),
                "2": cswap_row(0.0, 83.0, seven_reset_in=29 * HOUR, scoped=[("Fable", 100.0)])}
        g = self.guard(base / "a", five=4.0, seven=88.0, seven_reset_in=7 * HOUR, rows=rows)
        s = self.session(base / "a", agents=[(OPUS, 300, "toolu_o0", None)])
        self.expect(self.decide(g, self.payload(s, "Bash", tool_use_id="toolu_o0")) is None,
                    "weekly 88% seven hours before its reset paused an Opus agent")
        self.expect(not (g / "pause_episode.json").exists(), "a pause episode started on a non-scarce weekly")
        rows89 = dict(rows, **{"1": cswap_row(89.0, 30.0, scoped=[("Fable", 40.0)])})
        # the Fable-scope switch, replayed on a guard with no weekly reserve: account 2 sat at 83 % weekly, past
        # the 75 % reserve (2026-10-19) that now keeps autonomous work off it (tests: TestWeeklyReserve*)
        g = self.guard(base / "b", five=89.0, rows=rows89, cfg={"weekly_reserve": 0})
        s = self.session(base / "b", agents=[(OPUS, 300, "toolu_o0", None), (OPUS, 280, "toolu_o1", None)])
        self.expect(self.decide(g, self.payload(s, "Bash", tool_use_id="toolu_o0")) is None, "Opus agent refused")
        self.expect(bool(self.wait(lambda: ["switch", "2", "--json"] in self.calls(base / "b"), 10)),
                    "no switch to the Fable-exhausted account for Opus-only work")
        g = self.guard(base / "c", five=89.0, rows=rows89)
        s = self.session(base / "c", agents=[(OPUS, 300, "toolu_o0", None), (FABLE, 280, "toolu_f1", None)])
        self.decide(g, self.payload(s, "Bash", tool_use_id="toolu_o0"))
        time.sleep(1.0)
        self.expect(self.calls(base / "c") == [], "switched onto a Fable-exhausted account with Fable work in flight")
        g = self.guard(base / "d", five=96.0, rows={"1": cswap_row(96.0, 30.0, scoped=[("Fable", 20.0)]),
                                                     "2": cswap_row(0.0, 30.0, scoped=[("Fable", 100.0)])},
                       settings={"model": "Fable"})
        quiet = self.session(base / "d", sid="sess-q", with_run=False)
        reason = self.decide(g, self.payload(quiet, "Bash")) or ""
        self.expect("--apply-cswap" in reason and "account 2" in reason,
                    "compat mode: the deny text does not name the room on account 2 and the owner action")
        return "non-scarce weekly ignored; Opus-only work switched to account 2; no switch with Fable in flight; compat named"

    def s2_line_and_cooldown(self) -> str:
        base = self.place("02_line_cooldown")
        g = self.guard(base, five=89.0, rows={"1": cswap_row(89.0, 30.0), "2": cswap_row(10.0, 40.0)})
        s = self.session(base, agents=[(OPUS, 300, "toolu_o0", None)])
        self.expect(self.decide(g, self.payload(s, "Bash", tool_use_id="toolu_o0")) is None, "refused at the line")
        self.expect(bool(self.wait(lambda: self.calls(base), 10)), "no switch")
        cfg = json.loads((g / "config.json").read_text())
        seq = json.loads((g / "cswap" / "sequence.json").read_text())
        (g / "cswap" / "sequence.json").write_text(json.dumps(dict(seq, activeAccountNumber=1)))
        self.decide(g, self.payload(s, "Bash", tool_use_id="toolu_o0"))
        time.sleep(1.5)
        self.expect(len([c for c in self.calls(base) if c[:1] == ["switch"]]) == 1,
                    f"a second switch inside the {cfg.get('guard_switch_cooldown_seconds', 180)} s cooldown")
        return "switched once; a second request inside the cooldown ran nothing"

    def s3_fight(self) -> str:
        base = self.place("03_fight")
        g = self.guard(base, five=92.0, rows={"1": cswap_row(92.0, 30.0), "2": cswap_row(5.0, 20.0)},
                       control={"undo_after": 1})
        quiet = self.session(base, sid="sess-q", with_run=False)
        self.decide(g, self.payload(quiet, "Bash"))
        self.expect(bool(self.wait(lambda: (g / "switch_fight.json").exists(), 15)), "an undone switch was not noticed")
        self.expect(self.decide(g, self.payload(quiet, "Bash")) is None, "the fallback (cswap's own switch) refused")
        time.sleep(1.0)
        self.expect(len(self.calls(base)) == 1, "the guard kept switching after a fight")
        log = (g / "never_idle.log").read_text()
        self.expect("decision=allow-standby " in log and "undone" in log, "the fallback decision is not logged")
        return "fight recorded; guard switching held; cswap's own rule applies; the log says why"

    def s4_sentinel_and_one_run(self) -> str:
        base = self.place("04_sentinel_one_run")
        g = self.guard(base)
        s = self.session(base / "a", sid="sess-a", with_run=False)
        wf = {"script": "export const meta = {name: 'x'}"}
        reason = self.decide(g, self.payload(s, "Workflow", wf)) or ""
        self.expect(DESCRIPTION in reason and "run_in_background: true" in reason and "--backstop" in reason,
                    "the refusal does not carry the exact arm calls (sentinel and backstop)")
        self.arm_from(g, s, reason, base / "a.out")
        self.arm_from(g, s, reason, base / "a-backstop.out", backstop=True)
        self.expect(self.decide(g, self.payload(s, "Workflow", wf)) is None,
                    "Workflow refused with a live sentinel and backstop")
        busy = self.session(base / "b", sid="sess-b", run_id="wf_busy-01", agents=[(OPUS, 60, "toolu_b", None)])
        self.start_sentinel(g, self.sentinel_args(busy), base / "b.out")
        self.expect(self.armed(g, "sess-b"), "the second session's sentinel did not register")
        reason = self.decide(g, self.payload(s, "Workflow", wf)) or ""
        self.expect("sess-b" in reason and "wf_busy-01" in reason, "a second run was allowed while one is in flight")
        return ("refused without a sentinel and backstop; both prescribed arms passed; allowed with them; a second "
                "run refused by name")

    def s5_batch(self) -> str:
        base = self.place("05_batch")
        g = self.guard(base, cfg={"max_agents_in_flight": 4})
        s = self.session(base, agents=[(OPUS, 600 - 100 * i, f"toolu_a{i}", None) for i in range(6)])
        self.expect(self.decide(g, self.payload(s, "Bash", tool_use_id="toolu_a3")) is None, "the 4th agent refused")
        self.expect("NEW agent" in (self.decide(g, self.payload(s, "Bash", tool_use_id="toolu_a4")) or ""),
                    "the 5th agent ran")
        return "4th agent allowed; 5th refused on its first call"

    def s6_hard_keeps_results(self) -> str:
        base = self.place("06_hard_results")
        g = self.guard(base, five=98.0)
        (g / "pause_episode.json").write_text(json.dumps({"started_at": time.time() - 100, "window": "five_hour",
                                                          "resets_at": time.time() + 3600}))
        s = self.session(base, agents=[(OPUS, 200, "toolu_pre", None), (OPUS, 10, "toolu_post", None)])
        self.expect(self.decide(g, self.payload(s, "StructuredOutput", {"r": 1}, "toolu_pre")) is None,
                    "a finished result of a pre-pause agent was refused at the hard ceiling")
        self.expect(self.decide(g, self.payload(s, "Bash", tool_use_id="toolu_pre")) is not None,
                    "a tool call ran at the hard ceiling")
        self.expect(self.decide(g, self.payload(s, "StructuredOutput", {"r": 1}, "toolu_post")) is not None,
                    "a post-pause agent's result was accepted")
        return "pre-pause result kept; its tools refused; post-pause result refused"

    def s7_wake_with_switch(self) -> str:
        base = self.place("07_wake_switch")
        g = self.guard(base, five=100.0, rows={"1": cswap_row(100.0, 50.0, org="org-1"),
                                                "2": cswap_row(5.0, 20.0, org="org-2")})
        s = self.session(base, agents=[(OPUS, 900, "toolu_d", None)], live=False)
        proc = self.start_sentinel(g, self.sentinel_args(s), base / "sentinel.out")
        self.expect(self.armed(g, s["session_id"]), "the sentinel did not register")
        self.start_sentinel(g, self.sentinel_args(s, "--backstop"), base / "backstop.out")
        self.expect(bool(self.wait(lambda: self.entry(g, s["session_id"], "backstop").get("state") == "watching", 10)),
                    "the backstop did not register")
        jsonl(s["run_dir"] / "agent-a0.jsonl",
              [{"type": "user", "timestamp": iso(time.time() - 900)},
               {"type": "attachment", "timestamp": iso(time.time() - 899),
                "attachment": {"type": "credential_org", "organizationUuid": "org-1"}},
               assistant(OPUS, time.time() - 898), limit_death(time.time() - 5, time.time() + 2 * HOUR)])
        self.record(s, "failed")
        self.expect(bool(self.wait(lambda: proc.poll() is not None, 30)), "the sentinel never woke the session")
        self.expect(proc.returncode == 0, f"the sentinel exited {proc.returncode}")
        self.expect(["switch", "2", "--json"] in self.calls(base), "it woke without switching to the account with room")
        report = (base / "sentinel.out").read_text()       # the parent Reads the output file
        for needle in (s["run_id"], "five-hour", "no money cap", "resumeFromRunId", "room.py --batch", "account 2"):
            self.expect(needle in report, f"the report lacks {needle!r}")
        self.arm_from(g, s, report, base / "next.out")
        m2 = re.search(r'Workflow\(\{scriptPath: "([^"]+)", resumeFromRunId: "([^"]+)"', report)
        self.expect(m2 is not None, "the report has no resume call")
        resume = {"scriptPath": m2.group(1), "resumeFromRunId": m2.group(2), "args": {"batch": 1}}
        self.expect(self.decide(g, self.payload(s, "Workflow", resume)) is None,
                    "the resume the report prescribed was refused")
        self.expect(self.probes(base) == 1, f"{self.probes(base)} probes instead of one")
        return "failed run -> switch to account 2 -> probe -> report read -> next sentinel armed -> resume allowed"

    def s8_all_exhausted(self) -> str:
        base = self.place("08_all_exhausted")
        g = self.guard(base, five=100.0, rows={"1": cswap_row(100.0, 50.0, five_reset_in=2 * HOUR),
                                                "2": cswap_row(100.0, 40.0, five_reset_in=6.0)})
        s = self.session(base, agents=[(OPUS, 900, "toolu_d", 30)], live=False)
        proc = self.start_sentinel(g, self.sentinel_args(s), base / "sentinel.out")
        self.expect(self.armed(g, s["session_id"]), "the sentinel did not register")
        t0 = time.time()
        self.record(s, "failed")
        self.expect(bool(self.wait(lambda: proc.poll() is not None, 40)), "the first reset did not wake the session")
        self.expect(time.time() - t0 >= 4.0, "it woke before any account had room")
        self.expect(self.probes(base) == 1, f"{self.probes(base)} probes instead of one")
        return f"woke {time.time() - t0:.0f} s after the run failed, after account 2's reset, with one probe"

    def s9_messages(self) -> str:
        bad = [r for r in self.denials if "monthly" in r or "All cswap accounts are at their limits" in r]
        self.expect(not bad, f"{len(bad)} deny text(s) repeat the CLI's wording or the old all-full claim")
        pauses = [r for r in self.denials if r.startswith("usage-guard: PAUSED")]
        self.expect(all(re.search(r"five_hour|seven_day|weekly", r) for r in pauses), "a pause text names no window")
        return f"{len(self.denials)} deny texts: no 'monthly', no old all-full claim, every pause names its window"

    def s10_compile(self) -> str:
        files = [str((HERE / m).resolve()) for m in MODULES if (HERE / m).exists()] + [str(self.gate)]
        code = "import sys\nfor f in sys.argv[1:]:\n    compile(open(f).read(), f, 'exec')\nprint('%d.%d.%d' % sys.version_info[:3])"
        python = HOOK_PYTHON if Path(HOOK_PYTHON).exists() else sys.executable
        proc = subprocess.run([python, "-c", code, *files], capture_output=True, text=True, timeout=120)
        self.expect(proc.returncode == 0, f"{python} cannot compile: {proc.stderr.strip()[-400:]}")
        return f"{len(files)} modules compile under {python} {proc.stdout.strip()}"

    def s11_0711_two_runs(self) -> str:
        """2026-10-11 07:11: account 2 (cswap switched to it a minute ago) has five_hour 0%, weekly 59%,
        Fable weekly 87% 38 h before its reset; account 1 is exhausted. wf39 (an Opus build whose script
        also pins Fable) and wf40 (Fable generators) failed at 06:08-06:11. The replay of verify round 1
        woke the session only at 09:52."""
        base = self.place("11_0711_two_runs")
        rows = {"1": cswap_row(100.0, 74.0, five_reset_in=2.6 * HOUR, seven_reset_in=38 * HOUR, scoped=[("Fable", 74.0)],
                               org="org-1"),
                "2": cswap_row(0.0, 59.0, seven_reset_in=38 * HOUR, scoped=[("Fable", 87.0)], org="org-2")}
        # replayed with no weekly reserve: Fable at 87 % is the 80-88 % one-batch band, which the 75 % reserve
        # (2026-10-19) closes to autonomous work
        g = self.guard(base, five=100.0, seven=74.0, rows=rows, active="2", snapshot_account="1",
                       last_switch_at=time.time() - 60, probe=(0.0, 59.0), cfg={"weekly_reserve": 0})
        s = self.session(base, sid="sess-0711", with_run=False)
        self.add_run(s, "wf_build-39", [(OPUS, 1200, 600)])
        self.add_run(s, "wf_gen-40", [(FABLE, 1100, 590), (FABLE, 1100, 590), (FABLE, 1100, 590)])
        self.start_sentinel(g, self.sentinel_args(s, "--backstop"), base / "backstop.out")
        proc = self.start_sentinel(g, self.sentinel_args(s, "--resume", "wf_build-39", "--resume", "wf_gen-40"),
                                   base / "sentinel.out")
        self.expect(bool(self.wait(lambda: proc.poll() is not None, 30)), "the session was not woken at 07:11")
        report = (base / "sentinel.out").read_text()
        for rid in ("wf_build-39", "wf_gen-40"):
            self.expect(f'resumeFromRunId: "{rid}"' in report, f"the report does not let {rid} resume")
        self.arm_from(g, s, report, base / "next.out")
        first = {"scriptPath": "/x.js", "resumeFromRunId": "wf_build-39", "args": {"batch": 1}}
        self.expect(self.decide(g, self.payload(s, "Workflow", first, "toolu_r39")) is None,
                    "the Opus build's resume was refused at 07:11")
        second = {"scriptPath": "/x.js", "resumeFromRunId": "wf_gen-40", "args": {"batch": 1}}
        reason = self.decide(g, self.payload(s, "Workflow", second, "toolu_r40")) or ""
        self.expect("one workflow run at a time" in reason, "a second run was allowed in the same message")
        return ("woken after the arm hold, not at 09:52; both runs can go (Fable at 87%: one batch); wf39 resumed; "
                "wf40 refused one run at a time")

    def s12_backstop(self) -> str:
        """The sentinel woke the session and that wake-up turn died (the session had not picked up the
        switched account yet): the backstop wakes it once more and points at the sentinel's report."""
        base = self.place("12_backstop")
        g = self.guard(base, five=10.0)
        s = self.session(base, sid="sess-bs", agents=[(OPUS, 900, "toolu_d", None)], live=False)
        backstop = self.start_sentinel(g, self.sentinel_args(s, "--backstop"), base / "backstop.out")
        self.expect(bool(self.wait(lambda: self.entry(g, s["session_id"], "backstop").get("state") == "watching", 10)),
                    "the backstop did not register")
        proc = self.start_sentinel(g, self.sentinel_args(s), base / "sentinel.out")
        self.expect(self.armed(g, s["session_id"]), "the sentinel did not register")
        jsonl(s["run_dir"] / "agent-a0.jsonl", [{"type": "user", "timestamp": iso(time.time() - 900)},
                                                 assistant(OPUS, time.time() - 898),
                                                 limit_death(time.time() - 5, time.time() + 2 * HOUR)])
        self.record(s, "failed")
        self.expect(bool(self.wait(lambda: proc.poll() is not None, 30)), "the sentinel did not wake the session")
        woke = float(self.entry(g, s["session_id"]).get("exited_at") or time.time())
        with open(s["transcript"], "a") as f:                  # the wake-up turn dies on the old account
            f.write(json.dumps(limit_death(woke + 1, time.time() + 2 * HOUR)) + "\n")
        self.expect(bool(self.wait(lambda: backstop.poll() is not None, 30)), "the backstop did not wake the session")
        report = (base / "backstop.out").read_text()
        self.expect(f"{s['session_id']}.report.txt" in report and "--backstop" in report,
                    "the backstop's report does not point at the sentinel's report and its own re-arm")
        self.arm_from(g, s, (g / "sentinels" / f"{s['session_id']}.report.txt").read_text(), base / "next.out")
        self.arm_from(g, s, report, base / "next-backstop.out", backstop=True)
        m = re.search(r'Workflow\(\{scriptPath: "([^"]+)", resumeFromRunId: "([^"]+)"',
                      (g / "sentinels" / f"{s['session_id']}.report.txt").read_text())
        self.expect(m is not None, "the sentinel's report has no resume call")
        resume = {"scriptPath": m.group(1), "resumeFromRunId": m.group(2), "args": {"batch": 1}}
        self.expect(self.decide(g, self.payload(s, "Workflow", resume, "toolu_rbs")) is None,
                    "the resume was refused after the backstop's wake-up")
        return "the wake-up turn died; the backstop woke the session again; re-armed both; resume allowed"

    # --- the real check ---------------------------------------------------------------------
    def real_check(self, cswap_dir: Path, claude_bin: str, session_dir: Path, run_id: str, wait_s: float) -> str:
        base = self.place("real_check")
        guard = base / "guard"
        guard.mkdir()
        bins = base / "bin"
        bins.mkdir()
        (bins / "cswap").write_text(FAKE_CSWAP % {"cswap_dir": str(base / "no-such-cswap-dir")})
        (bins / "cswap").chmod(0o755)
        (guard / "config.json").write_text(json.dumps({
            "never_idle": True, "auto_resume": False, "guard_switch": False, "cswap_bin": str(bins / "cswap"),
            "claude_bin": claude_bin, "cswap_dir": str(cswap_dir), "sentinel_poll_seconds": 2,
            "workflow_probe_stale_seconds": 0,            # exactly one real probe: the sentinel's
            "sentinel_pickup_seconds": 0, "workflow_threshold": 0.88, "workflow_pause_lead_seconds": 120,
            "sentinel_quiet_seconds": 1, "sentinel_backstop": False,
            # (c) allows a launch no runtime starts here: its claim must not hold the wake of (b) for 120 s
            "workflow_claim_seconds": 1}))
        env = dict(os.environ, CLAUDE_USAGE_GUARD_DIR=str(guard))
        env.pop("CLAUDE_USAGE_GUARD_CSWAP_DIR", None)
        room = subprocess.run([sys.executable, str(HERE / "room.py"), "--json"], capture_output=True, text=True,
                              env=env, timeout=60)
        self.expect(room.returncode == 0, f"room.py --json failed: {room.stderr.strip()[:300]}")
        data = json.loads(room.stdout)
        lines = ["(a) " + "; ".join(f"account {a['number']}{' (active)' if a['active'] else ''}: room {a['room']}"
                                    for a in data["accounts"]) + f"; daemon {(data.get('daemon') or {}).get('mode')}"]
        sdir = base / "projects" / "-real" / session_dir.name
        (sdir / "workflows").mkdir(parents=True)
        src_run = session_dir / "subagents" / "workflows" / run_id
        self.expect(src_run.is_dir(), f"no run dir {src_run}")
        shutil.copytree(src_run, sdir / "subagents" / "workflows" / run_id)
        shutil.copy2(session_dir / "workflows" / f"{run_id}.json", sdir / "workflows" / f"{run_id}.json")
        parent_src = session_dir.parent / f"{session_dir.name}.jsonl"
        with open(parent_src, "rb") as f:
            f.seek(0, os.SEEK_END)
            start = max(0, f.tell() - 262144)
            f.seek(start)
            tail = f.read()
        if start > 0:
            tail = tail.split(b"\n", 1)[-1]                 # drop the cut first line
        (sdir.parent / f"{sdir.name}.jsonl").write_bytes(tail)
        old = time.time() - 6 * HOUR
        for p in (sdir / "subagents" / "workflows" / run_id).rglob("*"):
            os.utime(p, (old, old))
        s = {"session_id": sdir.name, "session_dir": str(sdir), "transcript": str(sdir.parent / f"{sdir.name}.jsonl"),
             "run_id": run_id}
        wf = {"script": "export const meta = {name: 'real-check'}"}

        def decide_real(payload: str):
            proc = subprocess.run([sys.executable, str(self.gate)], input=payload, capture_output=True, text=True,
                                  env=env, timeout=30)
            out = proc.stdout.strip()
            return None if not out else json.loads(out)["hookSpecificOutput"]["permissionDecisionReason"]

        reason = decide_real(self.payload(s, "Workflow", wf)) or ""
        self.expect("# usage-guard-sentinel" in reason, "(c) a real-shaped Workflow call was allowed without a sentinel")
        out = base / "sentinel.out"
        f = open(out, "w")
        proc = subprocess.Popen([sys.executable, *self.sentinel_args(s)], stdout=f, stderr=subprocess.STDOUT,
                                stdin=subprocess.DEVNULL, env=env)
        self.procs.append(proc)
        self.expect(bool(self.wait(lambda: self.entry(guard, s["session_id"]).get("state") == "watching", 15)),
                    "(b) the sentinel did not register")
        allowed = decide_real(self.payload(s, "Workflow", wf))
        headroom = allowed is not None and ("headroom" in allowed or allowed.startswith("usage-guard: PAUSED"))
        lines.append("(c) Workflow refused without a sentinel; " + (
            "allowed with one" if allowed is None else
            "with one: SKIPPED - the real active account has no room for a launch now" if headroom else
            f"refused with one: {allowed[:160]}"))
        rec = sdir / "workflows" / f"{run_id}.json"
        os.utime(rec, None)
        woke = self.wait(lambda: proc.poll() is not None, wait_s, 1.0)
        if not woke:
            proc.terminate()
            entry = self.entry(guard, s["session_id"])
            lines.append(f"(b) SKIPPED: no wake within {wait_s:.0f} s - {entry.get('note') or entry.get('state')}")
        else:
            report = out.read_text()
            why = [ln.strip() for ln in report.splitlines() if "died on" in ln or ln.startswith("- run")]
            self.expect(proc.returncode == 0 and "WAKE UP" in report, f"(b) the sentinel exited {proc.returncode}")
            lines.append("(b) woke with one real probe: " + " | ".join(why[:3]))
        switches = [c for c in (json.loads(x)["argv"] for x in (bins / "cswap_calls.jsonl").read_text().splitlines())
                    if c[:1] == ["switch"]] if (bins / "cswap_calls.jsonl").exists() else []
        self.expect(not switches, f"the real check invoked cswap switch {switches}")
        lines.append("switch invocations: 0")
        self.expect(allowed is None or headroom, "(c) the Workflow call was refused with a live sentinel")
        return "\n      ".join(lines)

    # --- running ----------------------------------------------------------------------------
    def cleanup(self) -> None:
        for p in self.procs:
            if p.poll() is None:
                p.terminate()
                try:
                    p.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    p.kill()
        for entry in self.scratch.rglob("sentinels/*.json"):
            try:
                pid = int(json.loads(entry.read_text()).get("pid") or 0)
            except (ValueError, OSError):
                continue
            try:
                if pid > 1 and "run_sentinel.py" in subprocess.run(["ps", "-o", "command=", "-p", str(pid)],
                                                                   capture_output=True, text=True).stdout:
                    os.kill(pid, signal.SIGTERM)
            except OSError:
                pass

    def run(self, scenarios: list) -> int:
        failed = 0
        for name, fn in scenarios:
            t0 = time.time()
            try:
                proof = fn()
                print(f"PASS  {name} ({time.time() - t0:.0f} s): {proof}")
            except Fail as exc:
                failed += 1
                print(f"FAIL  {name}: {exc}")
            except Exception as exc:  # noqa: BLE001 - a broken scenario is a failed one
                failed += 1
                print(f"FAIL  {name}: {type(exc).__name__}: {exc}")
            sys.stdout.flush()
        self.cleanup()
        return 1 if failed else 0


def main(argv: list) -> int:
    def arg(name: str, default=None):
        idx = [i for i, a in enumerate(argv) if a == name and i + 1 < len(argv)]
        return argv[idx[-1] + 1] if idx else default

    scratch = arg("--scratch")
    if not scratch:
        print(__doc__)
        return 2
    scratch = Path(scratch).resolve()
    if scratch.exists() and any(scratch.iterdir()) and not (scratch / MARKER).exists():
        print(f"refusing to use {scratch}: not empty and not a drill scratch dir")
        return 2
    scratch.mkdir(parents=True, exist_ok=True)
    (scratch / MARKER).write_text("never_idle_drill scratch\n")
    default_gate = SCRATCH_OVERLAY / "gate.py" if (SCRATCH_OVERLAY / "gate.py").exists() else HERE / "gate.py"
    gate = Path(arg("--gate", str(default_gate))).resolve()
    if "never_idle_decide" not in gate.read_text():
        print(f"{gate} has no never-idle path")
        return 2
    drill = Drill(scratch, gate, "--keep" in argv)
    print(f"gate under test: {gate}")
    scenarios = [("1 trap of 2026-10-11", drill.s1_trap), ("2 five-hour line, standby, cooldown", drill.s2_line_and_cooldown),
                 ("3 fight with the cswap daemon", drill.s3_fight),
                 ("4 sentinel and backstop required, one run at a time", drill.s4_sentinel_and_one_run),
                 ("5 batch cap", drill.s5_batch), ("6 hard ceiling keeps results", drill.s6_hard_keeps_results),
                 ("7 end-to-end wake with a switch", drill.s7_wake_with_switch),
                 ("8 all exhausted, the first reset wakes", drill.s8_all_exhausted),
                 ("11 2026-10-11 07:11, two runs", drill.s11_0711_two_runs),
                 ("12 a dead wake-up turn, the backstop", drill.s12_backstop),
                 ("9 messages", drill.s9_messages), ("10 hook python compiles every module", drill.s10_compile)]
    if "--only-real-check" in argv:
        scenarios = []
    if "--real-check" in argv or "--only-real-check" in argv:
        def live(key: str, fallback: str) -> str:
            """The live guard config's value (read only when the flag is not given)."""
            try:
                return json.loads(Path("~/.claude/usage-guard/config.json").expanduser().read_text()).get(key) or fallback
            except (OSError, ValueError):
                return fallback

        cswap_dir = Path(arg("--real-cswap-dir") or live("cswap_dir", "~/.claude-swap-backup")).expanduser()
        claude_bin = arg("--real-claude-bin") or live("claude_bin", "claude")
        if not (arg("--real-session-dir") and arg("--real-run-id")):
            print("the real check needs --real-session-dir (a session's folder under ~/.claude/projects) and "
                  "--real-run-id (a finished workflow run of that session)")
            return 2
        session_dir = Path(arg("--real-session-dir")).expanduser()
        run_id = arg("--real-run-id")
        wait_s = float(arg("--real-wait", "120"))
        scenarios.append(("real check (read-only, cannot switch)",
                          lambda: drill.real_check(cswap_dir, claude_bin, session_dir, run_id, wait_s)))
    return drill.run(scenarios)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
