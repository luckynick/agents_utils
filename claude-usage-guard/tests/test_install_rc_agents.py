"""install_rc_agents.py: writes the launchd plists, loads them through launchctl,
records the owner's consent, checks the agents.

launchctl is a stub that keeps what it has loaded (a new pid per load, as
launchd starts a new process); healthchecks.io is a local HTTP server. Every
path is scratch: the plist dir, the guard dir, and a home whose settings.json
must never be touched by the installer.
"""
from __future__ import annotations

import json
import os
import plistlib
import subprocess
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from rc_lab import INSTALLER, RC_RECONNECT, ROOT, Healthcheck, RcLab, wait_until  # noqa: E402

LABEL = "com.claude-usage-guard.rc-reconnect"
WATCHER_LABEL = "com.claude-usage-guard.rc-watcher"
PY = "/Library/Developer/CommandLineTools/usr/bin/python3"
DEAD_URL = "http://127.0.0.1:9/ping/dead-check-id"


@pytest.fixture
def lab(tmp_path):
    lab = RcLab(tmp_path)
    yield lab
    lab.close()


@pytest.fixture
def hc():
    check = Healthcheck()
    yield check
    check.close()


def install(lab, *args: str, **env) -> subprocess.CompletedProcess:
    """HOME is the scratch home: whatever the installer resolves under ~ is scratch. The
    lab's guard and cswap dirs are named explicitly, as a non-default dir must be."""
    cmd = [sys.executable, str(INSTALLER), "--plist-dir", str(lab.root / "LaunchAgents"),
           "--launchctl", str(lab.launchctl), "--guard-dir", str(lab.guard), "--cswap-dir", str(lab.cswap), *args]
    return subprocess.run(cmd, capture_output=True, text=True, timeout=60, env=lab.env(HOME=str(lab.home), **env))


def plist(lab, label: str = LABEL) -> dict:
    return plistlib.loads((lab.root / "LaunchAgents" / f"{label}.plist").read_bytes())


def test_install_writes_a_keepalive_agent_and_loads_it(lab, hc):
    out = install(lab, "--install", "--healthcheck-url", hc.url)

    p = plist(lab)
    assert out.returncode == 0, out.stdout + out.stderr
    assert p["Label"] == LABEL
    assert p["ProgramArguments"] == [PY, str(RC_RECONNECT), "--healthcheck-url", hc.url]
    assert (p["RunAtLoad"], p["KeepAlive"], p["ThrottleInterval"]) == (True, True, 30)
    assert p["StandardOutPath"] == p["StandardErrorPath"] == str(lab.guard / "rc_reconnect.out.log")
    assert p["EnvironmentVariables"]["PATH"].split(":")[:2] == ["/opt/homebrew/bin", "/usr/local/bin"]
    assert p["EnvironmentVariables"]["CLAUDE_USAGE_GUARD_DIR"] == str(lab.guard)
    assert list(lab.loaded_agents()) == [LABEL]


def test_install_pings_the_healthcheck_once_so_the_check_leaves_its_new_state(lab, hc):
    """healthchecks.io pages for a check only after its first ping; one GET at install
    also proves the agent's python reaches it (TLS included, for a real URL)."""
    out = install(lab, "--install", "--healthcheck-url", hc.url)

    assert out.returncode == 0, out.stdout + out.stderr
    assert [(method, path) for method, path, _ in hc.hits] == [("GET", "/ping/check-1")]


def test_install_refuses_a_healthcheck_url_that_does_not_answer(lab):
    out = install(lab, "--install", "--healthcheck-url", DEAD_URL)

    assert out.returncode == 2
    assert "healthcheck" in out.stderr
    assert not (lab.root / "LaunchAgents").exists()
    assert lab.loaded_agents() == {}


