"""Tests must not leave detached resume watchers running.

The gate starts resume_watcher.py detached (its own session) whenever it records a
pause with auto_resume on. A watcher started by a test sleeps toward the fixture's
fake reset and would then launch the configured claude_bin with a fake session id.
Each watcher writes <guard dir>/watcher.pid and logs 'watcher started (pid N)' to
<guard dir>/watcher.log, and every guard dir a test uses lives under its tmp_path.

- stop_this_tests_watchers (autouse): after each test, stop every watcher started
  under that test's tmp_path.
- pytest_sessionfinish: any watcher still alive under pytest's base temp dir fails
  the run (and is stopped), so a new leak cannot slip in unnoticed.

Also shared: claude_launcher, the compiled launcher the tmux tests run fake
Claude sessions through (test_rc_watcher.py, test_rc_drill.py).
"""
from __future__ import annotations

import os
import re
import subprocess
import time
from pathlib import Path

import pytest

WATCHER_PID_FILE = "watcher.pid"
WATCHER_LOG = "watcher.log"
PAUSED_SESSIONS = "paused_sessions.json"
STARTED = re.compile(r"watcher started \(pid (\d+)\)")
SPAWN_SETTLE_S = 3.0      # a detached watcher writes its traces within milliseconds
STOP_WAIT_S = 3.0


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def live_watchers(root: Path) -> list[tuple[Path, int]]:
    """(pidfile, pid) for every watcher pidfile under root whose process is alive."""
    alive = []
    for pidfile in root.rglob(WATCHER_PID_FILE):
        try:
            pid = int(pidfile.read_text().strip())
        except ValueError:
            continue
        if _alive(pid):
            alive.append((pidfile, pid))
    return alive


def _watcher_pids(root: Path) -> set[int]:
    pids = {pid for _, pid in live_watchers(root)}
    for log in root.rglob(WATCHER_LOG):
        pids.update(int(m) for m in STARTED.findall(log.read_text(errors="replace")))
    return {pid for pid in pids if _alive(pid)}


def _spawn_in_flight(root: Path) -> bool:
    """A pause was recorded (so a watcher may have been spawned) but its guard dir
    shows no watcher trace yet."""
    return any(not (p.parent / WATCHER_PID_FILE).exists() and not (p.parent / WATCHER_LOG).exists()
               for p in root.rglob(PAUSED_SESSIONS))


def stop_watchers(root: Path) -> list[int]:
    deadline = time.time() + SPAWN_SETTLE_S
    while _spawn_in_flight(root) and time.time() < deadline:
        time.sleep(0.05)
    pids = _watcher_pids(root)
    for pid in pids:
        try:
            os.kill(pid, 15)
        except OSError:
            pass
    deadline = time.time() + STOP_WAIT_S
    while any(_alive(pid) for pid in pids) and time.time() < deadline:
        time.sleep(0.05)
    return sorted(pids)


@pytest.fixture(autouse=True)
def stop_this_tests_watchers(tmp_path):
    yield
    stop_watchers(tmp_path)


LAUNCHER_C = r"""
#include <unistd.h>
#include <sys/wait.h>
int main(int argc, char **argv) {
    pid_t child = fork();
    if (child == 0) { execvp(argv[1], argv + 1); _exit(127); }
    int status;
    waitpid(child, &status, 0);
    return 0;
}
"""


@pytest.fixture(scope="session")
def claude_launcher(tmp_path_factory) -> Path:
    """bin/claude -> versions/2.1.999, a compiled launcher that runs its argv as a child.

    tmux names a pane after its process-group leader with symlinks resolved, so a
    fake session run through it shows up as "2.1.999", like the real native install."""
    d = tmp_path_factory.mktemp("rcw_launcher")
    (d / "versions").mkdir()
    (d / "bin").mkdir()
    src = d / "launcher.c"
    src.write_text(LAUNCHER_C)
    subprocess.run(["cc", "-o", str(d / "versions" / "2.1.999"), str(src)], check=True)
    link = d / "bin" / "claude"
    link.symlink_to(d / "versions" / "2.1.999")
    return link


def pytest_sessionfinish(session, exitstatus):
    factory = getattr(session.config, "_tmp_path_factory", None)
    if factory is None:
        return
    leaked = live_watchers(factory.getbasetemp())
    for _, pid in leaked:          # never leave them running, even when failing the run
        try:
            os.kill(pid, 15)
        except OSError:
            pass
    if leaked:
        lines = "\n".join(f"  pid {pid}: {pf.parent}" for pf, pid in leaked)
        session.config.pluginmanager.get_plugin("terminalreporter").write_line(
            f"\nLEAKED {len(leaked)} resume watcher(s) still running after the tests:\n{lines}", red=True)
        session.exitstatus = 1
