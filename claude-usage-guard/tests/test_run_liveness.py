"""A run with no end record: dead or alive is decided by its hosting process, not by a clock.

Owner, 2026-10-28, after the Mac kernel-panicked and rebooted mid-run: the gate refused to resume the
dead run for two hours ("may still be running", sentinel_stale_run_seconds). A workflow runs inside
the Claude Code process that launched it, so:
  - a run that last wrote before the machine booted is dead: its resume goes through at once;
  - a run whose hosting process is gone is dead: its resume goes through at once;
  - a run whose hosting process is alive may still be inside a long tool call however quiet it is:
    its resume is refused even past sentinel_stale_run_seconds;
  - a pid that now belongs to another process (its start time differs) is not the host;
  - only a run whose host is unknown falls back to sentinel_stale_run_seconds (test_never_idle_r2_gate F3);
  - the gate records the hosting process when it lets a Workflow call through.

Real gate as a subprocess, scratch guard dirs under tmp_path, real child processes as hosts, the boot
time pinned through CLAUDE_USAGE_GUARD_BOOT_TIME. No conditionals in tests.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from never_idle_lab import (  # noqa: F401 - reap is a fixture
    GATE,
    OPUS,
    env_for,
    gate_decision,
    output_of,
    payload,
    reap,
    run,
    start_sentinel,
    wait_for,
)
from never_idle_lab import append_entries, decide
from never_idle_r1_lab import add_run, agent_entries, fake_live_sentinel, guard_dir, new_session, rows_at, tool_result, write_jsonl
from never_idle_r2_lab import resumed_fan_out

pytestmark = pytest.mark.usefixtures("reap")

FRESH_BOTH = rows_at((10.0, 30.0), (10.0, 30.0))
QUICK = {"workflow_live_window_seconds": 1, "sentinel_stale_run_seconds": 2}


def started_at(pid: int) -> float:
    """The process's start time as ps reports it (seconds since the epoch)."""
    out = subprocess.run(["ps", "-o", "lstart=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
    return time.mktime(time.strptime(out, "%a %b %d %H:%M:%S %Y"))


def record_host(guard: Path, s: dict, run_id: str, pid: int, started: float) -> None:
    """The gate's record of the process that hosted run_id (what it writes when it lets the Workflow call through)."""
    (guard / "run_hosts.json").write_text(json.dumps({"hosts": [
        {"session_dir": s["session_dir"], "run_id": run_id, "pid": pid, "started": started, "at": time.time() - 600}]}))


def dead_pid() -> tuple[int, float]:
    proc = subprocess.Popen(["sleep", "1"])
    started = started_at(proc.pid)
    proc.wait()
    return proc.pid, started


def as_claude(tmp_path: Path, target: str) -> Path:
    """A program under the Claude Code process's name (a symlink: ps shows the name it was started by;
    a copied system binary hangs on macOS's code checks)."""
    fakebin = tmp_path / f"fakebin_{Path(target).name}"
    fakebin.mkdir(exist_ok=True)
    link = fakebin / "claude"
    link.symlink_to(target)
    return link


def claude_host(tmp_path: Path) -> subprocess.Popen:
    """A live process that looks like Claude Code to the guard."""
    return subprocess.Popen([str(as_claude(tmp_path, "/bin/sleep")), "120"])


def failing_ps(tmp_path: Path) -> dict:
    """An environment whose ps always fails (a stalled or broken ps), PATH first."""
    d = tmp_path / "badps"
    d.mkdir()
    (d / "ps").write_text("#!/bin/sh\nexit 1\n")
    (d / "ps").chmod(0o755)
    return {"PATH": f"{d}:{os.environ['PATH']}"}


def counting_ps(tmp_path: Path) -> tuple[dict, Path]:
    """An environment whose ps logs each call and then runs the real one."""
    d = tmp_path / "countps"
    d.mkdir()
    log = tmp_path / "ps_calls.log"
    (d / "ps").write_text(f"#!/bin/sh\necho \"$*\" >> '{log}'\nexec /bin/ps \"$@\"\n")
    (d / "ps").chmod(0o755)
    return {"PATH": f"{d}:{os.environ['PATH']}"}, log


def gate_without_a_claude_ancestor(guard: Path, stdin_text: str, tmp_path: Path) -> str:
    """Run the gate detached (its parent gone, re-parented to launchd), so it finds no Claude Code
    ancestor - as for a session process the guard cannot identify. Returns its stdout."""
    stdin = tmp_path / "detached_in.json"
    out = tmp_path / "detached_out.txt"
    done = tmp_path / "detached_done"
    stdin.write_text(stdin_text)
    subprocess.Popen(["/bin/sh", "-c", f"( '{sys.executable}' '{GATE}' < '{stdin}' > '{out}'; touch '{done}' ) &"],
                     env=env_for(guard)).wait()
    assert wait_for(done.exists, 30)
    return out.read_text()


def resume_reason(guard: Path, s: dict, run: dict, env: dict | None = None) -> str | None:
    tool_input = {"scriptPath": run["script_path"], "resumeFromRunId": run["run_id"]}
    return gate_decision(run_gate(guard, payload(s, "Workflow", tool_input), env))


def run_gate(guard: Path, stdin: str, env: dict | None = None):
    return run(GATE, stdin, guard, extra_env=env)


class TestARunThatLastWroteBeforeTheMachineBooted:
    def test_its_resume_goes_through_at_once(self, tmp_path):
        guard = guard_dir(tmp_path, 10.0, 30.0, rows=FRESH_BOTH, cfg_extra={"workflow_live_window_seconds": 1})
        s = new_session(tmp_path)
        wf = add_run(s, "wf_crashed", [{"id": "a0", "model": OPUS}], status=None)
        time.sleep(1.5)
        fake_live_sentinel(guard, s)
        booted = {"CLAUDE_USAGE_GUARD_BOOT_TIME": str(time.time())}
        assert resume_reason(guard, s, wf, booted) is None

    def test_control_a_run_that_wrote_after_the_boot_is_still_refused(self, tmp_path):
        guard = guard_dir(tmp_path, 10.0, 30.0, rows=FRESH_BOTH, cfg_extra={"workflow_live_window_seconds": 1})
        s = new_session(tmp_path)
        booted = {"CLAUDE_USAGE_GUARD_BOOT_TIME": str(time.time() - 3600)}
        wf = add_run(s, "wf_long", [{"id": "a0", "model": OPUS}], status=None)
        time.sleep(1.5)
        fake_live_sentinel(guard, s)
        assert "may still be running" in (resume_reason(guard, s, wf, booted) or "")


class TestARunWhoseHostingProcessIsGone:
    def test_its_resume_goes_through_at_once(self, tmp_path):
        guard = guard_dir(tmp_path, 10.0, 30.0, rows=FRESH_BOTH, cfg_extra={"workflow_live_window_seconds": 1})
        s = new_session(tmp_path)
        wf = add_run(s, "wf_orphan", [{"id": "a0", "model": OPUS}], status=None)
        time.sleep(1.5)
        fake_live_sentinel(guard, s)
        pid, started = dead_pid()
        record_host(guard, s, "wf_orphan", pid, started)
        assert resume_reason(guard, s, wf) is None

    def test_a_pid_now_used_by_another_process_is_not_its_host(self, tmp_path):
        guard = guard_dir(tmp_path, 10.0, 30.0, rows=FRESH_BOTH, cfg_extra={"workflow_live_window_seconds": 1})
        s = new_session(tmp_path)
        wf = add_run(s, "wf_orphan", [{"id": "a0", "model": OPUS}], status=None)
        time.sleep(1.5)
        fake_live_sentinel(guard, s)
        other = subprocess.Popen(["sleep", "120"])
        record_host(guard, s, "wf_orphan", other.pid, started_at(other.pid) - 3600)
        assert resume_reason(guard, s, wf) is None
        other.kill()


class TestARunWhoseHostingProcessIsAlive:
    def test_its_resume_is_refused_even_past_the_stale_window(self, tmp_path):
        guard = guard_dir(tmp_path, 10.0, 30.0, rows=FRESH_BOTH, cfg_extra=QUICK)
        s = new_session(tmp_path)
        wf = add_run(s, "wf_long_call", [{"id": "a0", "model": OPUS}], status=None)
        host = claude_host(tmp_path)
        record_host(guard, s, "wf_long_call", host.pid, started_at(host.pid))
        time.sleep(3.0)                                                     # past sentinel_stale_run_seconds
        fake_live_sentinel(guard, s)
        reason = resume_reason(guard, s, wf) or ""
        host.kill()
        assert ("wf_long_call" in reason, "may still be running" in reason) == (True, True), reason

    def test_it_blocks_a_new_launch_of_the_same_session_past_the_stale_window(self, tmp_path):
        guard = guard_dir(tmp_path, 10.0, 30.0, rows=FRESH_BOTH, cfg_extra=QUICK)
        s = new_session(tmp_path)
        add_run(s, "wf_long_call", [{"id": "a0", "model": OPUS}], status=None)
        host = claude_host(tmp_path)
        record_host(guard, s, "wf_long_call", host.pid, started_at(host.pid))
        time.sleep(3.0)
        fake_live_sentinel(guard, s)
        reason = gate_decision(run_gate(guard, payload(s, "Workflow", {"script": "export const meta = {name: 'x'}"}))) or ""
        host.kill()
        assert ("wf_long_call" in reason, "may still be running" in reason) == (True, True), reason


class TestTheGateRecordsTheHostingProcess:
    def test_a_workflow_call_it_lets_through_records_the_claude_process_that_made_it(self, tmp_path):
        guard = guard_dir(tmp_path, 10.0, 30.0, rows=FRESH_BOTH)
        s = new_session(tmp_path)
        fake_live_sentinel(guard, s)
        fakebin = tmp_path / "fakebin"
        fakebin.mkdir()
        claude = fakebin / "claude"                         # a shell under the Claude Code process's name
        claude.symlink_to("/bin/bash")                      # (a copied system binary hangs on macOS's code checks)
        stdin = tmp_path / "payload.json"
        stdin.write_text(payload(s, "Workflow", {"script": "export const meta = {name: 'x'}"}))
        proc = subprocess.Popen([str(claude), "-c", f"'{sys.executable}' '{GATE}' < '{stdin}'; true"],
                                env=env_for(guard), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        out, err = proc.communicate(timeout=30)
        hosts = json.loads((guard / "run_hosts.json").read_text())["hosts"]
        assert gate_decision(subprocess.CompletedProcess([], proc.returncode, out, err)) is None, out + err
        assert [(h["pid"], h["session_dir"]) for h in hosts] == [(proc.pid, s["session_dir"])]


class TestTheSentinelSeesADeadRunAsEnded:
    def test_a_run_that_crashed_with_the_machine_wakes_the_session_without_the_stale_window(self, tmp_path):
        guard = guard_dir(tmp_path, 10.0, 30.0, rows=FRESH_BOTH, cfg_extra={"workflow_live_window_seconds": 1})
        s = new_session(tmp_path)
        add_run(s, "wf_crashed", [{"id": "a0", "model": OPUS}], status=None)
        time.sleep(1.5)
        booted = {"CLAUDE_USAGE_GUARD_BOOT_TIME": str(time.time())}
        proc = start_sentinel(guard, s, "--resume", "wf_crashed", extra_env=booted)
        woke = wait_for(lambda: proc.poll() is not None, 25)
        assert (bool(woke), "WAKE UP" in output_of(proc), "wf_crashed" in output_of(proc)) == (True, True, True), \
            output_of(proc)

    def test_control_a_quiet_run_of_a_live_host_keeps_the_sentinel_waiting(self, tmp_path):
        guard = guard_dir(tmp_path, 10.0, 30.0, rows=FRESH_BOTH, cfg_extra=QUICK)
        s = new_session(tmp_path)
        add_run(s, "wf_long_call", [{"id": "a0", "model": OPUS}], status=None)
        host = claude_host(tmp_path)
        record_host(guard, s, "wf_long_call", host.pid, started_at(host.pid))
        proc = start_sentinel(guard, s)
        woke = wait_for(lambda: proc.poll() is not None, 10)
        host.kill()
        assert not woke, output_of(proc)


# --- verification round 1: what the four lenses found ---------------------------------------

def add_host_row(guard: Path, row: dict) -> None:
    p = guard / "run_hosts.json"
    rows = json.loads(p.read_text())["hosts"] if p.exists() else []
    p.write_text(json.dumps({"hosts": rows + [row]}))


class TestAResumeThatNeverStarted:
    def test_does_not_make_a_dead_run_alive_while_its_caller_lives(self, tmp_path):
        guard = guard_dir(tmp_path, 10.0, 30.0, rows=FRESH_BOTH, cfg_extra={"workflow_live_window_seconds": 1})
        s = new_session(tmp_path)
        wf = add_run(s, "wf_orphan", [{"id": "a0", "model": OPUS}], status=None)
        time.sleep(1.5)
        fake_live_sentinel(guard, s)
        pid, started = dead_pid()
        record_host(guard, s, "wf_orphan", pid, started)
        caller = claude_host(tmp_path)                     # the window that called the resume lives on
        add_host_row(guard, {"session_dir": s["session_dir"], "run_id": "wf_orphan", "pid": caller.pid,
                             "started": started_at(caller.pid), "at": time.time()})   # its launch failed: no activity after
        reason = resume_reason(guard, s, wf)
        caller.kill()
        assert reason is None, reason


class TestAPsThatFails:
    def test_a_live_host_is_not_judged_gone(self, tmp_path):
        guard = guard_dir(tmp_path, 10.0, 30.0, rows=FRESH_BOTH, cfg_extra=QUICK)
        s = new_session(tmp_path)
        wf = add_run(s, "wf_long_call", [{"id": "a0", "model": OPUS}], status=None)
        host = claude_host(tmp_path)
        record_host(guard, s, "wf_long_call", host.pid, started_at(host.pid))
        time.sleep(3.0)
        fake_live_sentinel(guard, s)
        reason = resume_reason(guard, s, wf, failing_ps(tmp_path)) or ""
        host.kill()
        assert ("wf_long_call" in reason, "may still be running" in reason) == (True, True), reason


class TestAResumeWhoseHostCannotBeIdentified:
    def test_the_earlier_incarnations_dead_host_no_longer_decides(self, tmp_path):
        guard = guard_dir(tmp_path, 10.0, 30.0, rows=FRESH_BOTH,                # the launch claim lapses at once
                          cfg_extra={"workflow_live_window_seconds": 1, "workflow_claim_seconds": 1})
        s = new_session(tmp_path)
        wf = add_run(s, "wf_resumed", [{"id": "a0", "model": OPUS}], status=None)
        time.sleep(1.5)
        fake_live_sentinel(guard, s)
        pid, started = dead_pid()
        record_host(guard, s, "wf_resumed", pid, started)                 # the first incarnation's host died
        tool_input = {"scriptPath": wf["script_path"], "resumeFromRunId": "wf_resumed"}
        first = gate_without_a_claude_ancestor(guard, payload(s, "Workflow", tool_input), tmp_path)
        time.sleep(1.2)
        (wf["run_dir"] / "agent-a1.jsonl").write_text("{}\n")                # the new incarnation is working
        time.sleep(1.5)
        reason = resume_reason(guard, s, wf) or ""
        assert (first.strip(), "may still be running" in reason) == ("", True), reason


class TestAReusedPid:
    def test_a_live_process_that_is_not_claude_code_is_not_the_host(self, tmp_path):
        guard = guard_dir(tmp_path, 10.0, 30.0, rows=FRESH_BOTH, cfg_extra=QUICK)
        s = new_session(tmp_path)
        wf = add_run(s, "wf_orphan", [{"id": "a0", "model": OPUS}], status=None)
        other = subprocess.Popen(["sleep", "120"])                          # same start time, another program
        record_host(guard, s, "wf_orphan", other.pid, started_at(other.pid))
        time.sleep(3.0)
        fake_live_sentinel(guard, s)
        reason = resume_reason(guard, s, wf)
        other.kill()
        assert reason is None, reason


class TestTheRefusalText:
    def test_names_the_live_host_and_promises_no_time(self, tmp_path):
        guard = guard_dir(tmp_path, 10.0, 30.0, rows=FRESH_BOTH, cfg_extra=QUICK)
        s = new_session(tmp_path)
        wf = add_run(s, "wf_long_call", [{"id": "a0", "model": OPUS}], status=None)
        host = claude_host(tmp_path)
        record_host(guard, s, "wf_long_call", host.pid, started_at(host.pid))
        time.sleep(3.0)
        fake_live_sentinel(guard, s)
        reason = resume_reason(guard, s, wf) or ""
        host.kill()
        assert (f"process {host.pid}" in reason, "let through from" in reason) == (True, False), reason


class TestAnotherSessionsRunWithALiveHost:
    def test_blocks_a_launch_even_when_that_sessions_registered_process_is_gone(self, tmp_path):
        guard = guard_dir(tmp_path, 10.0, 30.0, rows=FRESH_BOTH, cfg_extra=QUICK)
        other = new_session(tmp_path, session_id="sess-other")
        add_run(other, "wf_elsewhere", [{"id": "a0", "model": OPUS}], status=None)
        host = claude_host(tmp_path)                       # e.g. the watcher's 'claude --resume' fork runs it
        record_host(guard, other, "wf_elsewhere", host.pid, started_at(host.pid))
        gone, _ = dead_pid()
        (guard / "sentinels").mkdir(parents=True, exist_ok=True)
        (guard / "sentinels" / "sess-other.json").write_text(json.dumps(
            {"pid": gone, "session_id": "sess-other", "session_dir": other["session_dir"], "state": "watching",
             "session_pid": gone, "heartbeat_at": time.time(), "started_at": time.time() - 60}))
        time.sleep(3.0)
        s = new_session(tmp_path)
        fake_live_sentinel(guard, s)
        reason = gate_decision(run_gate(guard, payload(s, "Workflow", {"script": "export const meta = {name: 'x'}"}))) or ""
        host.kill()
        assert "wf_elsewhere" in reason, reason


class TestTheCostOfTheCheck:
    def test_many_runs_of_one_live_host_cost_one_ps_lookup_per_gate_call(self, tmp_path):
        guard = guard_dir(tmp_path, 10.0, 30.0, rows=FRESH_BOTH, cfg_extra={"workflow_live_window_seconds": 1})
        s = new_session(tmp_path)
        host = claude_host(tmp_path)
        started = started_at(host.pid)
        runs = [add_run(s, f"wf_{i:02d}", [{"id": "a0", "model": OPUS}], status=None) for i in range(30)]
        for wf in runs:
            add_host_row(guard, {"session_dir": s["session_dir"], "run_id": wf["run_id"], "pid": host.pid,
                                 "started": started, "at": time.time() - 600})
        time.sleep(1.5)
        fake_live_sentinel(guard, s)
        env, log = counting_ps(tmp_path)
        run_gate(guard, payload(s, "Workflow", {"script": "export const meta = {name: 'x'}"}), env)
        host.kill()
        lookups = [line for line in log.read_text().splitlines() if "lstart" in line]
        assert len(lookups) <= 1, lookups


class TestTheSentinelSeesARunWhoseHostDiedAsEnded:
    def test_a_watched_run_whose_host_exits_wakes_the_session_without_a_limit_event(self, tmp_path):
        guard = guard_dir(tmp_path, 10.0, 30.0, rows=FRESH_BOTH, cfg_extra=QUICK)
        s = new_session(tmp_path)
        wf = add_run(s, "wf_forked", [{"id": "a0", "model": OPUS}], status=None)
        host = claude_host(tmp_path)                       # e.g. the watcher's 'claude --resume' fork runs it
        record_host(guard, s, "wf_forked", host.pid, started_at(host.pid))
        proc = start_sentinel(guard, s)
        (wf["run_dir"] / "agent-a0.jsonl").write_text("{}\n")      # it is live when the sentinel looks
        assert not wait_for(lambda: proc.poll() is not None, 5), output_of(proc)
        host.kill()
        host.wait()
        woke = wait_for(lambda: proc.poll() is not None, 25)
        assert (bool(woke), "wf_forked" in output_of(proc)) == (True, True), output_of(proc)


# --- verification round 2: hardening ----------------------------------------------------------

def resume_from_a_live_claude(guard: Path, s: dict, wf: dict, tool_use_id: str, tmp_path: Path) -> subprocess.Popen:
    """A Claude Code process that resumes wf through the gate and stays alive (the gate records it as the host)."""
    stdin = tmp_path / f"resume_{tool_use_id}.json"
    stdin.write_text(payload(s, "Workflow", {"scriptPath": wf["script_path"], "resumeFromRunId": wf["run_id"]},
                             tool_use_id=tool_use_id))
    out = tmp_path / f"resume_{tool_use_id}.out"
    proc = subprocess.Popen([str(as_claude(tmp_path, "/bin/bash")), "-c",
                             f"'{sys.executable}' '{GATE}' < '{stdin}' > '{out}'; sleep 60"], env=env_for(guard))
    hosts = guard / "run_hosts.json"
    assert wait_for(lambda: hosts.exists() and f'"pid": {proc.pid}' in hosts.read_text(), 30)
    return proc


class TestAResumedRunThatHasNotWrittenYet:
    def test_its_live_host_still_decides_after_the_launch_claim_lapses(self, tmp_path):
        guard = guard_dir(tmp_path, 10.0, 30.0, rows=FRESH_BOTH,
                          cfg_extra={"workflow_live_window_seconds": 1, "workflow_claim_seconds": 1})
        s = new_session(tmp_path)
        wf = add_run(s, "wf_r", [{"id": "a0", "model": OPUS}], status=None)
        time.sleep(1.5)
        fake_live_sentinel(guard, s)
        pid, started = dead_pid()
        record_host(guard, s, "wf_r", pid, started)                       # the first incarnation's host died
        caller = resume_from_a_live_claude(guard, s, wf, "toolu_resume1", tmp_path)
        append_entries(Path(s["main_transcript"]), tool_result("toolu_resume1", time.time(), False,
                                                               "Workflow launched in background."))
        time.sleep(2.5)                                                    # the claim lapsed; the run has not written
        reason = resume_reason(guard, s, wf) or ""
        caller.kill()
        assert ("wf_r" in reason, "may still be running" in reason) == (True, True), reason

    def test_control_a_resume_whose_call_failed_does_not_hold_the_run(self, tmp_path):
        guard = guard_dir(tmp_path, 10.0, 30.0, rows=FRESH_BOTH,
                          cfg_extra={"workflow_live_window_seconds": 1, "workflow_claim_seconds": 1})
        s = new_session(tmp_path)
        wf = add_run(s, "wf_r", [{"id": "a0", "model": OPUS}], status=None)
        time.sleep(1.5)
        fake_live_sentinel(guard, s)
        pid, started = dead_pid()
        record_host(guard, s, "wf_r", pid, started)
        caller = resume_from_a_live_claude(guard, s, wf, "toolu_resume1", tmp_path)
        append_entries(Path(s["main_transcript"]), tool_result("toolu_resume1", time.time(), True,
                                                               "Error: the workflow failed to launch"))
        time.sleep(2.5)
        reason = resume_reason(guard, s, wf)
        caller.kill()
        assert reason is None, reason


class TestACorruptHostRow:
    def test_an_out_of_range_pid_does_not_crash_the_gate(self, tmp_path):
        guard = guard_dir(tmp_path, 10.0, 30.0, rows=FRESH_BOTH, cfg_extra=QUICK)
        s = new_session(tmp_path)
        wf = add_run(s, "wf_quiet", [{"id": "a0", "model": OPUS}], status=None)
        record_host(guard, s, "wf_quiet", 2 ** 40, time.time() - 600)
        time.sleep(1.5)
        fake_live_sentinel(guard, s)
        proc = run_gate(guard, payload(s, "Workflow", {"scriptPath": wf["script_path"], "resumeFromRunId": "wf_quiet"}))
        assert proc.returncode == 0, proc.stderr[-800:]


# --- 2026-10-29: the agents of an incarnation whose host died ---------------------------------------------------
# wf46 failed and was resumed (its record is that failure's); the resumed incarnation's host, the VS Code
# window's Claude Code process, exited at 09:27 mid-agent, so nothing wrote a record and the agent's journal row
# stayed 'started'. The next resume (09:59, batch 1) was let through, and its first agent was refused as
# "number 2 in flight": the dead agent still counted, because the run's incarnation was dated by the old record.
# The resume the gate lets through starts a new incarnation: what started before it is not in flight.

def crashed_incarnation(guard: Path, s: dict, run_id: str, died: str | None = None) -> dict:
    """A run whose record is an earlier incarnation's failure, and whose resumed incarnation's host died
    mid-agent: the gate's host row for that resume names a gone process, the agent (b6) has a 'started'
    row and no result, and no record followed (died: the agent first died on that usage limit)."""
    now = time.time()
    wf = add_run(s, run_id, [{"id": "a0", "model": OPUS, "done": True}], status="failed")
    os.utime(wf["record"], (now - 300, now - 300))                     # the earlier incarnation's failure
    pid, started = dead_pid()
    add_host_row(guard, {"session_dir": s["session_dir"], "run_id": run_id, "pid": pid, "started": started,
                         "at": now - 240})                              # the resume that started the crashed one
    write_jsonl(wf["run_dir"] / "agent-b6.jsonl", agent_entries(now - 200, OPUS, ["toolu_b6"], died=died,
                                                                died_at=now - 100))
    journal = [{"type": "started", "key": f"v2:{run_id}:b6", "agentId": "b6", "label": "b6", "phase": "P"}]
    journal += [{"type": "failed", "key": f"v2:{run_id}:b6", "agentId": "b6"}] if died else []
    with open(wf["run_dir"] / "journal.jsonl", "a") as f:
        f.write("".join(json.dumps(row) + "\n" for row in journal))
    for p in [*wf["run_dir"].iterdir(), wf["run_dir"]]:
        os.utime(p, (now - 100, now - 100))                             # its host exited: quiet since
    return wf


def resume_with_batch(guard: Path, s: dict, wf: dict, batch: int) -> str | None:
    tool_input = {"scriptPath": wf["script_path"], "resumeFromRunId": wf["run_id"], "args": {"batch": batch}}
    reason = decide(guard, payload(s, "Workflow", tool_input, tool_use_id="toolu_wf"))
    append_entries(Path(s["main_transcript"]), tool_result("toolu_wf", time.time(), False,
                                                           "Workflow launched in background."))
    return reason


def agent_calls(guard: Path, s: dict, n: int) -> list:
    return [decide(guard, payload(s, "Bash", tool_use_id=f"toolu_n{i}")) for i in range(n)]


class TestTheAgentsOfAnIncarnationWhoseHostDied:
    def test_the_resumed_runs_first_agent_is_not_refused_as_a_second_one(self, tmp_path):
        guard = guard_dir(tmp_path, 10.0, 30.0, rows=FRESH_BOTH, cfg_extra={"workflow_live_window_seconds": 1})
        s = new_session(tmp_path)
        wf = crashed_incarnation(guard, s, "wf_b6")
        fake_live_sentinel(guard, s)
        resumed = resume_with_batch(guard, s, wf, 1)
        resumed_fan_out(s, "wf_b6", 1)
        assert (resumed, agent_calls(guard, s, 1)) == (None, [None])

    def test_its_limit_event_does_not_freeze_the_resumed_incarnation(self, tmp_path):
        guard = guard_dir(tmp_path, 10.0, 30.0, rows=FRESH_BOTH, cfg_extra={"workflow_live_window_seconds": 1})
        s = new_session(tmp_path)
        wf = crashed_incarnation(guard, s, "wf_b6", died="usage_limit_reached")
        fake_live_sentinel(guard, s)
        resumed = resume_with_batch(guard, s, wf, 1)
        resumed_fan_out(s, "wf_b6", 1)
        assert (resumed, agent_calls(guard, s, 1)) == (None, [None])

    def test_control_the_resumed_incarnations_own_agents_still_fill_its_batch(self, tmp_path):
        guard = guard_dir(tmp_path, 10.0, 30.0, rows=FRESH_BOTH, cfg_extra={"workflow_live_window_seconds": 1})
        s = new_session(tmp_path)
        wf = crashed_incarnation(guard, s, "wf_b6")
        fake_live_sentinel(guard, s)
        resumed = resume_with_batch(guard, s, wf, 1)
        resumed_fan_out(s, "wf_b6", 2)
        calls = agent_calls(guard, s, 2)
        assert (resumed, calls[0], "batch of 1" in (calls[1] or "")) == (None, None, True), calls
