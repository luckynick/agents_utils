"""Remote Control when the window log no longer names it (extension 2.1.347).

Seen on 2026-12-15..17: from 2.1.347 on, the CLI writes none of its "[bridge:sdk]
State change: ..." / "[remote-bridge] ..." lines to the window log. The agent read
only those, so five account switches in a row ended "nothing-to-do: no channel lost
Remote Control" while every session had lost it, and a window the owner turned on by
hand stayed "connecting". What still tells is the session registry: each
~/.claude/sessions/<pid>.json names the session's live bridge in "bridgeSessionId",
and holds null while Remote Control is off.

Same scratch world as the other rc tests; the VS Code window is the fake extension
host with --quiet-bridge (2.1.347) or --registry-bridge (a version with both).
"""
from __future__ import annotations

import json
import os
import signal
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import rc_signals as sig  # noqa: E402
from rc_lab import RcLab, wait_until  # noqa: E402
from test_rc_round2 import window_rc  # noqa: E402
from test_rc_round4 import stale_identity  # noqa: E402


@pytest.fixture
def lab(tmp_path):
    lab = RcLab(tmp_path)
    yield lab
    lab.close()


def bridges(lab) -> list:
    """Each registered session's live bridge, as Claude Code's own files name it."""
    files = sorted((lab.home / ".claude" / "sessions").glob("*.json"))
    return [json.loads(p.read_text()).get("bridgeSessionId") for p in files]


def wait_up(lab) -> None:
    wait_until(lambda: window_rc(lab) == ["up"], 15, "the window to show up")


# --- the registry field ------------------------------------------------------------------------------------------

@pytest.mark.parametrize("entry, known, bridge", [
    ({"bridgeSessionId": "session_01AbCd"}, True, "session_01AbCd"),
    ({"bridgeSessionId": None}, True, ""),
    ({}, False, ""),
])
def test_the_registry_says_whether_a_session_has_a_live_bridge(tmp_path, entry, known, bridge):
    (tmp_path / "1.json").write_text(json.dumps(dict(
        {"pid": os.getpid(), "sessionId": "s", "cwd": "/x", "kind": "interactive", "entrypoint": "claude-vscode"},
        **entry)))
    session, = sig.registry_sessions(tmp_path)
    assert (session.bridge_known, session.bridge) == (known, bridge)


# --- a switch -------------------------------------------------------------------------------------------------------

def test_a_switch_brings_remote_control_back_when_the_log_says_nothing(lab):
    fake = lab.fake("--channel", "ch1:connected", "--quiet-bridge")
    lab.daemon()
    time.sleep(1)                                              # ten polls with Remote Control on

    lab.set_account(2)

    log = wait_until(lambda: any(x in lab.log() for x in ("nothing-to-do", "reconnected")) and lab.log(), 25,
                     "the switch to be dealt with")
    assert "nothing-to-do" not in log
    assert "reconnected (account 2" in log
    assert fake.toggles() == ["ch1 on"]
    assert all(bridges(lab))
    wait_up(lab)
    assert lab.alerts() == []


def test_a_switch_and_the_switch_back_both_bring_it_back(lab):
    """Back on the account that owns the conversation, the CLI reattaches and logs nothing at all."""
    fake = lab.fake("--channel", "ch1:connected", "--quiet-bridge")
    lab.daemon("--down-minutes", "0.02")
    wait_up(lab)

    lab.set_account(2)
    lab.wait_log("reconnected (account 2", 25)
    lab.set_account(1)
    lab.wait_log("reconnected (account 1", 25)

    assert fake.toggles() == ["ch1 on", "ch1 on"]
    wait_up(lab)
    assert lab.alerts() == []


def test_every_tab_of_a_window_is_waited_for(lab):
    fake = lab.fake("--channel", "ch1:connected", "--channel", "ch2:connected", "--channel", "ch3:connected",
                    "--registry-extra", "2", "--quiet-bridge")
    lab.daemon("--down-minutes", "0.02")
    wait_up(lab)

    lab.set_account(2)

    log = lab.wait_log("reconnected (account 2", 25)
    assert "channels 3/3" in log
    assert sorted(fake.toggles()) == ["ch1 on", "ch2 on", "ch3 on"]
    assert all(bridges(lab))
    assert lab.alerts() == []


