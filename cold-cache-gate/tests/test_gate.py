"""The gate as Claude Code runs it: a payload on stdin, a refusal on stdout or nothing."""
import json
import os
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
GATE = HERE / "gate.py"
INSTALL = HERE / "install.py"


def usage_line(tokens):
    return json.dumps({"message": {"usage": {"input_tokens": 10, "cache_creation_input_tokens": 0,
                                             "cache_read_input_tokens": tokens}}}) + "\n"


def run(payload, home, raw=None):
    env = {**os.environ, "COLD_CACHE_GATE_DIR": str(home)}
    env.pop("BASH_DEFAULT_TIMEOUT_MS", None)
    done = subprocess.run([sys.executable, str(GATE)], input=raw if raw is not None else json.dumps(payload),
                          capture_output=True, text=True, env=env)
    assert done.returncode == 0 and done.stderr == ""
    return json.loads(done.stdout)["hookSpecificOutput"] if done.stdout.strip() else None


def call(tmp_path, tokens=200000, agent="a1b2c3", **tool_input):
    """A Bash call of an agent whose last request held `tokens` tokens."""
    transcript = tmp_path / "agent.jsonl"
    transcript.write_text(usage_line(tokens))
    payload = {"tool_name": "Bash", "session_id": "s", "agent_type": "general-purpose",
               "agent_transcript_path": str(transcript),
               "tool_input": {"command": "pytest", "timeout": 600000, **tool_input}}
    if agent:
        payload["agent_id"] = agent
    return payload


def test_a_long_call_of_a_large_agent_is_refused_and_told_both_ways_out(tmp_path):
    out = run(call(tmp_path), tmp_path / "home")
    assert out["permissionDecision"] == "deny"
    assert "timeout 270000 or less" in out["permissionDecisionReason"]
    assert "run_in_background: true" in out["permissionDecisionReason"]
    row = json.loads((tmp_path / "home" / "gate.log").read_text())
    assert row["did"] == "refused" and row["context_tokens"] == 200010 and row["timeout_s"] == 600


def test_the_main_conversation_is_never_refused(tmp_path):
    assert run(call(tmp_path, agent=None), tmp_path / "home") is None


def test_a_call_within_the_limit_passes(tmp_path):
    assert run(call(tmp_path, timeout=270000), tmp_path / "home") is None
    assert run(call(tmp_path, timeout=None), tmp_path / "home") is None      # the usual 2 minutes


def test_a_call_in_the_background_passes(tmp_path):
    assert run(call(tmp_path, run_in_background=True), tmp_path / "home") is None


def test_an_agent_with_a_small_context_passes(tmp_path):
    assert run(call(tmp_path, tokens=5000), tmp_path / "home") is None
    assert not (tmp_path / "home" / "gate.log").exists()


def test_the_test_words_judge_a_small_agent_as_a_large_one(tmp_path):
    out = run(call(tmp_path, tokens=5000, command="sleep 1 # cold-cache-test"), tmp_path / "home")
    assert out["permissionDecision"] == "deny"


def test_the_ok_words_let_a_call_through_and_leave_a_line(tmp_path):
    assert run(call(tmp_path, command="pytest # cold-cache-ok"), tmp_path / "home") is None
    assert "cold-cache-ok" in (tmp_path / "home" / "gate.log").read_text()


def test_an_agent_whose_transcript_is_not_found_is_refused(tmp_path):
    payload = call(tmp_path)
    payload["agent_transcript_path"] = str(tmp_path / "missing.jsonl")
    assert run(payload, tmp_path / "home")["permissionDecision"] == "deny"


def test_the_off_file_lets_everything_through(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    (home / "off").touch()
    assert run(call(tmp_path), home) is None


def test_config_changes_the_limit(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    (home / "config.json").write_text(json.dumps({"limit_ms": 600000}))
    assert run(call(tmp_path), home) is None
    assert run(call(tmp_path, timeout=600001), home)["permissionDecision"] == "deny"


def test_other_tools_and_broken_input_pass(tmp_path):
    payload = call(tmp_path)
    payload["tool_name"] = "Read"
    assert run(payload, tmp_path / "home") is None
    assert run(None, tmp_path / "home", raw="not json") is None
    assert run(None, tmp_path / "home", raw="") is None


def install(tmp_path, *args):
    env = {**os.environ, "COLD_CACHE_GATE_DIR": str(tmp_path / "home")}
    return subprocess.run([sys.executable, str(INSTALL), "--settings", str(tmp_path / "settings.json"), *args],
                          capture_output=True, text=True, env=env)


def test_install_adds_one_entry_and_keeps_the_rest(tmp_path):
    settings = tmp_path / "settings.json"
    before = {"model": "opus", "hooks": {"PreToolUse": [{"matcher": "*", "hooks": [{"type": "command",
                                                                                   "command": "other"}]}]}}
    settings.write_text(json.dumps(before, indent=4) + "\n")
    assert install(tmp_path, "--check").returncode == 1
    assert install(tmp_path).returncode == 0
    after = json.loads(settings.read_text())
    assert after["model"] == "opus" and after["hooks"]["PreToolUse"][0] == before["hooks"]["PreToolUse"][0]
    assert after["hooks"]["PreToolUse"][1] == {"matcher": "Bash", "hooks": [
        {"type": "command", "command": f'python3 "{GATE}"', "timeout": 5}]}
    assert settings.read_text().startswith('{\n    "model"')              # the file's own indent
    assert len(list((tmp_path / "home").glob("settings.before-*.json"))) == 1
    assert install(tmp_path, "--check").returncode == 0
    assert "nothing to change" in install(tmp_path).stdout
    assert json.loads(settings.read_text()) == after


def test_install_points_an_older_entry_at_this_copy_in_its_place(tmp_path):
    settings = tmp_path / "settings.json"
    old = {"matcher": "Bash", "hooks": [{"type": "command", "command": 'python3 "/old/cold-cache-gate/gate.py"',
                                         "timeout": 5}]}
    last = {"matcher": "", "hooks": [{"type": "command", "command": "last"}]}
    settings.write_text(json.dumps({"hooks": {"PreToolUse": [old, last]}}, indent=2))
    assert install(tmp_path).returncode == 0
    blocks = json.loads(settings.read_text())["hooks"]["PreToolUse"]
    assert len(blocks) == 2 and str(GATE) in blocks[0]["hooks"][0]["command"] and blocks[1] == last


def test_remove_takes_only_its_own_entry_out(tmp_path):
    settings = tmp_path / "settings.json"
    assert install(tmp_path).returncode == 0                               # no settings file yet
    assert install(tmp_path, "--remove").returncode == 0
    assert json.loads(settings.read_text()) == {}
    other = {"hooks": {"PreToolUse": [{"matcher": "*", "hooks": [{"type": "command", "command": "other"}]}]}}
    settings.write_text(json.dumps(other))
    install(tmp_path)
    install(tmp_path, "--remove")
    assert json.loads(settings.read_text()) == other
