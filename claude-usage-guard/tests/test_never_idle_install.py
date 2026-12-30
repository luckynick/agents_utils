"""install_never_idle.py: what the parent runs to switch the never-idle chain on, to point
cswap at it, to swap the scratch working copies into the live package atomically (only
when live still equals the copy's base) and to roll back. Fakes: cswap's CLI, and ps/pgrep
for the daemon checks."""
from __future__ import annotations

import hashlib
import json
import os
import sys
import time
from pathlib import Path

from never_idle_lab import INSTALL, UNDER_TEST, cswap_calls, cswap_row, make_fake_cswap, run, write_config, write_cswap


def install_guard(tmp_path: Path, cfg: dict | None = None) -> Path:
    guard = tmp_path / "guard"
    write_config(guard, cfg if cfg is not None else {"threshold": 0.9, "claude_bin": "/x/claude",
                                                     "workflow_threshold": 0.88})
    write_cswap(guard, "1", {"1": cswap_row(10.0, 20.0), "2": cswap_row(5.0, 30.0)}, settings={"model": "Fable"})
    return guard


def fake_ps(tmp_path: Path, pid: int | None, started: str) -> dict:
    """pgrep/ps fakes on PATH: the cswap auto daemon is `pid`, started at `started` (ps lstart format)."""
    d = tmp_path / "fake_ps_bin"
    d.mkdir(exist_ok=True)
    (d / "pgrep").write_text("#!/bin/sh\n" + (f"echo {pid}\n" if pid else "exit 1\n"))
    (d / "ps").write_text(f"#!/bin/sh\necho '{started}'\n")
    for name in ("pgrep", "ps"):
        (d / name).chmod(0o755)
    return {"PATH": f"{d}:{os.environ['PATH']}"}


class TestInstall:
    def test_switches_never_idle_on_and_keeps_the_owners_keys(self, tmp_path):
        guard = install_guard(tmp_path)
        assert run(INSTALL, "", guard, "--install").returncode == 0
        cfg = json.loads((guard / "config.json").read_text())
        assert (cfg["never_idle"], cfg["threshold"], cfg["claude_bin"], cfg["workflow_threshold"]) == (True, 0.9, "/x/claude", 0.88)
        assert (guard / "sentinels").is_dir()

    def test_dry_run_writes_nothing(self, tmp_path):
        guard = install_guard(tmp_path)
        before = (guard / "config.json").read_text()
        assert run(INSTALL, "", guard, "--install", "--dry-run").returncode == 0
        assert (guard / "config.json").read_text() == before and not (guard / "sentinels").exists()


class TestCswapSettings:
    def test_apply_cswap_runs_exactly_the_two_settings_and_keeps_the_running_daemons_view(self, tmp_path):
        guard = install_guard(tmp_path)
        cswap_bin, calls_log = make_fake_cswap(tmp_path, guard / "cswap")
        write_config(guard, {"cswap_bin": str(cswap_bin)})
        env = fake_ps(tmp_path, 4242, "Mon Oct  5 13:57:18 2026")
        assert run(INSTALL, "", guard, "--apply-cswap", extra_env=env).returncode == 0
        assert cswap_calls(calls_log) == [["config", "set", "autoswitch.threshold", "97"],
                                          ["config", "unset", "autoswitch.model"]]
        effective = json.loads((guard / "cswap_daemon.json").read_text())["effective"]
        assert (effective["threshold"], effective["models"]) == (90.0, ["Fable"])

    def test_restarted_daemon_retires_the_old_view(self, tmp_path):
        guard = install_guard(tmp_path)
        (guard / "cswap_daemon.json").write_text(json.dumps(
            {"effective": {"threshold": 90.0, "hysteresis": 10.0, "models": ["Fable"]}, "recorded_at": time.time() - 600}))
        later = time.strftime("%a %b %d %H:%M:%S %Y", time.localtime(time.time() - 60))
        assert run(INSTALL, "", guard, "--daemon-restarted", extra_env=fake_ps(tmp_path, 4243, later)).returncode == 0
        assert not (guard / "cswap_daemon.json").exists()

    def test_daemon_older_than_the_change_keeps_the_old_view(self, tmp_path):
        guard = install_guard(tmp_path)
        (guard / "cswap_daemon.json").write_text(json.dumps(
            {"effective": {"threshold": 90.0, "hysteresis": 10.0, "models": ["Fable"]}, "recorded_at": time.time() - 600}))
        earlier = time.strftime("%a %b %d %H:%M:%S %Y", time.localtime(time.time() - 3600))
        assert run(INSTALL, "", guard, "--daemon-restarted", extra_env=fake_ps(tmp_path, 4243, earlier)).returncode == 1
        assert (guard / "cswap_daemon.json").exists()