def test_a_switch_the_agent_slept_through_is_still_repaired(lab):
    """The Mac was busy: when the agent looks again the switch is over and the bridge is gone."""
    fake = lab.fake("--channel", "ch1:connected", "--quiet-bridge")
    agent = lab.daemon("--down-minutes", "0.02")
    wait_up(lab)
    os.kill(agent.pid, signal.SIGSTOP)
    try:
        lab.set_account(2)
        wait_until(lambda: bridges(lab) == [None], 10, "the switch to end the bridge")
    finally:
        os.kill(agent.pid, signal.SIGCONT)

    lab.wait_log("reconnected (account 2", 25)
    assert fake.toggles() == ["ch1 on"]


def test_an_account_change_cswap_did_not_make_is_repaired_too(lab):
    fake = lab.fake("--channel", "ch1:connected", "--quiet-bridge")
    lab.daemon("--down-minutes", "0.02")
    wait_up(lab)

    stale_identity(lab, 2)                                   # the login moves; the bridge ends

    lab.wait_log("(trigger: witness)", 25)
    lab.wait_log("reconnected (account 2", 30)
    assert fake.toggles() == ["ch1 on"]


def test_a_version_that_writes_the_lines_and_the_field_is_counted_once(lab):
    fake = lab.fake("--channel", "ch1:connected", "--registry-bridge")
    lab.daemon("--down-minutes", "0.02")
    wait_up(lab)

    lab.set_account(2)

    log = lab.wait_log("reconnected (account 2", 25)
    assert "channels 1/1" in log
    assert fake.toggles() == ["ch1 on"]
    assert lab.alerts() == []


# --- what is not a switch ---------------------------------------------------------------------------------------------

def test_remote_control_the_owner_turned_off_stays_off(lab):
    fake = lab.fake("--channel", "ch1:connected", "--quiet-bridge")
    lab.daemon("--down-minutes", "0.02")
    wait_up(lab)
    fake.control("click-off-ch1")
    wait_until(lambda: window_rc(lab) == ["off"], 15, "the owner's choice to show")

    lab.set_account(2)

    lab.wait_log("nothing-to-do", 25)
    time.sleep(1)
    assert fake.flips() == []
    assert bridges(lab) == [None]
    assert window_rc(lab) == ["off"]
    assert lab.alerts() == []


def test_a_tab_the_owner_turned_off_is_not_waited_for(lab):
    fake = lab.fake("--channel", "ch1:connected", "--channel", "ch2:connected", "--registry-extra", "1",
                    "--quiet-bridge")
    lab.daemon("--down-minutes", "0.02")
    wait_up(lab)

    fake.control("click-off-ch2")
    wait_until(lambda: sorted(map(bool, bridges(lab))) == [False, True], 10, "one tab off")
    time.sleep(1)

    assert "episode" not in lab.log()                          # nothing was lost
    assert window_rc(lab) == ["up"]
    assert fake.flips() == []


def test_a_bridge_lost_without_a_switch_is_reported(lab):
    fake = lab.fake("--channel", "ch1:connected", "--quiet-bridge")
    lab.daemon("--down-minutes", "0.02")
    wait_up(lab)

    fake.control("drop-ch1", "connection to claude.ai lost")

    wait_until(lambda: any("Remote Control down" in a for a in lab.alerts()), 20, "the alert")
    assert window_rc(lab) == ["down"]
    assert fake.flips() == []


def test_a_window_turned_on_by_hand_shows_up(lab):
    """2026-12-17: stuck at 'turned on with its toggle' while Remote Control was on."""
    fake = lab.fake("--channel", "ch1:disconnected", "--quiet-bridge")
    lab.daemon("--down-minutes", "0.1")

    fake.control("click-on-ch1")

    wait_until(lambda: all(bridges(lab)), 10, "the bridge")
    wait_up(lab)
    assert not any("never connected" in a for a in lab.alerts())


def test_a_session_found_off_at_the_start_is_said_and_not_taken_for_fine(lab):
    """The agent starts after the bridge went: it cannot know why, so it says so."""
    lab.fake("--channel", "ch1:disconnected", "--quiet-bridge")
    lab.daemon("--down-minutes", "0.02")

    wait_until(lambda: any("its session file shows Remote Control off" in a for a in lab.alerts()), 20, "the alert")
    assert window_rc(lab) == ["unknown"]


def test_a_session_found_off_at_the_start_is_turned_on_at_the_next_switch(lab):
    fake = lab.fake("--channel", "ch1:disconnected", "--quiet-bridge")
    lab.daemon("--down-minutes", "0.02")
    wait_until(lambda: window_rc(lab) == ["unknown"], 15, "the window seen off")

    lab.set_account(2)

    lab.wait_log("reconnected (account 2", 25)
    assert fake.toggles() == ["ch1 on"]
    wait_up(lab)
