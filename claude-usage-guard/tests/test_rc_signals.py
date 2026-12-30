"""rc_signals.py: what the Remote Control (RC) reconnect daemon reads.

The log lines below are the real formats of the VS Code extension's window
log ("Claude VSCode.log"), copied from the 2.1.282 (window2) and 2.1.292
(window1) extensions' logs of 2026-09-28 to 2026-10-12 with the ids and paths
replaced; each constant from 2.1.282 says so. Extension lines carry the local
time of writing, CLI lines ("From claude:") carry the CLI's own UTC stamp,
and lines of a multi-line CLI chunk arrive bare (UTC stamp only).
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import rc_signals  # noqa: E402

ACCOUNT_CHANGED = ("signed-in claude.ai account or organization changed on this machine — run /remote-control to "
                   "start a session for the current account, or /login to switch back, then /remote-control")
FROM = "2026-10-10 18:42:52.611 [info] From claude: "
OWNER_CHANGED = (FROM + "2026-10-10T16:42:52.610Z [DEBUG] [remote-bridge] Signed-in account changed under "
                 "cse_01AAAAAAAAAAAAAAAAAAAAAA (owner_changed) — stopping")
OWNER_CHANGED_DEAD = (FROM + "2026-10-10T16:42:52.610Z [DEBUG] [remote-bridge] Signed-in account changed under "
                      "cse_01DDDDDDDDDDDDDDDDDDDDDD (owner_changed, episode already dead) — stopping")
OWNER_CHANGED_TELEPORTED = (FROM + "2026-10-10T16:42:52.610Z [DEBUG] [remote-bridge] Signed-in account changed under "
                            "teleported session cse_01TTTTTTTTTTTTTTTTTTTTTT (owner_changed) — latched only")
FAILED = FROM + "2026-10-10T16:42:52.611Z [DEBUG] [bridge:sdk] State change: failed — " + ACCOUNT_CHANGED
# 2.1.282 (window2, 2026-09-28: Remote Control's start-up failed on a broken login).
FAILED_LOGIN = "2026-09-28 22:20:42.739 [info] From claude: 2026-09-29T05:20:42.739Z [DEBUG] [bridge:sdk] State change: failed — /login"
READY = "2026-10-10 19:56:03.720 [info] From claude: 2026-10-10T17:56:03.720Z [DEBUG] [bridge:sdk] State change: ready"
CONNECTED = "2026-10-10 19:56:04.232 [info] From claude: 2026-10-10T17:56:04.232Z [DEBUG] [bridge:sdk] State change: connected"
CONNECTED_BARE = "2026-10-10T17:56:04.232Z [DEBUG] [bridge:sdk] State change: connected"
VETOED = ("2026-10-10 19:56:03.726 [info] From claude: 2026-10-10T17:56:03.726Z [WARN] [bridge:sdk] Reattach was "
          "vetoed on owner identity — the transcript record is left in place; this bridge is not persisted")
RESTORED = ("2026-10-10T19:39:22.369Z [DEBUG] [bridge:repl] Reattaching to persisted bridge session "
            "cse_01BBBBBBBBBBBBBBBBBBBBBB at seq 42773 (fresh-mint fallback, restored_owner_match)")
# The other reattach decisions the 2.1.296 CLI can log (its log templates, ids replaced).
RESTORED_PINNED = RESTORED.replace("fresh-mint fallback, restored_owner_match",
                                   "reattach-or-fail, restored_owner_match_pinned")
RESTORED_UNKNOWN = RESTORED.replace("restored_owner_match", "restored_owner_unknown")
CARRIER = ("2026-10-11T09:00:00.000Z [DEBUG] [bridge:repl] Reattaching to the recorded bridge session "
           "cse_01CCCCCCCCCCCCCCCCCCCCCC as named by the carrier; owner unconfirmed — reattach-or-fail")
HOST_UNCONFIRMED = ("2026-10-11T09:00:00.000Z [WARN] [bridge:repl] Host-directed reattach: this conversation’s "
                    "recorded owner could not be confirmed as the current login — attaching with history channels "
                    "suppressed")
ENV_UNAVAILABLE = ("2026-10-11T09:00:00.000Z [DEBUG] [bridge:repl] Env-handoff reattach: owner identity unavailable "
                   "— reattach-or-fail")
VETOED_POINTER = ("2026-10-11T09:00:00.000Z [WARN] [bridge:repl] Restored-pointer reattach vetoed: the credential "
                  "store account changed since this conversation's pointer was persisted — minting fresh, history "
                  "channels suppressed")
VETOED_HOST = VETOED_POINTER.replace("Restored-pointer", "Host-directed")
VETOED_ENV = ("2026-10-11T09:00:00.000Z [WARN] [bridge:repl] Env-handoff reattach vetoed: the credential store "
              "account changed since the handoff was recorded — minting fresh, history channels suppressed")
# A real vetoed reconnect (window1, 2026-10-10T21:46Z, ids replaced) logs its decision twice: the
# pointer veto when the bridge is rebuilt, then the attach-time veto, then one connected line.
REAL_POINTER_VETO = ("2026-10-10 23:46:01.230 [info] From claude: 2026-10-10T21:46:01.230Z [WARN] [bridge:repl] "
                     "Restored-pointer reattach vetoed: the credential store account changed since this "
                     "conversation's pointer was persisted — minting fresh, history channels suppressed")
REAL_CREATED = ("2026-10-10 23:46:02.038 [info] From claude: 2026-10-10T21:46:02.038Z [DEBUG] [remote-bridge] "
                "Created session cse_01NNNNNNNNNNNNNNNNNNNNNN")
REAL_READY = ("2026-10-10 23:46:02.338 [info] From claude: 2026-10-10T21:46:02.338Z [DEBUG] [bridge:sdk] "
              "State change: ready")
REAL_ATTACH_VETO = ("2026-10-10 23:46:02.342 [info] From claude: 2026-10-10T21:46:02.342Z [WARN] [bridge:sdk] "
                    "Reattach was vetoed on owner identity — the transcript record is left in place; this bridge "
                    "is not persisted")
REAL_CONNECTED = ("2026-10-10 23:46:02.841 [info] From claude: 2026-10-10T21:46:02.841Z [DEBUG] [bridge:sdk] "
                  "State change: connected")
TEN_SECONDS_LATER_CONNECTED = REAL_CONNECTED.replace("21:46:02.841Z", "21:46:12.841Z")
# A proactive transport refresh ("[remote-bridge] Transport rebuilt (proactive refresh)", seen
# 2026-10-12T03:20:39Z) ends in a bare "connected" with no reattach decision before it.
REFRESH_CONNECTED =("2026-10-12 05:20:40.156 [info] From claude: 2026-10-12T03:20:40.156Z [DEBUG] [bridge:sdk] "
                     "State change: connected")
TOGGLE = ('2026-10-10 19:56:02.683 [info] Received message from webview: {"type":"request","channelId":"ikoupwndqx",'
          '"requestId":"req-secret-123","request":{"type":"toggle_remote_control","enable":true}}')
TOGGLE_OFF = TOGGLE.replace('"enable":true', '"enable":false')
FLIP_ERROR = ("2026-10-11 09:00:00.000 [error] Remote Control could not be turned on for channel 4ehchwzywur after "
              "the remoteControlAtStartup setting changed: Error: /login")
LAYERS_ERROR = ("2026-10-11 09:00:00.000 [error] Could not read channel 4ehchwzywur's settings layers after the "
                "remoteControlAtStartup setting changed: Error: request timed out")
AUTO_ENABLE = "2026-09-28 22:20:42.801 [error] Remote Control auto-enable failed: Error: /login"   # 2.1.282 (window2)
OUTSIDE = ("2026-10-10 18:42:51.584 [info] The signed-in account changed outside this window (another account "
           "signed in); refreshing every webview")
LAUNCH = "2026-10-10 14:22:34.088 [info] Launching Claude on channel: ikoupwndqx"
PROBE = "2026-10-10 18:42:51.996 [info] Loading config cache by launching Claude (no channel)..."
SPAWN = ("2026-10-10 14:22:34.100 [info] Spawning Claude with SDK query function - cwd: /Users/someone/dev/work/"
         "my_project, permission mode: auto, version: 2.1.292, /Users/someone/.vscode/extensions/anthropic.claude-"
         "code-2.1.292-darwin-arm64/resources/native-binary/claude, resume: 0000000c-1111-4222-8333-444444444443")
SPAWN_NEW = SPAWN.replace("resume: 0000000c-1111-4222-8333-444444444443", "resume: undefined")
# 2.1.282 (window2): the webview's session-state message names the session.
SESSION_STATE = ('2026-09-28 22:20:40.627 [info] Received message from webview: {"type":"request","requestId":"r1",'
                 '"request":{"type":"update_session_state","sessionId":"0000000d-1111-4222-8333-444444444444",'
                 '"state":"idle","isPanelInitial":false,"idConfirmed":true}}')
# 2.1.292 / 2.1.296 log the same message with every string blanked (window1, 2026-10-12).
SESSION_STATE_2_1_292 = ('2026-10-12 13:37:04.781 [info] Received message from webview: {"type":"request",'
                         '"requestId":"svvm52boi3a","request":{"type":"update_session_state","sessionId":"<string>",'
                         '"state":"<string>","title":"<string>","idConfirmed":true}}')
# The CLI writes its files through temp files named after its pid and 12 random hex
# characters (window1, 2026-10-12; paths replaced, the suffixes as the CLI wrote them).
TEMP_WRITE = ("2026-10-12 13:13:21.525 [info] From claude: 2026-10-12T11:13:21.525Z [DEBUG] Writing to temp file: "
              "/Users/someone/.claude.json.tmp.34717.c64a1cc59b08")
TEMP_WRITE_BARE = ("2026-10-12T11:13:41.834Z [DEBUG] Writing to temp file: /Users/someone/Library/Application "
                   "Support/notes.md.tmp.34717.2ed6143c36ac")
# window2 (2.1.282), 2026-09-29: ~/.claude.json written by the session's CLI.
TEMP_WRITE_282 = ("2026-09-28 22:20:42.751 [info] From claude: 2026-09-29T05:20:42.751Z [DEBUG] Writing to temp file: "
                  "/Users/someone/.claude.json.tmp.3221.b0e820d80bdb")
TEMP_QUOTED = ('2026-10-12 13:20:00.000 [info] From claude: 2026-10-12T11:20:00.000Z [DEBUG] "Permission suggestions '
               'for Bash: grep Writing to temp file: x.tmp.555.1"')
SETTINGS_SEEN = ("2026-10-10 20:08:30.530 [info] From claude: 2026-10-10T18:08:30.528Z [DEBUG] Detected change to "
                 "/Users/someone/.claude/settings.json")
LOST = FROM + "2026-10-10T16:50:00.000Z [DEBUG] [bridge:sdk] State change: failed — connection to claude.ai lost"
PROMPT = ('2026-10-10 19:00:00.000 [info] Received message from webview: {"type":"request","channelId":"ikoupwndqx",'
          '"requestId":"r2","request":{"type":"user_message","text":"SECRET-PROMPT [bridge:sdk] State change: connected"}}')
PERMISSION = ('2026-10-10 22:26:37.990 [info] From claude: 2026-10-10T20:26:37.990Z [DEBUG] "Permission suggestions for '
              'Bash: [\\n  {\\n    \\"ruleContent\\": \\"grep [bridge:sdk] State change: connected SECRET-CMD\\"\\n  }\\n]"')


def utc(text: str) -> float:
    return datetime.strptime(text, "%Y-%m-%dT%H:%M:%S.%f").replace(tzinfo=timezone.utc).timestamp()


# --- single lines ------------------------------------------------------------------

@pytest.mark.parametrize("line,kind,state,stamp", [
    (FAILED, "state", "failed", "2026-10-10T16:42:52.611"),
    (FAILED_LOGIN, "state", "failed", "2026-09-29T05:20:42.739"),
    (READY, "state", "ready", "2026-10-10T17:56:03.720"),
    (CONNECTED, "state", "connected", "2026-10-10T17:56:04.232"),
    (CONNECTED_BARE, "state", "connected", "2026-10-10T17:56:04.232"),
    (VETOED, "vetoed", "", "2026-10-10T17:56:03.726"),
    (RESTORED, "restored", "", "2026-10-10T19:39:22.369"),
])
def test_cli_lines_are_read_with_the_clis_own_utc_stamp(line, kind, state, stamp):
    ev = rc_signals.parse_line(line)

    assert (ev.kind, ev.state, ev.utc) == (kind, state, utc(stamp))


def test_the_local_time_prefix_never_sets_the_time():
    """The prefix is local time at the moment of writing: UTC-7 on 09-28, UTC+2 on 10-10."""
    west = "2026-10-10 09:42:52.611 [info] From claude: 2026-10-10T16:42:52.611Z [DEBUG] [bridge:sdk] State change: ready"
    east = "2026-10-10 18:42:52.611 [info] From claude: 2026-10-10T16:42:52.611Z [DEBUG] [bridge:sdk] State change: ready"

    assert rc_signals.parse_line(west).utc == rc_signals.parse_line(east).utc == utc("2026-10-10T16:42:52.611")


@pytest.mark.parametrize("line,cse", [
    (OWNER_CHANGED, "cse_01AAAAAAAAAAAAAAAAAAAAAA"),
    (OWNER_CHANGED_DEAD, "cse_01DDDDDDDDDDDDDDDDDDDDDD"),
    (OWNER_CHANGED_TELEPORTED, "cse_01TTTTTTTTTTTTTTTTTTTTTT"),
])
def test_every_owner_change_variant_is_matched_by_its_prefix(line, cse):
    ev = rc_signals.parse_line(line)

    assert (ev.kind, ev.cse) == ("owner_changed", cse)


@pytest.mark.parametrize("line,kind", [
    (VETOED_POINTER, "vetoed"),
    (VETOED_HOST, "vetoed"),
    (VETOED_ENV, "vetoed"),
    (RESTORED_PINNED, "restored"),
    (RESTORED_UNKNOWN, "reattach_other"),
    (CARRIER, "reattach_other"),
    (HOST_UNCONFIRMED, "reattach_other"),
    (ENV_UNAVAILABLE, "reattach_other"),
])
def test_every_reattach_decision_the_cli_can_log_is_read(line, kind):
    assert rc_signals.parse_line(line).kind == kind


def test_the_account_change_failure_detail_is_kept():
    ev = rc_signals.parse_line(FAILED)

    assert ev.detail == ACCOUNT_CHANGED
    assert rc_signals.is_account_change_failure(ev)
    assert not rc_signals.is_account_change_failure(rc_signals.parse_line(FAILED_LOGIN))


def test_a_toggle_click_keeps_only_its_channel_and_direction():
    ev = rc_signals.parse_line(TOGGLE)

    assert (ev.kind, ev.channel, ev.enable) == ("toggle", "ikoupwndqx", True)
    assert "req-secret-123" not in ev.evidence()


def test_a_prompt_in_a_webview_message_only_counts_as_owner_activity():
    """The prompt contains Remote Control words; only the fact that the webview sent
    a request is kept (the drill's "owner is away" gate), none of its text."""
    ev = rc_signals.parse_line(PROMPT)

    assert ev.kind == "webview"
    assert "SECRET" not in repr(ev)
    assert "State change" not in repr(ev)


def test_a_command_quoted_in_a_cli_debug_line_is_not_an_event():
    assert rc_signals.parse_line(PERMISSION) is None


@pytest.mark.parametrize("line,kind,channel,detail", [
    (FLIP_ERROR, "flip_error", "4ehchwzywur", "Error: /login"),
    (LAYERS_ERROR, "layers_error", "4ehchwzywur", "Error: request timed out"),
    (AUTO_ENABLE, "auto_enable_failed", "", "Error: /login"),
])
def test_the_extensions_own_failure_lines_name_their_channel(line, kind, channel, detail):
    ev = rc_signals.parse_line(line)

    assert (ev.kind, ev.channel, ev.detail, ev.utc) == (kind, channel, detail, None)


def test_spawn_launch_probe_and_session_lines():
    spawn = rc_signals.parse_line(SPAWN)
    fresh = rc_signals.parse_line(SPAWN_NEW)

    assert (spawn.kind, spawn.cwd, spawn.version, spawn.resume) == (
        "spawn", "/Users/someone/dev/work/my_project", "2.1.292", "0000000c-1111-4222-8333-444444444443")
    assert fresh.resume == ""
    assert (rc_signals.parse_line(LAUNCH).kind, rc_signals.parse_line(LAUNCH).channel) == ("launch", "ikoupwndqx")
    assert rc_signals.parse_line(PROBE).kind == "probe"
    assert rc_signals.parse_line(OUTSIDE).kind == "account_outside"
    assert rc_signals.parse_line(SESSION_STATE).session_id == "0000000d-1111-4222-8333-444444444444"


def test_the_2_1_292_session_state_message_names_no_session():
    """2.1.292+ blank the session id when they log the webview's session state."""
    assert rc_signals.parse_line(SESSION_STATE_2_1_292) is None


@pytest.mark.parametrize("line,stamp", [
    (TEMP_WRITE, "2026-10-12T11:13:21.525"),
    (TEMP_WRITE_BARE, "2026-10-12T11:13:41.834"),
])
def test_the_clis_temp_file_names_name_its_pid(line, stamp):
    ev = rc_signals.parse_line(line)

    assert (ev.kind, ev.pid, ev.utc) == ("tmp_write", 34717, utc(stamp))


def test_a_2_1_282_temp_file_line_names_its_pid():
    ev = rc_signals.parse_line(TEMP_WRITE_282)

    assert (ev.kind, ev.pid) == ("tmp_write", 3221)


def test_temp_file_words_quoted_in_a_cli_debug_line_name_no_pid():
    assert rc_signals.parse_line(TEMP_QUOTED) is None


def test_the_clis_own_settings_change_detection_is_read_as_delivery_evidence():
    ev = rc_signals.parse_line(SETTINGS_SEEN)

    assert (ev.kind, ev.utc) == ("settings_seen", utc("2026-10-10T18:08:30.528"))


# --- a window's log, read as it grows --------------------------------------------------

def append(path: Path, *lines: str) -> None:
    with open(path, "a") as f:
        f.write("".join(line + "\n" for line in lines))


def rotate(path: Path) -> None:
    """What VS Code does at 5 MB: Claude VSCode.log -> .1.log (older ones shift up)."""
    os.replace(path, path.with_name("Claude VSCode.1.log"))


def window(tmp_path: Path) -> Path:
    d = tmp_path / "logs" / "20261010T000000" / "window1" / "exthost" / "Anthropic.claude-code"
    d.mkdir(parents=True)
    return d / "Claude VSCode.log"


def test_the_window_log_is_read_incrementally_across_a_rotation(tmp_path):
    path = window(tmp_path)
    append(path, LAUNCH, SPAWN, CONNECTED)
    wl = rc_signals.WindowLog(path)
    first = [e.kind for e in wl.load()]
    append(path, OWNER_CHANGED)
    second = [e.kind for e in wl.poll()]
    append(path, FAILED)                     # written just before the rotation, not yet read
    rotate(path)
    append(path, READY, VETOED, CONNECTED)
    third = [e.kind for e in wl.poll()]

    assert first == ["launch", "spawn", "state"]
    assert second == ["owner_changed"]
    assert third == ["state", "state", "vetoed", "state"]
    assert [e.seq for e in wl.events] == sorted({e.seq for e in wl.events})
    assert wl.label == "20261010T000000/window1"


def test_a_line_still_being_written_is_read_once_complete(tmp_path):
    path = window(tmp_path)
    append(path, LAUNCH)
    wl = rc_signals.WindowLog(path)
    wl.load()
    with open(path, "a") as f:
        f.write(CONNECTED[:40])
    half = wl.poll()
    with open(path, "a") as f:
        f.write(CONNECTED[40:] + "\n")

    assert half == []
    assert [e.state for e in wl.poll()] == ["connected"]


def test_the_rotated_files_are_read_oldest_first_on_start(tmp_path):
    path = window(tmp_path)
    append(path, LAUNCH, SPAWN)
    rotate(path)
    append(path, CONNECTED)

    wl = rc_signals.WindowLog(path)

    assert [e.kind for e in wl.load()] == ["launch", "spawn", "state"]
    assert "0000000c-1111-4222-8333-444444444443" in wl.session_ids
    assert "/Users/someone/dev/work/my_project" in wl.cwds


def test_window_logs_are_found_under_every_recent_launch(tmp_path):
    fresh = window(tmp_path)
    append(fresh, LAUNCH)
    old = tmp_path / "logs" / "20260701T000000" / "window1" / "exthost" / "Anthropic.claude-code" / "Claude VSCode.log"
    old.parent.mkdir(parents=True)
    append(old, LAUNCH)
    month_ago = time.time() - 30 * 86400
    os.utime(old, (month_ago, month_ago))

    assert rc_signals.window_logs(tmp_path / "logs", max_age_days=14) == [fresh]


# --- the state of a window, and the proof of a reconnect ------------------------------------

def events(*lines: str) -> list:
    out = []
    for n, line in enumerate(lines, 1):
        ev = rc_signals.parse_line(line)
        ev.seq = n
        out.append(ev)
    return out


@pytest.mark.parametrize("lines,expected", [
    ([CONNECTED], "up"),
    ([CONNECTED, OWNER_CHANGED], "down"),
    ([CONNECTED, OWNER_CHANGED, FAILED], "down"),
    ([CONNECTED, OWNER_CHANGED, FAILED, READY], "connecting"),
    ([CONNECTED, OWNER_CHANGED, FAILED, READY, VETOED, CONNECTED], "up"),
    ([FAILED_LOGIN, AUTO_ENABLE], "down"),
    ([LAUNCH, SPAWN], "unknown"),
])
def test_a_windows_state_is_its_latest_bridge_line(lines, expected):
    assert rc_signals.window_state(events(*lines))[0] == expected


def test_remote_control_the_owner_turned_off_reads_as_off_until_turned_on_again():
    """The CLI logs no state line when the owner turns Remote Control off in the webview
    (seen on 09-08): the toggle is the only sign, and it is the owner's choice."""
    off = rc_signals.window_state(events(CONNECTED, TOGGLE_OFF))
    on_again = rc_signals.window_state(events(CONNECTED, TOGGLE_OFF, TOGGLE, READY, VETOED, CONNECTED))

    assert off[0] == "off"
    assert on_again[0] == "up"


def test_a_click_in_the_webview_counts_as_the_owner_at_the_keyboard(tmp_path):
    path = window(tmp_path)
    append(path, LAUNCH, TOGGLE)
    wl = rc_signals.WindowLog(path)
    wl.load()
    before = wl.last_webview_seen
    append(path, TOGGLE_OFF)
    wl.poll()

    assert before is None
    assert wl.last_webview_seen is not None


def test_bridges_stopped_by_the_account_change_are_counted_by_session():
    second = OWNER_CHANGED.replace("cse_01AAAAAAAAAAAAAAAAAAAAAA", "cse_01ZZZZZZZZZZZZZZZZZZZZZZ")
    evs = events(CONNECTED, CONNECTED, OWNER_CHANGED, FAILED, second, FAILED)

    needed, anchor = rc_signals.down_bridges(evs)

    assert (needed, anchor) == (2, 6)


def test_a_tab_turned_back_on_by_hand_does_not_hide_another_tab_still_down():
    """Two tabs stopped by one switch; the owner clicks one back on: the other is still down."""
    second = OWNER_CHANGED.replace("cse_01AAAAAAAAAAAAAAAAAAAAAA", "cse_01ZZZZZZZZZZZZZZZZZZZZZZ")
    evs = events(CONNECTED, CONNECTED, OWNER_CHANGED, FAILED, second, FAILED, TOGGLE, READY, VETOED, CONNECTED)

    assert rc_signals.down_bridges(evs) == (2, 6)
    assert rc_signals.window_state(evs, live=2)[0] == "down"


def test_every_stopped_tab_back_means_nothing_is_down():
    second = OWNER_CHANGED.replace("cse_01AAAAAAAAAAAAAAAAAAAAAA", "cse_01ZZZZZZZZZZZZZZZZZZZZZZ")
    evs = events(CONNECTED, CONNECTED, OWNER_CHANGED, FAILED, second, FAILED, VETOED, CONNECTED, RESTORED, CONNECTED)

    assert rc_signals.down_bridges(evs) == (0, None)
    assert rc_signals.window_state(evs, live=2)[0] == "up"


def test_a_tab_closed_since_the_switch_is_not_waited_for():
    """Two bridges stopped, one tab closed since: only the live one can come back."""
    second = OWNER_CHANGED.replace("cse_01AAAAAAAAAAAAAAAAAAAAAA", "cse_01ZZZZZZZZZZZZZZZZZZZZZZ")
    evs = events(CONNECTED, CONNECTED, OWNER_CHANGED, FAILED, second, FAILED)

    assert rc_signals.down_bridges(evs, live=1) == (1, 6)


def test_a_transport_refresh_in_the_other_tab_is_not_the_down_tabs_reconnect():
    """A bare 'connected' (a proactive transport refresh, no reattach decision) in a
    window where one stopped tab is back and one is still down changes nothing."""
    second = OWNER_CHANGED.replace("cse_01AAAAAAAAAAAAAAAAAAAAAA", "cse_01ZZZZZZZZZZZZZZZZZZZZZZ")
    evs = events(CONNECTED, CONNECTED, OWNER_CHANGED, FAILED, second, FAILED, TOGGLE, READY, VETOED, CONNECTED,
                 REFRESH_CONNECTED)

    assert rc_signals.down_bridges(evs) == (2, 6)
    assert rc_signals.window_state(evs, live=2)[0] == "down"


def test_a_switch_after_a_partial_reconnect_counts_every_bridge_still_down():
    """Two tabs stopped, one clicked back on (a fresh session), then the next switch
    stops that one again: both are down, measured from the newest stop."""
    second = OWNER_CHANGED.replace("cse_01AAAAAAAAAAAAAAAAAAAAAA", "cse_01ZZZZZZZZZZZZZZZZZZZZZZ")
    again = OWNER_CHANGED.replace("cse_01AAAAAAAAAAAAAAAAAAAAAA", "cse_01NNNNNNNNNNNNNNNNNNNNNN")
    evs = events(CONNECTED, CONNECTED, OWNER_CHANGED, FAILED, second, FAILED, TOGGLE, READY, VETOED, CONNECTED,
                 again, FAILED)

    assert rc_signals.down_bridges(evs) == (2, 12)
    assert rc_signals.down_bridges(evs, live=1) == (1, 12)


def test_the_same_bridge_stopped_twice_by_a_quick_switch_and_back_counts_once():
    evs = events(CONNECTED, OWNER_CHANGED, FAILED, OWNER_CHANGED_DEAD.replace("DDDDDDDDDDDDDDDDDDDDDD",
                                                                             "AAAAAAAAAAAAAAAAAAAAAA"), FAILED)

    assert rc_signals.down_bridges(evs) == (1, 5)


def test_a_login_failure_is_not_an_account_change_to_repair():
    assert rc_signals.down_bridges(events(FAILED_LOGIN, AUTO_ENABLE)) == (0, None)


def test_a_window_down_on_another_failure_is_anchored_at_that_failure():
    """A bridge that failed for a reason other than the account change (the network)
    is what a flip at the next switch can still turn on."""
    assert rc_signals.failure_anchor(events(CONNECTED, LOST)).seq == 2
    assert rc_signals.failure_anchor(events(CONNECTED, LOST, AUTO_ENABLE)).seq == 2


@pytest.mark.parametrize("lines", [
    [CONNECTED],
    [CONNECTED, OWNER_CHANGED, FAILED],
    [CONNECTED, LOST, TOGGLE_OFF],
    [CONNECTED, LOST, TOGGLE, READY],
    [LAUNCH, SPAWN],
])
def test_no_failure_anchor_when_up_stopped_by_the_switch_turned_off_or_reconnecting(lines):
    assert rc_signals.failure_anchor(events(*lines)) is None


def test_a_reconnect_after_the_account_change_is_proven_by_the_log():
    evs = events(CONNECTED, OWNER_CHANGED, FAILED, READY, VETOED, CONNECTED)

    proof = rc_signals.window_proof(evs, anchor_seq=3, needed=1)

    assert proof.proven
    assert proof.decisions == ["vetoed"]
    assert not proof.by_owner


def test_the_owning_account_reattaches_the_same_session():
    evs = events(CONNECTED, OWNER_CHANGED, FAILED, RESTORED, READY, CONNECTED)

    proof = rc_signals.window_proof(evs, anchor_seq=3, needed=1)

    assert (proof.proven, proof.decisions) == (True, ["restored"])


@pytest.mark.parametrize("decision,label", [
    (RESTORED_PINNED, "restored"),
    (VETOED_POINTER, "vetoed"),
    (RESTORED_UNKNOWN, "reattach"),
    (CARRIER, "reattach"),
    (HOST_UNCONFIRMED, "reattach"),
    (ENV_UNAVAILABLE, "reattach"),
])
def test_a_reconnect_after_any_reattach_decision_is_proven(decision, label):
    evs = events(CONNECTED, OWNER_CHANGED, FAILED, decision, READY, CONNECTED)

    proof = rc_signals.window_proof(evs, anchor_seq=3, needed=1)

    assert (proof.proven, proof.decisions) == (True, [label])


def test_a_vetoed_reconnect_that_logs_its_decision_twice_is_one_reconnect():
    evs = events(CONNECTED, OWNER_CHANGED, FAILED, REAL_POINTER_VETO, REAL_CREATED, REAL_READY, REAL_ATTACH_VETO,
                 REAL_CONNECTED)

    proof = rc_signals.window_proof(evs, anchor_seq=3, needed=1)

    assert (proof.proven, proof.decisions) == (True, ["vetoed"])


def test_the_second_line_of_a_vetoed_decision_does_not_pair_with_another_connected_line():
    """Two tabs stopped, one comes back fresh (two veto lines, one connected); a bare
    connected line 10 s later is not the other tab's reconnect."""
    second = OWNER_CHANGED.replace("cse_01AAAAAAAAAAAAAAAAAAAAAA", "cse_01ZZZZZZZZZZZZZZZZZZZZZZ")
    evs = events(CONNECTED, CONNECTED, OWNER_CHANGED, FAILED, second, FAILED, REAL_POINTER_VETO, REAL_CREATED,
                 REAL_READY, REAL_ATTACH_VETO, REAL_CONNECTED, TEN_SECONDS_LATER_CONNECTED)

    assert rc_signals.down_bridges(evs) == (2, 6)
    assert not rc_signals.window_proof(evs, anchor_seq=6, needed=2, shared=True).proven


def test_a_first_connect_that_logs_no_reattach_decision_is_a_fresh_session():
    """A session with no persisted bridge record (Remote Control never connected in it)
    mints a fresh one: 'Created session', ready, connected, and no decision line (the
    2.1.296 fresh-mint path). That is a reconnect, labelled as having no decision."""
    evs = events(CONNECTED, LOST, REAL_CREATED, REAL_READY, REAL_CONNECTED)

    proof = rc_signals.window_proof(evs, anchor_seq=2, needed=1)

    assert (proof.proven, proof.decisions) == (True, ["no-decision"])


def test_connected_without_a_reattach_decision_is_not_proof():
    evs = events(CONNECTED, OWNER_CHANGED, FAILED, READY, CONNECTED)

    proof = rc_signals.window_proof(evs, anchor_seq=3, needed=1)

    assert not proof.proven
    assert "decision" in proof.why


def test_a_bridge_stopped_again_after_connecting_is_not_proof():
    evs = events(CONNECTED, OWNER_CHANGED, FAILED, READY, VETOED, CONNECTED, OWNER_CHANGED, FAILED)

    proof = rc_signals.window_proof(evs, anchor_seq=3, needed=1)

    assert not proof.proven
    assert "stopped again" in proof.why


def test_a_failure_after_the_reconnect_counts_in_a_window_with_one_session():
    evs = events(CONNECTED, OWNER_CHANGED, FAILED, READY, VETOED, CONNECTED, FAILED_LOGIN)

    proof = rc_signals.window_proof(evs, anchor_seq=3, needed=1, shared=False)

    assert not proof.proven
    assert "stopped again" in proof.why


def test_in_a_window_with_several_sessions_only_the_account_change_counts_after_the_reconnect():
    """Another tab's /login failure lands in the same log; it is not this bridge's."""
    evs = events(CONNECTED, OWNER_CHANGED, FAILED, READY, VETOED, CONNECTED, FAILED_LOGIN)

    proof = rc_signals.window_proof(evs, anchor_seq=3, needed=1, shared=True)

    assert proof.proven


def test_in_a_window_with_several_sessions_a_bridge_stopped_again_by_the_account_change_is_not_proof():
    evs = events(CONNECTED, OWNER_CHANGED, FAILED, READY, VETOED, CONNECTED, OWNER_CHANGED, FAILED)

    proof = rc_signals.window_proof(evs, anchor_seq=3, needed=1, shared=True)

    assert not proof.proven
    assert "stopped again" in proof.why


def test_another_tabs_failure_between_a_decision_and_its_connected_line_does_not_void_the_proof():
    """The flip turns on both tabs of a window: the stopped tab's decision, the other
    tab's /login failure, then the stopped tab's connected line, interleaved."""
    evs = events(CONNECTED, OWNER_CHANGED, FAILED, READY, VETOED, FAILED_LOGIN, CONNECTED)

    proof = rc_signals.window_proof(evs, anchor_seq=3, needed=1, shared=True)

    assert proof.proven


def test_a_decision_whose_reattach_never_connected_does_not_pair_with_a_much_later_connected_line():
    rejected = FROM + ("2026-10-10T17:56:04.000Z [DEBUG] [bridge:sdk] State change: failed — Remote Control "
                       "server rejected the request (HTTP 404)")
    half_an_hour_later = CONNECTED.replace("2026-10-10T17:56:04.232Z", "2026-10-10T18:30:00.000Z")
    evs = events(CONNECTED, OWNER_CHANGED, FAILED, READY, VETOED, rejected, half_an_hour_later)

    proof = rc_signals.window_proof(evs, anchor_seq=3, needed=1)

    assert not proof.proven
    assert rc_signals.down_bridges(evs) == (1, 3)


def test_one_of_two_stopped_bridges_back_is_not_proof():
    evs = events(CONNECTED, OWNER_CHANGED, FAILED, READY, VETOED, CONNECTED)

    proof = rc_signals.window_proof(evs, anchor_seq=3, needed=2)

    assert not proof.proven
    assert "1 of 2" in proof.why


def test_a_reconnect_after_the_owners_click_is_labelled_as_such():
    evs = events(CONNECTED, OWNER_CHANGED, FAILED, TOGGLE, READY, VETOED, CONNECTED)

    proof = rc_signals.window_proof(evs, anchor_seq=3, needed=1)

    assert (proof.proven, proof.by_owner) == (True, True)


def test_the_extensions_flip_errors_after_the_flip_are_collected():
    evs = events(CONNECTED, OWNER_CHANGED, FAILED, FLIP_ERROR, LAYERS_ERROR)

    proof = rc_signals.window_proof(evs, anchor_seq=3, needed=1, flip_seq=3)

    assert not proof.proven
    assert [e.split(":")[0] for e in proof.errors] == ["flip_error 4ehchwzywur", "layers_error 4ehchwzywur"]


# --- the session registry, ~/.claude.json, transcripts ----------------------------------

def dead_pid() -> int:
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait()
    return proc.pid


def test_the_registry_lists_live_sessions_from_json_files_only(tmp_path):
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    live = {"pid": os.getpid(), "sessionId": "0000000c-1111-4222-8333-444444444443", "cwd": "/w",
            "kind": "interactive", "entrypoint": "claude-vscode", "version": "2.1.292", "name": "ft-userdata-d5",
            "status": "idle", "statusUpdatedAt": 1790659240127}
    (sessions / f"{os.getpid()}.json").write_text(json.dumps(live))
    (sessions / f"{dead_pid()}.json").write_text(json.dumps(dict(live, pid=dead_pid(), name="gone")))
    (sessions / f"{os.getpid()}.key").write_text(json.dumps(dict(live, name="from-a-key-file")))

    found = rc_signals.registry_sessions(sessions)

    assert [(s.pid, s.name, s.entrypoint, s.status) for s in found] == [
        (os.getpid(), "ft-userdata-d5", "claude-vscode", "idle")]
    assert found[0].status_since == pytest.approx(1790659240.127)


def test_the_registry_keeps_when_each_session_started(tmp_path):
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    started_ms = int(time.time() * 1000)            # this process is running: it started before now
    (sessions / f"{os.getpid()}.json").write_text(json.dumps({
        "pid": os.getpid(), "sessionId": "0000000c-1111-4222-8333-444444444443", "cwd": "/w", "kind": "interactive",
        "entrypoint": "claude-vscode", "startedAt": started_ms, "status": "busy"}))

    assert rc_signals.registry_sessions(sessions)[0].started == pytest.approx(started_ms / 1000.0)


def test_a_registry_entry_written_long_before_its_pids_process_started_is_stale(tmp_path):
    """A Claude Code that died without removing its file, and a later process that got
    the same pid: the entry's startedAt is days before that process started."""
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        three_days_ago_ms = int((time.time() - 3 * 86400) * 1000)
        (sessions / f"{proc.pid}.json").write_text(json.dumps({
            "pid": proc.pid, "sessionId": "0000000c-1111-4222-8333-444444444443", "cwd": "/w",
            "kind": "interactive", "entrypoint": "claude-vscode", "startedAt": three_days_ago_ms,
            "status": "busy"}))

        found = rc_signals.registry_sessions(sessions)
    finally:
        proc.kill()
        proc.wait()

    assert found == []


def vscode_session(pid: int, cwd: str = "/Users/someone/dev/work/my_project", started: str = "2026-10-10T12:22:35.000",
                   session_id: str = "0000000c-1111-4222-8333-444444444443") -> rc_signals.RegSession:
    return rc_signals.RegSession(pid=pid, session_id=session_id, cwd=cwd, kind="interactive",
                                 entrypoint="claude-vscode", version="2.1.292", name=f"tab-{pid}", status="busy",
                                 status_since=None, started=utc(started))


def loaded(path: Path, *lines: str) -> rc_signals.WindowLog:
    append(path, *lines)
    wl = rc_signals.WindowLog(path)
    wl.load()
    return wl


def test_a_session_is_found_by_the_pid_its_cli_names_in_temp_file_names(tmp_path):
    """On 2.1.292+ the session state names no session, and a busy window's launch and
    spawn lines rotate out within a day; the CLI's own temp-file names still name it."""
    w1 = loaded(window(tmp_path), SESSION_STATE_2_1_292, TEMP_WRITE, CONNECTED)
    other = tmp_path / "logs" / "20261010T000000" / "window2" / "exthost" / "Anthropic.claude-code"
    other.mkdir(parents=True)
    w2 = loaded(other / "Claude VSCode.log", LAUNCH, SPAWN_NEW.replace("work/my_project", "elsewhere"))

    mapped, unmapped = rc_signals.session_index([vscode_session(34717)], [w1, w2])

    assert w1.session_ids == set()
    assert {label: [s.pid for s in ss] for label, ss in mapped.items()} == {"20261010T000000/window1": [34717]}
    assert unmapped == []


def test_temp_file_names_from_before_a_session_started_belong_to_another_process(tmp_path):
    """A pid is reused once its process is gone: only lines written since the session
    started (the registry's startedAt) are its own."""
    wl = loaded(window(tmp_path), TEMP_WRITE)               # 2026-10-12T11:13:21Z

    mapped, unmapped = rc_signals.session_index([vscode_session(34717, started="2026-10-12T12:00:00.000")], [wl])

    assert mapped == {}
    assert [s.pid for s in unmapped] == [34717]


def test_a_tab_with_no_sign_of_its_own_shares_the_window_of_a_tab_in_the_same_folder(tmp_path):
    """An idle second tab writes nothing while the busy one rotates the log: it is in the
    window that holds the other session of its folder."""
    wl = loaded(window(tmp_path), TEMP_WRITE)
    busy, idle = vscode_session(34717), vscode_session(40001, session_id="cccc3333-0000-4000-8000-000000000001")

    mapped, unmapped = rc_signals.session_index([busy, idle], [wl])

    assert [s.pid for s in mapped["20261010T000000/window1"]] == [34717, 40001]
    assert unmapped == []


def test_claude_json_gives_the_account_and_org_ids_only(tmp_path):
    path = tmp_path / ".claude.json"
    path.write_text(json.dumps({"oauthAccount": {"accountUuid": "aaaa1111-0000-4000-8000-000000000001",
                                                 "organizationUuid": "bbbb2222-0000-4000-8000-000000000002",
                                                 "emailAddress": "owner@example.com"}, "projects": {}}))

    assert rc_signals.claude_identity(path) == ("aaaa1111-0000-4000-8000-000000000001",
                                                "bbbb2222-0000-4000-8000-000000000002")
    assert rc_signals.short("aaaa1111-0000-4000-8000-000000000001") == "aaaa1111"


def test_the_transcript_names_the_account_owning_the_persisted_bridge(tmp_path):
    projects = tmp_path / "projects"
    path = rc_signals.transcript_path(projects, "/Users/someone/dev/work/my_project", "0000000c")
    path.parent.mkdir(parents=True)
    rows = [{"type": "user", "message": "hi"},
            {"type": "bridge-session", "ownerAccountUuid": "acc-old", "ownerOrganizationUuid": "org-old"},
            {"type": "assistant", "message": "x"},
            {"type": "bridge-session", "ownerAccountUuid": "acc-new", "ownerOrganizationUuid": "org-new"}]
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))

    assert path.parent.name == "-Users-someone-dev-work-my-project"
    assert rc_signals.transcript_owner(path) == ("acc-new", "org-new")
    assert rc_signals.transcript_owner(tmp_path / "missing.jsonl") is None