class TestCheck:
    def _check(self, guard: Path, package: Path = UNDER_TEST):
        settings = guard.parent / "settings.json"
        settings.write_text(json.dumps({"hooks": {"PreToolUse": [{"matcher": "*", "hooks": [
            {"type": "command", "command": f"python3 {package / 'gate.py'}", "timeout": 10}]}]}}))
        return run(INSTALL, "", guard, "--check", "--python", sys.executable, "--package", str(package),
                   "--settings", str(settings), timeout=120)

    def test_check_passes_on_an_installed_guard(self, tmp_path):
        guard = install_guard(tmp_path)
        run(INSTALL, "", guard, "--install")
        proc = self._check(guard)
        assert proc.returncode == 0, proc.stdout

    def test_check_fails_when_never_idle_is_off(self, tmp_path):
        guard = install_guard(tmp_path)
        proc = self._check(guard)
        assert proc.returncode == 1 and "never_idle" in proc.stdout

    def test_check_fails_on_a_package_whose_gate_predates_never_idle(self, tmp_path):
        guard = install_guard(tmp_path)
        run(INSTALL, "", guard, "--install")
        pkg = tmp_path / "pkg"
        pkg.mkdir()
        (pkg / "gate.py").write_text("# the gate of before 2026-10-12\n")
        proc = self._check(guard, pkg)
        assert proc.returncode == 1 and "gate.py" in proc.stdout


def sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def swap_tree(tmp_path: Path, live_gate: str = "# old gate\n") -> tuple[Path, Path]:
    pkg, scratch = tmp_path / "pkg", tmp_path / "scratch"
    (pkg / "tests").mkdir(parents=True)
    (scratch / "tests").mkdir(parents=True)
    old = {"gate.py": "# old gate\n", "resume_watcher.py": "# old watcher\n", "tests/test_guard.py": "# old tests\n"}
    for rel, text in old.items():
        (pkg / rel).write_text(text)
        (scratch / rel).write_text(text.replace("old", "new"))
    (pkg / "gate.py").write_text(live_gate)
    (scratch / "BASE.json").write_text(json.dumps({rel: sha(text) for rel, text in old.items()}))
    return pkg, scratch


class TestSwap:
    def _swap(self, tmp_path, pkg, scratch, *extra):
        return run(INSTALL, "", tmp_path / "guard", "--swap", "--package", str(pkg), "--scratch", str(scratch),
                   "--python", sys.executable, *extra)

    def test_swap_moves_every_working_copy_in(self, tmp_path):
        pkg, scratch = swap_tree(tmp_path)
        assert self._swap(tmp_path, pkg, scratch).returncode == 0
        assert [(pkg / r).read_text() for r in ("gate.py", "resume_watcher.py", "tests/test_guard.py")] == \
               ["# new gate\n", "# new watcher\n", "# new tests\n"]
        assert not (scratch / "gate.py").exists()

    def test_rollback_restores_what_was_live(self, tmp_path):
        pkg, scratch = swap_tree(tmp_path)
        self._swap(tmp_path, pkg, scratch)
        assert run(INSTALL, "", tmp_path / "guard", "--rollback", "--package", str(pkg), "--scratch",
                   str(scratch)).returncode == 0
        assert [(pkg / r).read_text() for r in ("gate.py", "resume_watcher.py", "tests/test_guard.py")] == \
               ["# old gate\n", "# old watcher\n", "# old tests\n"]

    def test_rollback_keeps_the_new_versions_as_working_copies_for_a_later_swap(self, tmp_path):
        pkg, scratch = swap_tree(tmp_path)
        self._swap(tmp_path, pkg, scratch)
        run(INSTALL, "", tmp_path / "guard", "--rollback", "--package", str(pkg), "--scratch", str(scratch))
        assert [(scratch / r).read_text() for r in ("gate.py", "resume_watcher.py", "tests/test_guard.py")] == \
               ["# new gate\n", "# new watcher\n", "# new tests\n"]
        assert self._swap(tmp_path, pkg, scratch).returncode == 0

    def test_swap_refuses_when_live_moved_away_from_the_base(self, tmp_path):
        pkg, scratch = swap_tree(tmp_path, live_gate="# old gate, edited by someone else\n")
        proc = self._swap(tmp_path, pkg, scratch)
        assert proc.returncode == 1 and "gate.py" in proc.stdout
        assert (pkg / "resume_watcher.py").read_text() == "# old watcher\n"

    def test_swap_refuses_a_copy_the_hooks_python_cannot_compile(self, tmp_path):
        pkg, scratch = swap_tree(tmp_path)
        (scratch / "gate.py").write_text("match x:\n    case 1: pass\n")
        proc = self._swap(tmp_path, pkg, scratch, "--python", "/usr/bin/python3")
        assert proc.returncode == 1 and (pkg / "gate.py").read_text() == "# old gate\n"