def test_a_guard_dir_from_the_environment_is_refused_unless_named_explicitly(lab):
    """The agent would watch and write that (scratch) dir for ever, and --check from a
    clean shell would find nothing: the installer must be told, not inherit it."""
    cmd = [sys.executable, str(INSTALLER), "--install", "--no-healthcheck", "--plist-dir",
           str(lab.root / "LaunchAgents"), "--launchctl", str(lab.launchctl)]

    out = subprocess.run(cmd, capture_output=True, text=True, timeout=60, env=lab.env(HOME=str(lab.home)))

    assert out.returncode == 2
    assert "CLAUDE_USAGE_GUARD_DIR" in out.stderr
    assert not (lab.root / "LaunchAgents").exists()
    assert lab.loaded_agents() == {}


def test_installing_again_with_the_same_settings_leaves_the_running_agent_alone(lab, hc):
    install(lab, "--install", "--healthcheck-url", hc.url)
    first = (lab.root / "LaunchAgents" / f"{LABEL}.plist").read_bytes()
    running = lab.loaded_agents()

    out = install(lab, "--install", "--healthcheck-url", hc.url)

    assert out.returncode == 0, out.stdout + out.stderr
    assert (lab.root / "LaunchAgents" / f"{LABEL}.plist").read_bytes() == first
    assert lab.loaded_agents() == running


def test_installing_with_new_settings_reloads_the_agent(lab, hc):
    install(lab, "--install", "--healthcheck-url", hc.url)
    running = lab.loaded_agents()

    out = install(lab, "--install", "--healthcheck-url", hc.url + "1")

    assert out.returncode == 0, out.stdout + out.stderr
    assert lab.loaded_agents()[LABEL] != running[LABEL]
    assert plist(lab)["ProgramArguments"][-1] == hc.url + "1"


def test_an_outside_alert_channel_must_be_chosen(lab):
    out = install(lab, "--install")

    assert out.returncode == 2
    assert "--healthcheck-url" in out.stderr
    assert not (lab.root / "LaunchAgents").exists()


def test_without_a_healthcheck_the_agent_runs_with_local_alerts_only(lab):
    out = install(lab, "--install", "--no-healthcheck")

    assert out.returncode == 0, out.stdout + out.stderr
    assert plist(lab)["ProgramArguments"][2:] == []
    assert "no outside alert channel" in out.stdout


def test_the_terminal_watcher_is_installed_only_on_request(lab):
    install(lab, "--install", "--no-healthcheck")
    without = sorted(lab.loaded_agents())
    install(lab, "--install", "--no-healthcheck", "--with-terminal")

    w = plist(lab, WATCHER_LABEL)
    assert without == [LABEL]
    assert sorted(lab.loaded_agents()) == [LABEL, WATCHER_LABEL]
    assert w["ProgramArguments"][1] == str(ROOT / "rc_watcher.py")
    assert w["ProgramArguments"][2:] == ["--socket-name", "claude", "--quiet-when-no-panes",
                                         "--heartbeat-file", str(lab.guard / "rc_watcher.heartbeat")]
    assert json.loads((lab.guard / "rc_agents.json").read_text())["rc_watcher_heartbeat"] == str(
        lab.guard / "rc_watcher.heartbeat")


def test_consent_is_recorded_only_when_the_owner_allows_the_settings_edit(lab):
    install(lab, "--install", "--no-healthcheck")
    without = (lab.guard / "rc_reconnect.consent").exists()

    out = install(lab, "--install", "--no-healthcheck", "--allow-settings-edit")

    text = (lab.guard / "rc_reconnect.consent").read_text()
    assert out.returncode == 0, out.stdout + out.stderr
    assert without is False
    assert "remoteControlAtStartup" in text
    assert "every disconnected or error VS Code channel" in text
    assert "including ones you switched off by hand" in text


def test_consent_can_be_withdrawn(lab):
    install(lab, "--consent")

    out = install(lab, "--revoke-consent")

    assert out.returncode == 0
    assert not (lab.guard / "rc_reconnect.consent").exists()


def test_the_installer_never_touches_settings_json(lab, hc):
    before = lab.settings_bytes()
    mtime = lab.settings_path.stat().st_mtime_ns

    install(lab, "--install", "--healthcheck-url", hc.url, "--allow-settings-edit", "--with-terminal")
    install(lab, "--uninstall")

    assert lab.settings_bytes() == before
    assert lab.settings_path.stat().st_mtime_ns == mtime