# --- settings.json -------------------------------------------------------------------------

DOC = {"env": {"A": "1"}, "hooks": {}, "model": "opus", "remoteControlAtStartup": True, "theme": "dark"}


def test_claude_codes_own_format_round_trips_byte_for_byte(tmp_path):
    path = tmp_path / "settings.json"
    path.write_text(json.dumps(DOC, indent=2) + "\n")
    four = tmp_path / "four.json"
    four.write_text(json.dumps(DOC, indent=4) + "\n")

    s = rc_signals.read_settings(path)

    assert s.key == "true"
    assert rc_signals.dump_settings(s.doc, s.style) == path.read_bytes()
    assert rc_signals.read_settings(four).style is None


@pytest.mark.parametrize("content,key", [
    (json.dumps(dict(DOC, remoteControlAtStartup=False), indent=2) + "\n", "false"),
    (json.dumps({k: v for k, v in DOC.items() if k != "remoteControlAtStartup"}, indent=2) + "\n", "absent"),
    ("{not json", "unreadable"),
    ("[1, 2]\n", "unreadable"),
])
def test_the_key_state_is_read_from_the_file(tmp_path, content, key):
    path = tmp_path / "settings.json"
    path.write_text(content)

    assert rc_signals.read_settings(path).key == key
    assert rc_signals.read_settings(tmp_path / "missing.json").key == "missing"


def test_removing_and_reinserting_the_key_keeps_every_other_key_in_place():
    without, index = rc_signals.without_key(DOC, "remoteControlAtStartup")
    back = rc_signals.with_key_at(dict(without, added=1), "remoteControlAtStartup", True, index)

    assert list(without) == ["env", "hooks", "model", "theme"]
    assert index == 3
    assert list(back) == ["env", "hooks", "model", "remoteControlAtStartup", "theme", "added"]


def test_a_project_that_turns_remote_control_off_is_named(tmp_path):
    off = tmp_path / "off"
    (off / ".claude").mkdir(parents=True)
    (off / ".claude" / "settings.local.json").write_text(json.dumps({"remoteControlAtStartup": False}))
    on = tmp_path / "on"
    (on / ".claude").mkdir(parents=True)
    (on / ".claude" / "settings.json").write_text(json.dumps({"remoteControlAtStartup": True}))

    assert rc_signals.project_opt_out(str(off)) == str(off / ".claude" / "settings.local.json")
    assert rc_signals.project_opt_out(str(on)) is None
    assert rc_signals.project_opt_out(str(tmp_path / "none")) is None
