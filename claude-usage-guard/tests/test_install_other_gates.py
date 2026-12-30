"""install.py beside other tools' hooks: it touches only the guard's own entry.

Another hook can also be a file named gate.py (the cold-cache gate of this repository is one). Installing the
guard next to it adds the guard's entry, and uninstalling the guard leaves the other one in place.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
INSTALL = HERE / "install.py"
OTHER = {"matcher": "Bash", "hooks": [{"type": "command", "command": 'python3 "/somewhere/cold-cache-gate/gate.py"',
                                       "timeout": 5}]}


def run_install(tmp_path: Path, *args: str) -> subprocess.CompletedProcess:
    env = {**os.environ, "CLAUDE_USAGE_GUARD_DIR": str(tmp_path / "guard")}
    return subprocess.run([sys.executable, str(INSTALL), "--settings", str(tmp_path / "settings.json"), *args],
                          capture_output=True, text=True, env=env)


def pre_tool_use(tmp_path: Path) -> list:
    return json.loads((tmp_path / "settings.json").read_text())["hooks"]["PreToolUse"]


def test_install_adds_the_guard_next_to_another_gate(tmp_path):
    (tmp_path / "settings.json").write_text(json.dumps({"hooks": {"PreToolUse": [OTHER]}}))
    assert run_install(tmp_path).returncode == 0
    entries = pre_tool_use(tmp_path)
    assert entries[0] == OTHER and len(entries) == 2
    assert str(HERE / "gate.py") in entries[1]["hooks"][0]["command"]
    assert run_install(tmp_path).returncode == 0          # a second install adds nothing
    assert len(pre_tool_use(tmp_path)) == 2


def test_uninstall_leaves_another_gate_in_place(tmp_path):
    (tmp_path / "settings.json").write_text(json.dumps({"hooks": {"PreToolUse": [OTHER]}}))
    assert run_install(tmp_path).returncode == 0
    assert run_install(tmp_path, "--uninstall").returncode == 0
    assert pre_tool_use(tmp_path) == [OTHER]


def test_an_install_from_an_older_folder_is_still_the_guards_own_entry(tmp_path):
    old = {"matcher": "*", "hooks": [{"type": "command", "command": 'python3 "/old/place/claude-usage-guard/gate.py"',
                                      "timeout": 10}]}
    (tmp_path / "settings.json").write_text(json.dumps({"hooks": {"PreToolUse": [old, OTHER]}}))
    assert run_install(tmp_path).returncode == 0
    assert pre_tool_use(tmp_path) == [old, OTHER]          # found, so not added twice
    assert run_install(tmp_path, "--uninstall").returncode == 0
    assert pre_tool_use(tmp_path) == [OTHER]