def test_uninstall_unloads_and_removes_every_agent(lab):
    install(lab, "--install", "--no-healthcheck", "--with-terminal")

    out = install(lab, "--uninstall")

    assert out.returncode == 0, out.stdout + out.stderr
    assert list((lab.root / "LaunchAgents").iterdir()) == []
    assert lab.loaded_agents() == {}


def test_dry_run_prints_the_plist_and_writes_nothing(lab, hc):
    out = install(lab, "--install", "--healthcheck-url", hc.url, "--dry-run")

    assert out.returncode == 0, out.stdout + out.stderr
    assert "<key>KeepAlive</key>" in out.stdout
    assert not (lab.root / "LaunchAgents").exists()
    assert lab.loaded_agents() == {}
    assert hc.hits == []


def test_check_fails_when_the_agent_is_not_loaded(lab):
    out = install(lab, "--check")

    assert out.returncode == 1
    assert "not loaded" in out.stdout


def test_check_passes_for_a_loaded_agent_with_a_fresh_heartbeat_and_status(lab):
    lab.fake("--channel", "ch1:connected")
    install(lab, "--install", "--no-healthcheck", "--allow-settings-edit")
    lab.daemon()
    wait_until(lambda: (lab.guard / "rc_status.json").exists(), 15, "the daemon's first status")

    out = install(lab, "--check")

    assert out.returncode == 0, out.stdout + out.stderr
    assert "check: ok" in out.stdout
    assert "window1" in out.stdout


def test_check_runs_the_read_only_self_test(lab):
    install(lab, "--install", "--no-healthcheck", "--allow-settings-edit")

    out = install(lab, "--check")

    assert "a flip now would" in out.stdout


def test_check_names_windows_the_owner_should_close_or_log_in_again(lab):
    lab.fake("--channel", "w2:error", "--history-failed-login", "--registry-status", "idle",
             "--registry-idle-hours", "300")
    install(lab, "--install", "--no-healthcheck", "--allow-settings-edit")
    lab.daemon()
    wait_until(lambda: [w.get("rc") for w in lab.status().get("windows", [])] == ["ignored"], 15,
               "the status to list the ignored window")

    out = install(lab, "--check")

    assert "close or /login" in out.stdout


def test_check_lists_the_terminal_sessions_it_does_not_watch(lab):
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
    lab.procs.append(proc)
    (lab.home / ".claude" / "sessions" / f"{proc.pid}.json").write_text(json.dumps({
        "pid": proc.pid, "sessionId": "0000000b-1111-4222-8333-444444444442", "cwd": str(lab.root / "term"),
        "kind": "interactive", "entrypoint": "cli", "name": "my-terminal", "status": "busy"}))
    install(lab, "--install", "--no-healthcheck", "--allow-settings-edit")
    lab.daemon()
    wait_until(lambda: lab.status().get("other_sessions"), 15, "the terminal session in the status")

    out = install(lab, "--check")

    assert "my-terminal" in out.stdout
    assert "not watched" in out.stdout


def test_check_fails_while_the_outside_check_does_not_answer(lab):
    """A check that never answered cannot page: --check says so and fails."""
    lab.daemon("--healthcheck-url", DEAD_URL)
    lab.mark_agent_running()
    wait_until(lambda: (lab.status().get("healthcheck") or {}).get("last_error"), 15, "a failed ping")

    out = install(lab, "--check")

    assert out.returncode == 1
    assert "healthcheck: never answered" in out.stdout
    assert "dead-check-id" not in out.stdout


def test_check_fails_when_the_heartbeat_is_stale(lab):
    install(lab, "--install", "--no-healthcheck", "--allow-settings-edit")
    (lab.guard / "rc_reconnect.heartbeat").write_text("0")
    old = time.time() - 3600
    os.utime(lab.guard / "rc_reconnect.heartbeat", (old, old))

    out = install(lab, "--check")

    assert out.returncode == 1
    assert "heartbeat" in out.stdout
