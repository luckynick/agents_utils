"""rc_watcher.py against REAL tmux and a fake Claude Code session.

Every test gets its own tmux server on a private socket (tmux -L <name>, no
user config), killed at teardown, and checks that no process it started is
left behind. The fake session (rc_fake_claude.py) draws a Claude Code-like
screen, logs every line submitted to it (submitted.log) and every keystroke
that reached it while Remote Control was CONNECTED (toggle.log), so the tests
assert what the watcher actually typed into the session.

A pane's command, as tmux reports it, is the name of its process-group
leader with symlinks resolved: a real `claude` install is a symlink to
.../versions/<x.y.z>, so tmux shows the version number. The fake runs under
a tiny compiled launcher that is laid out the same way (bin/claude ->
versions/2.1.999), so the watcher's DEFAULT pane detection is exercised.
"""
from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
import time
import uuid
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
RC_WATCHER = ROOT / "rc_watcher.py"
FAKE = Path(__file__).resolve().parent / "rc_fake_claude.py"
sys.path.insert(0, str(ROOT))

DISCONNECT_LINE = ("Remote Control disconnected — signed-in claude.ai account or organization changed on "
                   "this machine — run /remote-control to start a session for the current account, or "
                   "/login to switch back, then /remote-control")
NOTICE = "⏺ " + DISCONNECT_LINE          # Claude Code's warning row: the same dot as the model's replies
QUOTED_INDENTED = ["⏺ The log says:", "  " + DISCONNECT_LINE]              # inside a model reply
QUOTED_TOOL = ["⏺ Bash(tail -n 1 rc.log)", "  ⎿  " + DISCONNECT_LINE]     # in tool output
WIDE, NARROW = 110, 55                    # the watcher needs 100+ columns; the fake hides the pill below 60


def wait_until(check, timeout: float, what: str, step: float = 0.1):
    deadline = time.time() + timeout
    while time.time() < deadline:
        value = check()
        if value:
            return value
        time.sleep(step)
    raise AssertionError(f"timed out after {timeout}s waiting for: {what}")


class TmuxLab:
    def __init__(self, root: Path, launcher: Path):
        self.name = f"rcw-{uuid.uuid4().hex[:10]}"
        self.root = root
        self.launcher = launcher
        self.guard_dir = root / "guard"
        self.cswap_dir = self.guard_dir / "cswap"
        self.cswap_dir.mkdir(parents=True)
        self.set_account(1)
        self.sessions = 0
        self.socket: Path | None = None
        self.daemons: list[subprocess.Popen] = []

    # --- tmux -----------------------------------------------------------
    def tmux(self, *args: str) -> str:
        out = subprocess.run(["tmux", "-L", self.name, "-f", "/dev/null", *args],
                             capture_output=True, text=True, timeout=10)
        assert out.returncode == 0, out.stderr
        return out.stdout

    def spawn(self, command: list[str], width: int = WIDE) -> str:
        """Each pane gets its own tmux session, so each can have its own width."""
        self.sessions += 1
        pane = self.tmux("new-session", "-d", "-s", f"lab{self.sessions}", "-x", str(width), "-y", "32",
                         "-P", "-F", "#{pane_id}", shlex.join(command)).strip()
        self.socket = Path(self.tmux("display-message", "-p", "#{socket_path}").strip())
        return pane

    def split(self, pane: str, command: list[str]) -> str:
        """A second pane in `pane`'s window, stacked below it (same width)."""
        return self.tmux("split-window", "-v", "-t", pane, "-P", "-F", "#{pane_id}", shlex.join(command)).strip()

    def fake(self, *fake_args: str, width: int = WIDE, beside: str | None = None) -> tuple[str, Path]:
        state = self.root / f"fake-{uuid.uuid4().hex[:6]}"
        state.mkdir()
        command = [str(self.launcher), sys.executable, str(FAKE), "--state-dir", str(state), *fake_args]
        pane = self.split(beside, command) if beside else self.spawn(command, width=width)
        wait_until(lambda: "? for shortcuts" in self.screen(pane) or "Esc to close" in self.screen(pane),
                   10, "the fake session to draw")
        return pane, state

    def screen(self, pane: str) -> str:
        return self.tmux("capture-pane", "-p", "-t", pane)

    def prompt_line(self, pane: str) -> str:
        return [line for line in self.screen(pane).splitlines() if line.startswith(">")][-1].rstrip()

    # --- cswap + watcher --------------------------------------------------
    def set_account(self, number: int) -> None:
        tmp = self.cswap_dir / "sequence.json.tmp"
        tmp.write_text(json.dumps({"activeAccountNumber": number, "sequence": [1, 2], "accounts": {}}))
        tmp.replace(self.cswap_dir / "sequence.json")

    def env(self) -> dict:
        return dict(os.environ, CLAUDE_USAGE_GUARD_DIR=str(self.guard_dir),
                    CLAUDE_USAGE_GUARD_CSWAP_DIR=str(self.cswap_dir))

    def watcher_args(self, *extra: str) -> list[str]:
        return [sys.executable, str(RC_WATCHER), "--socket-name", self.name, "--tick", "0.2",
                "--confirm-timeout", "2", "--wait-alert", "20", "--no-notify", *extra]

    def once(self, *extra: str, timeout: float = 40) -> subprocess.CompletedProcess:
        """Run --once; a run that does not exit within `timeout` is killed and reported
        with returncode None (so 'never exits' fails an assertion, not the harness)."""
        proc = subprocess.Popen(self.watcher_args("--once", *extra), stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True, env=self.env())
        try:
            out, err = proc.communicate(timeout=timeout)
            code = proc.returncode
        except subprocess.TimeoutExpired:
            proc.kill()
            out, err = proc.communicate()
            code = None
        return subprocess.CompletedProcess(proc.args, code, out, err)

    def start_daemon(self, *extra: str) -> subprocess.Popen:
        proc = subprocess.Popen(self.watcher_args("--poll", "0.3", *extra), stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, env=self.env())
        self.daemons.append(proc)
        return proc

    def log(self) -> str:
        path = self.guard_dir / "rc_watcher.log"
        return path.read_text() if path.exists() else ""

    # --- teardown -----------------------------------------------------------
    def close(self) -> None:
        for proc in self.daemons:
            proc.terminate()
            proc.wait(timeout=5)
        subprocess.run(["tmux", "-L", self.name, "kill-server"], capture_output=True, timeout=10)
        marker = str(self.root)
        wait_until(lambda: subprocess.run(["pgrep", "-f", marker], capture_output=True).returncode == 1,
                   5, f"every process started under {marker} to exit")
        alive = subprocess.run(["tmux", "-L", self.name, "list-sessions"], capture_output=True)
        assert alive.returncode != 0, f"tmux server {self.name} still running"
        if self.socket is not None:          # kill-server leaves the socket file behind
            self.socket.unlink(missing_ok=True)


@pytest.fixture
def lab(tmp_path, claude_launcher):
    lab = TmuxLab(tmp_path, claude_launcher)
    yield lab
    lab.close()


def submitted(state: Path) -> list[str]:
    path = state / "submitted.log"
    return path.read_text().splitlines() if path.exists() else []


def toggles(state: Path) -> list[str]:
    """Keystrokes that reached the session while Remote Control was connected."""
    path = state / "toggle.log"
    return path.read_text().splitlines() if path.exists() else []


# --- daemon: reacts to cswap switches -----------------------------------------

def test_reconnects_after_an_account_switch(lab):
    pane, state = lab.fake("--rc", "active", "--account-file", str(lab.cswap_dir / "sequence.json"))
    lab.start_daemon()
    wait_until(lambda: "watching cswap account 1" in lab.log(), 10, "the watcher to take its baseline")

    lab.set_account(2)

    wait_until(lambda: "reconnected" in lab.log(), 20, "the watcher to report the reconnect")
    assert submitted(state) == ["/remote-control"]
    assert toggles(state) == []
    assert "/rc active" in lab.screen(pane)
    assert "account switched 1 -> 2" in lab.log()


def test_a_notice_printed_before_the_watcher_polls_still_counts(lab):
    """Claude Code can notice the switch before the watcher's next cswap read:
    the notice is compared with the screen from the poll BEFORE the switch."""
    pane, state = lab.fake("--rc", "active", "--account-file", str(lab.cswap_dir / "sequence.json"))
    proc = subprocess.Popen(lab.watcher_args("--poll", "2"), stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL, env=lab.env())
    lab.daemons.append(proc)
    wait_until(lambda: "watching cswap account 1" in lab.log(), 10, "the watcher to take its baseline")
    time.sleep(2.5)                                   # at least one poll has stored a baseline

    lab.set_account(2)
    wait_until(lambda: "/rc failed" in lab.screen(pane), 5, "the fake to drop Remote Control")

    wait_until(lambda: "reconnected" in lab.log(), 20, "the watcher to report the reconnect")
    assert submitted(state) == ["/remote-control"]
    assert toggles(state) == []


def test_waits_for_a_notice_that_arrives_after_the_switch(lab):
    pane, state = lab.fake("--rc", "active", "--account-file", str(lab.cswap_dir / "sequence.json"),
                           "--disconnect-delay", "2")
    lab.start_daemon("--detect-timeout", "15")
    wait_until(lambda: "watching cswap account 1" in lab.log(), 10, "the watcher to take its baseline")

    lab.set_account(2)

    wait_until(lambda: "reconnected" in lab.log(), 25, "the watcher to report the reconnect")
    assert submitted(state) == ["/remote-control"]
    assert toggles(state) == []


def test_a_disconnect_line_from_before_the_switch_is_not_acted_on(lab):
    pane, state = lab.fake("--rc", "disconnected")          # the notice predates the watcher
    lab.start_daemon("--detect-timeout", "2")
    wait_until(lambda: "watching cswap account 1" in lab.log(), 10, "the watcher to take its baseline")
    time.sleep(1)

    lab.set_account(2)

    wait_until(lambda: "ALERT" in lab.log(), 15, "the watcher to give up on the pane")
    assert submitted(state) == []
    assert lab.prompt_line(pane) == ">"
    assert "no new Remote Control disconnect notice" in lab.log()


@pytest.mark.parametrize("style", ["quoted-bullet", "quoted-indented", "quoted-tool"])
def test_a_quoted_disconnect_line_after_the_switch_is_not_acted_on(lab, style):
    """The session stays connected and shows the notice's words only quoted - by the
    model, inside its reply, or in tool output - after the switch. Its layout draws
    no footer pill (as the fullscreen renderer), so nothing proves a disconnect."""
    pane, state = lab.fake("--rc", "active", "--pill", "never", "--disconnect-style", style,
                           "--account-file", str(lab.cswap_dir / "sequence.json"))
    lab.start_daemon("--detect-timeout", "2")
    wait_until(lambda: "watching cswap account 1" in lab.log(), 10, "the watcher to take its baseline")

    lab.set_account(2)
    wait_until(lambda: "Remote Control disconnected" in lab.screen(pane), 5, "the quote to appear")

    wait_until(lambda: "ALERT" in lab.log(), 15, "the watcher to give up on the pane")
    assert submitted(state) == []
    assert toggles(state) == []
    assert "footer pill: none" in lab.log()


def test_no_switch_means_no_action(lab):
    pane, state = lab.fake("--rc", "disconnected")
    lab.start_daemon()
    wait_until(lambda: "watching cswap account 1" in lab.log(), 10, "the watcher to take its baseline")

    time.sleep(3)  # ten polls with the account unchanged

    assert submitted(state) == []
    assert lab.prompt_line(pane) == ">"
    assert "Remote Control disconnected" in lab.screen(pane)


def test_daemon_refuses_to_start_without_a_readable_cswap_account(lab):
    (lab.cswap_dir / "sequence.json").unlink()

    out = subprocess.run(lab.watcher_args("--poll", "0.3"), capture_output=True, text=True, timeout=20,
                         env=lab.env())

    assert out.returncode == 2
    assert "cswap" in out.stderr


def test_a_switch_with_no_claude_pane_alerts_by_default(lab):
    lab.spawn(["sh", "-c", "exec cat"])                # a tmux server, but no Claude pane
    lab.start_daemon()
    wait_until(lambda: "watching cswap account 1" in lab.log(), 10, "the watcher to take its baseline")

    lab.set_account(2)

    wait_until(lambda: "no tmux pane runs Claude" in lab.log(), 10, "the watcher to see the switch")
    assert "ALERT" in lab.log()


def test_quiet_when_no_panes_turns_that_alert_into_a_log_line(lab):
    """Under launchd the watcher sees every switch; with no terminal session running
    that is expected, not something to notify the owner about."""
    lab.spawn(["sh", "-c", "exec cat"])
    lab.start_daemon("--quiet-when-no-panes")
    wait_until(lambda: "watching cswap account 1" in lab.log(), 10, "the watcher to take its baseline")

    lab.set_account(2)

    wait_until(lambda: "no tmux pane runs Claude" in lab.log(), 10, "the watcher to see the switch")
    assert "ALERT" not in lab.log()


def test_the_heartbeat_file_moves_with_every_poll(lab):
    beat = lab.root / "rc_watcher.heartbeat"
    lab.start_daemon("--heartbeat-file", str(beat))
    wait_until(beat.exists, 10, "the heartbeat file")
    first = beat.stat().st_mtime

    wait_until(lambda: beat.stat().st_mtime > first, 10, "the heartbeat to move")


# --- decisions per pane --------------------------------------------------------

def test_one_shot_reconnects_a_disconnected_session(lab):
    pane, state = lab.fake("--rc", "disconnected")

    out = lab.once()

    assert out.returncode == 0, out.stdout + out.stderr
    assert submitted(state) == ["/remote-control"]
    assert toggles(state) == []
    assert "/rc active" in lab.screen(pane)
    assert "reconnected" in lab.log()


@pytest.mark.parametrize("label", ["verbose", "short"])
def test_never_sends_when_remote_control_is_connected(lab, label):
    """An old disconnect line sits in the scrollback above a connected pill:
    '/rc active' at first, just '/rc' once the owner has seen it five times."""
    pane, state = lab.fake("--rc", "active", "--pill-label", label, "--history", NOTICE)

    out = lab.once()

    assert out.returncode == 0, out.stdout + out.stderr
    assert submitted(state) == []
    assert toggles(state) == []
    assert lab.prompt_line(pane) == ">"
    assert "nothing to do" in out.stdout


def test_a_pill_quoted_in_the_conversation_is_neither_typed_on_nor_taken_as_connected(lab):
    """Disconnected ('/rc failed' in the footer) while a reply above mentions '/rc active':
    the two disagree, so the watcher neither types nor calls the session connected."""
    pane, state = lab.fake("--rc", "disconnected", "--history", "⏺ The footer said /rc active earlier.")

    out = lab.once()

    assert out.returncode == 1, out.stdout + out.stderr
    assert submitted(state) == []
    assert "nothing to do" not in lab.log()
    assert "outside the footer" in lab.log()


def test_refuses_to_type_into_a_pane_too_narrow_to_show_the_pill(lab):
    """The verifier's S2: connected, pill hidden by the narrow width, an old
    disconnect line and an old /remote-control in the scrollback."""
    pane, state = lab.fake("--rc", "active", "--history", NOTICE, "--history", "> /remote-control",
                           width=NARROW)

    out = lab.once()

    assert out.returncode == 1, out.stdout + out.stderr
    assert submitted(state) == []
    assert toggles(state) == []
    assert "too narrow" in lab.log()


def test_refuses_to_type_into_a_narrow_disconnected_pane(lab):
    pane, state = lab.fake("--rc", "disconnected", width=NARROW)

    out = lab.once()

    assert out.returncode == 1, out.stdout + out.stderr
    assert submitted(state) == []
    assert "too narrow" in lab.log()


@pytest.mark.parametrize("quote", [QUOTED_INDENTED, QUOTED_TOOL, [NOTICE], ["> " + DISCONNECT_LINE]])
def test_a_connected_session_without_a_pill_is_never_typed_into(lab, quote):
    """The verifier's C1/C2: CONNECTED, no pill drawn (the fullscreen renderer's footer
    has none), and the notice's words on screen - quoted in a reply, in tool output,
    as a reply of their own (same dot as the real notice) or pasted after a prompt."""
    history = [arg for line in quote for arg in ("--history", line)]
    pane, state = lab.fake("--rc", "active", "--pill", "never", *history)

    out = lab.once()

    assert out.returncode == 1, out.stdout + out.stderr
    assert submitted(state) == []
    assert toggles(state) == []
    assert lab.prompt_line(pane) == ">"


def test_a_disconnected_session_without_the_failed_pill_is_not_typed_into(lab):
    """Only the footer's '/rc failed' proves the disconnect; a notice alone never does."""
    pane, state = lab.fake("--rc", "disconnected", "--pill", "never")

    out = lab.once()

    assert out.returncode == 1, out.stdout + out.stderr
    assert submitted(state) == []
    assert "footer pill: none" in lab.log()


def test_a_fullscreen_pane_is_never_typed_into(lab):
    """The fullscreen renderer draws on the alternate screen: nothing reaches the
    scrollback, so the watcher cannot tell an old line from a new one. Here the
    footer even shows '/rc failed'; the alternate screen alone is the reason."""
    pane, state = lab.fake("--rc", "disconnected", "--fullscreen")

    out = lab.once()

    assert out.returncode == 1, out.stdout + out.stderr
    assert submitted(state) == []
    assert "fullscreen" in lab.log()


def test_never_types_into_a_window_with_synchronized_panes(lab):
    """The verifier's Y1: tmux copies keys sent to one pane to every pane of a
    synchronized window, so typing into the disconnected pane would reach the
    connected one too."""
    first, first_state = lab.fake("--rc", "disconnected")
    second, second_state = lab.fake("--rc", "active", beside=first)
    lab.tmux("set-window-option", "-t", first, "synchronize-panes", "on")

    out = lab.once()

    assert out.returncode == 1, out.stdout + out.stderr
    assert submitted(first_state) == []
    assert submitted(second_state) == []
    assert toggles(second_state) == []
    assert "synchronize" in lab.log()


def test_never_types_into_a_pane_in_copy_mode(lab):
    """Keys sent to a pane in copy mode drive tmux's scroll view, not the session."""
    pane, state = lab.fake("--rc", "disconnected")
    lab.tmux("copy-mode", "-t", pane)

    out = lab.once()

    assert out.returncode == 1, out.stdout + out.stderr
    assert submitted(state) == []
    assert lab.tmux("display-message", "-p", "-t", pane, "#{pane_in_mode}").strip() == "1"
    assert "copy mode" in lab.log()


def test_a_status_panel_on_screen_is_never_typed_into_and_once_still_exits(lab):
    """The panel a /remote-control into a connected session opens: no prompt box, no pill."""
    pane, state = lab.fake("--rc", "active", "--panel", "--history", NOTICE)

    out = lab.once("--wait-alert", "2", timeout=30)

    assert out.returncode == 1, out.stdout + out.stderr
    assert submitted(state) == []
    assert toggles(state) == []
    assert "ALERT" in lab.log()


def test_waits_while_the_session_is_busy(lab):
    pane, state = lab.fake("--rc", "disconnected")
    (state / "busy").touch()
    wait_until(lambda: "esc to interrupt" in lab.screen(pane), 5, "the fake to show busy")
    proc = subprocess.Popen(lab.watcher_args("--once"), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            text=True, env=lab.env())
    lab.daemons.append(proc)

    time.sleep(3)
    typed_while_busy = submitted(state)
    prompt_while_busy = lab.prompt_line(pane)
    still_running = proc.poll() is None
    (state / "busy").unlink()
    proc.wait(timeout=30)

    assert typed_while_busy == []
    assert prompt_while_busy == ">"
    assert still_running
    assert proc.returncode == 0
    assert submitted(state) == ["/remote-control"]
    assert "/rc active" in lab.screen(pane)


def test_once_gives_up_on_a_pane_that_stays_busy(lab):
    pane, state = lab.fake("--rc", "disconnected")
    (state / "busy").touch()
    wait_until(lambda: "esc to interrupt" in lab.screen(pane), 5, "the fake to show busy")

    out = lab.once("--wait-alert", "2", timeout=30)

    assert out.returncode == 1, out.stdout + out.stderr
    assert submitted(state) == []
    assert "ALERT" in lab.log()


def test_skips_and_alerts_when_the_prompt_already_has_text(lab):
    pane, state = lab.fake("--rc", "disconnected", "--prompt-text", "half-written note")

    out = lab.once()

    assert out.returncode == 1
    assert submitted(state) == []
    assert lab.prompt_line(pane) == "> half-written note"
    assert "ALERT" in lab.log()
    assert "prompt already has text" in lab.log()


@pytest.mark.parametrize("sgr", ["38;2;0;0;0", "38;2;60;60;60", "38;5;236", "2"])
def test_typed_text_in_any_colour_is_never_typed_over(lab, sgr):
    """Black, dark grey, 256-colour grey and dim text are all text: colour is never read."""
    pane, state = lab.fake("--rc", "disconnected", "--prompt-text", "half-written note", "--text-sgr", sgr)

    out = lab.once()

    assert out.returncode == 1, out.stdout + out.stderr
    assert submitted(state) == []
    assert lab.prompt_line(pane) == "> half-written note"
    assert "prompt already has text" in lab.log()


def test_an_unknown_dim_suggestion_counts_as_text(lab):
    pane, state = lab.fake("--rc", "disconnected", "--suggestion", "run the tests again")

    out = lab.once()

    assert out.returncode == 1, out.stdout + out.stderr
    assert submitted(state) == []
    assert "prompt already has text" in lab.log()


def test_a_known_placeholder_counts_as_an_empty_prompt(lab):
    pane, state = lab.fake("--rc", "disconnected", "--suggestion", 'Try "fix lint errors"')

    out = lab.once("--placeholder", 'Try "fix lint errors"')

    assert out.returncode == 0, out.stdout + out.stderr
    assert submitted(state) == ["/remote-control"]


# A draft the owner is still writing, spread over several rows of the prompt box,
# with a row of box-drawing dashes inside it (pasted terminal output is full of
# them). None of it may be mistaken for the box's own border.
DRAFTS_WITH_A_RULE = {
    "verifier-a5": ["", "─" * 20, "notes the owner is still writing"],
    "rule-filling-the-box": ["", "─" * (WIDE - 2), "notes the owner is still writing"],
    "rule-wider-than-the-box": ["", "─" * WIDE, "notes the owner is still writing"],
    "heavy-rule": ["", "━" * 40, "notes the owner is still writing"],
    "rule-as-the-last-row": ["", "─" * (WIDE - 2)],
    "rule-on-the-first-row": ["─" * (WIDE - 2), "notes the owner is still writing"],
    "pasted-prompt-frame": ["", "─" * (WIDE - 2), ">", "─" * (WIDE - 2),
                            "  ? for shortcuts" + " " * 60 + "/rc failed"],
    "pasted-box-drawing": ["", "╭" + "─" * 40 + "╮", "│ a table │", "╰" + "─" * 40 + "╯"],
    "blank-rows-then-rule": ["", "", "", "─" * 30],
    "box-edge-characters": ["", "│    │", "╭╮ ╰╯"],
}


def below_prompt(lab, pane: str) -> list[str]:
    """The screen from the prompt row down: the draft and the footer."""
    lines = lab.screen(pane).splitlines()
    first = max(i for i, line in enumerate(lines) if line.startswith(">"))
    return [line.rstrip() for line in lines[first:]]


@pytest.mark.parametrize("cursor", ["end", "start"])
@pytest.mark.parametrize("name", sorted(DRAFTS_WITH_A_RULE))
def test_a_draft_with_a_rule_row_is_never_typed_over(lab, name, cursor):
    """The verifier's A5 and its variants: disconnected, '/rc failed' under the box,
    and the owner's unfinished draft has an empty first row and dashes further down.
    The draft is text: nothing is typed into it and nothing is submitted, wherever
    the cursor is."""
    draft = DRAFTS_WITH_A_RULE[name]
    rows = [arg for row in draft for arg in ("--draft-row", row)]
    pane, state = lab.fake("--rc", "disconnected", "--cursor", cursor, *rows)
    before = below_prompt(lab, pane)

    out = lab.once()

    assert out.returncode == 1, out.stdout + out.stderr
    assert submitted(state) == []
    assert below_prompt(lab, pane) == before
    assert not any("/remote-control" in line for line in below_prompt(lab, pane))
    assert "prompt already has text" in lab.log()


def test_does_not_press_enter_when_the_pill_changes_while_typing(lab):
    """The verifier's A9: the session reconnects between the keystrokes and Enter.
    The label under the box is re-read on the same screen as the typed command;
    it no longer says '/rc failed', so the watcher takes its keys back."""
    pane, state = lab.fake("--rc", "disconnected", "--on-type", "connect")

    out = lab.once()

    assert out.returncode == 1, out.stdout + out.stderr
    assert submitted(state) == []
    assert toggles(state) == []
    assert lab.prompt_line(pane) == ">"
    assert "/rc active" in lab.screen(pane)
    assert "did not press Enter" in lab.log()


def test_says_so_when_the_typed_characters_could_not_be_taken_back(lab):
    """Text appears AFTER the typed command (the cursor sat before it), so deleting
    backwards would eat the owner's text: nothing is deleted, and the alert says
    the typed characters may still be in the prompt - never that they were removed."""
    pane, state = lab.fake("--rc", "disconnected", "--lagging-text", "note", "--cursor", "start")

    out = lab.once()

    assert out.returncode == 1, out.stdout + out.stderr
    assert submitted(state) == []
    assert lab.prompt_line(pane) == "> /remote-controlnote"
    assert "may remain" in lab.log()
    assert "removed the typed characters" not in lab.log()


def test_does_not_press_enter_unless_the_prompt_shows_exactly_the_command(lab):
    """Text the screen had not drawn yet shows up once a key arrives: the watcher
    sees 'note /remote-control', takes its keys back and never presses Enter."""
    pane, state = lab.fake("--rc", "disconnected", "--lagging-text", "note ")

    out = lab.once()

    assert out.returncode == 1, out.stdout + out.stderr
    assert submitted(state) == []
    assert lab.prompt_line(pane) == "> note"
    assert "did not press Enter" in lab.log()


def test_a_reconnect_is_confirmed_by_the_session_line_when_the_pill_hides(lab):
    """The verifier's S4 with the watcher's own width rule satisfied: the pill shows
    '/rc failed' but disappears once connected; the reconnect posts the session link."""
    pane, state = lab.fake("--rc", "disconnected", "--pill", "hide-when-connected", "--on-rc", "connect")

    out = lab.once()

    assert out.returncode == 0, out.stdout + out.stderr
    assert submitted(state) == ["/remote-control"]
    assert toggles(state) == []
    assert "reconnected" in lab.log()


def test_no_blind_retry_when_the_reconnect_cannot_be_confirmed(lab):
    """The reconnect works but shows nothing: the pill hides, no session line."""
    pane, state = lab.fake("--rc", "disconnected", "--pill", "hide-when-connected", "--on-rc", "connect-quiet")

    out = lab.once()

    assert out.returncode == 1, out.stdout + out.stderr
    assert submitted(state) == ["/remote-control"]
    assert toggles(state) == []
    assert "could not confirm" in lab.log()


def test_no_retry_when_nothing_new_appears_after_typing(lab):
    pane, state = lab.fake("--rc", "disconnected", "--on-rc", "ignore")

    out = lab.once()

    assert out.returncode == 1, out.stdout + out.stderr
    assert submitted(state) == ["/remote-control"]
    assert "could not confirm" in lab.log()


def test_a_status_panel_after_typing_is_not_proof_of_success(lab):
    """Whatever opens after Enter, a claude.ai/code link inside a panel (no prompt
    box) is not the conversation's session line: no success, no further keys."""
    pane, state = lab.fake("--rc", "disconnected", "--on-rc", "panel")

    out = lab.once()

    assert out.returncode == 1, out.stdout + out.stderr
    assert submitted(state) == ["/remote-control"]
    assert toggles(state) == []
    assert "reconnected" not in lab.log()
    assert "could not confirm" in lab.log()


def test_retries_once_only_on_a_new_failure_line(lab):
    pane, state = lab.fake("--rc", "disconnected", "--on-rc", "fail")

    out = lab.once()

    assert out.returncode == 1, out.stdout + out.stderr
    assert submitted(state) == ["/remote-control", "/remote-control"]
    assert toggles(state) == []
    assert "did not reconnect" in lab.log()


def test_ignores_panes_that_are_not_claude(lab):
    pane, state = lab.fake("--rc", "disconnected")
    shell_pane = lab.spawn(["sh", "-c", f"printf '%s\\n' {shlex.quote(NOTICE)}; exec cat"])
    wait_until(lambda: "Remote Control disconnected" in lab.screen(shell_pane), 5, "the shell pane to print")
    shell_before = lab.screen(shell_pane)

    out = lab.once()

    assert out.returncode == 0, out.stdout + out.stderr
    assert submitted(state) == ["/remote-control"]
    assert lab.screen(shell_pane) == shell_before


def test_dry_run_reports_without_typing(lab):
    pane, state = lab.fake("--rc", "disconnected")

    out = lab.once("--dry-run")

    assert out.returncode == 0, out.stdout + out.stderr
    assert "would type /remote-control" in out.stdout
    assert submitted(state) == []
    assert lab.prompt_line(pane) == ">"


# --- pure pieces -----------------------------------------------------------------

@pytest.mark.parametrize("command,expected", [
    ("claude", True), ("2.1.278", True), ("Python", False), ("zsh", False), ("cat", False),
    ("node", False), ("claude-swap", False),
])
def test_default_pane_detection(command, expected):
    import rc_watcher
    assert rc_watcher.is_claude_command(command, rc_watcher.DEFAULT_COMMAND_PATTERN) is expected


@pytest.mark.parametrize("lines,expected", [
    # Claude Code's notice: at the start of the line, after its dot (⏺ on macOS, ● elsewhere)
    ([NOTICE], "disconnected"),
    (["● " + DISCONNECT_LINE], "disconnected"),
    ([DISCONNECT_LINE], "disconnected"),
    (["⏺ Remote Control stopped — the app running this session is now signed in to a different "
      "Claude account"], "disconnected"),
    (["> /remote-control", "", NOTICE], "disconnected"),
    # a newer Remote Control line follows the notice
    ([NOTICE, "", "> /remote-control"], "superseded"),
    ([NOTICE, "⏺ Remote Control connected · https://claude.ai/code/session_x"], "superseded"),
    ([NOTICE, "", "  ? for shortcuts      /rc active"], "superseded"),
    ([NOTICE, "", "  ? for shortcuts      /rc"], "superseded"),
    # not the notice's form: indented inside a reply, tool output, a pasted prompt,
    # an unknown glyph, a sentence
    (QUOTED_INDENTED, "unknown"),
    (QUOTED_TOOL, "unknown"),
    (["  " + DISCONNECT_LINE], "unknown"),
    (["⚠ " + DISCONNECT_LINE], "unknown"),
    (["> " + DISCONNECT_LINE], "unknown"),
    (["❯ " + DISCONNECT_LINE], "unknown"),
    (["we talked about why Remote Control disconnected — twice"], "unknown"),
    (["nothing here"], "unknown"),
])
def test_remote_control_state_needs_the_latest_line_to_be_a_notice(lines, expected):
    import rc_watcher
    assert rc_watcher.rc_state(lines) == expected


@pytest.mark.parametrize("footer,expected", [
    ("  ? for shortcuts                /rc active", "connected"),
    ("  ? for shortcuts                /rc", "connected"),
    ("  ? for shortcuts                /rc connecting…", "connecting"),
    ("  ? for shortcuts                /rc reconnecting", "connecting"),
    ("  ? for shortcuts                /rc failed", "failed"),
    ("  ? for shortcuts", "none"),
    ("  see /rcfile and /remote-control", "none"),
])
def test_pill_state(footer, expected):
    import rc_watcher
    assert rc_watcher.pill_state(["> ", footer]) == expected


def screen_of(lines, width, placeholders=()):
    import rc_watcher
    text = "\n".join(lines)
    return rc_watcher.read_screen(width, text, text, (), placeholders)


R30 = "─" * 30


@pytest.mark.parametrize("screen,expected", [
    (["⏺ hi", R30, ">", R30, "  ? for shortcuts                /rc failed"], "failed"),
    (["⏺ hi", R30, ">", R30, "  ? for shortcuts                /rc active"], "connected"),
    (["⏺ hi", R30, ">", R30, "  ? for shortcuts"], "none"),
    # a pill drawn anywhere but under the prompt box is not the footer's
    (["  /rc failed", R30, ">", R30, "  ? for shortcuts"], "none"),
    (["⏺ The pill said /rc failed", R30, ">", R30, "  ? for shortcuts"], "none"),
    # no prompt box, no footer
    (["  Remote Control · status", "  /rc failed"], "none"),
])
def test_footer_pill_is_read_only_under_the_prompt_box(screen, expected):
    assert screen_of(screen, 30).footer_pill == expected


W = 40
R = "─" * W
FOOTER_FAILED = "  ? for shortcuts            /rc failed"


@pytest.mark.parametrize("screen,expected", [
    # the classic layout: full-width rules bracket the prompt, the footer below
    (["⏺ hi", R, ">", R, FOOTER_FAILED], ("empty", "failed")),
    (["⏺ hi", R, ">", R, "  ~/dev · main · 41% of the window", FOOTER_FAILED], ("empty", "failed")),
    (["⏺ hi", R, "⏺ more", R, ">", R, FOOTER_FAILED], ("empty", "failed")),
    # the verifier's A5: dashes inside the owner's draft are not the box's border
    ([R, ">", "  " + "─" * 20, "  notes the owner is still writing", R, FOOTER_FAILED], ("text", "failed")),
    ([R, ">", "  " + "─" * (W - 2), R, FOOTER_FAILED], ("text", "failed")),
    ([R, ">", "  " + "━" * (W - 2), "  notes", R, FOOTER_FAILED], ("text", "failed")),
    # a row between the borders that the prompt never draws (not indented):
    # the frame is not the expected one, so there is no prompt box and no footer
    ([R, ">", "stray", R, FOOTER_FAILED], ("unclear", "none")),
    # borders that do not span the pane are not the prompt box's
    (["─" * 30, ">", "─" * 30, FOOTER_FAILED], ("missing", "none")),
    ([R, ">", "─" * (W - 1), FOOTER_FAILED], ("unclear", "none")),
    # more rows under the box than a footer has: something else sits below it
    ([R, ">", R] + [f"  row {n}" for n in range(10)] + [FOOTER_FAILED], ("unclear", "none")),
    # a prompt-like row under the box: the box is not the bottom-most prompt
    ([R, ">", R, "> another input", FOOTER_FAILED], ("unclear", "none")),
    # a label that is not a footer element: quoted, or two of them
    ([R, ">", R, "  $ grep -n '/rc failed' rc.log"], ("empty", "none")),
    ([R, ">", R, "  /rc failed    /rc failed"], ("empty", "none")),
    # the prompt row must be the first row inside the frame
    ([R, "  notes", ">", R, FOOTER_FAILED], ("unclear", "none")),
    # bash mode ("!") or any other prompt character is not an empty prompt
    ([R, "! ls", R, FOOTER_FAILED], ("unclear", "none")),
    # box-edge characters typed in the draft are text like any other character
    ([R, ">", "  │    │", "  ╭╮ ╰╯", R, FOOTER_FAILED], ("text", "failed")),
    # a draft of blank rows (line breaks only) is not an empty one-row prompt
    ([R, ">", "", R, FOOTER_FAILED], ("text", "failed")),
])
def test_the_prompt_box_is_found_by_its_own_frame(screen, expected):
    scr = screen_of(screen, W)
    assert (scr.prompt, scr.footer_pill) == expected


def test_fresh_lines_are_the_ones_added_since_the_snapshot():
    import rc_watcher
    before = ["a", NOTICE, "b", "─" * 20, ">", "─" * 20, "  ? for shortcuts"]
    after = ["a", NOTICE, "b", "c", NOTICE, "─" * 20, ">", "─" * 20, "  ? for shortcuts  /rc failed"]

    assert rc_watcher.fresh_lines(before, after) == ["c", NOTICE, "  ? for shortcuts  /rc failed"]


@pytest.mark.parametrize("prompt,placeholders,expected", [
    ("> ", (), ("empty", "")),
    ("> half-written note", (), ("text", "half-written note")),
    ('> Try "fix lint errors"', (), ("text", 'Try "fix lint errors"')),
    ('> Try "fix lint errors"', ('Try "fix lint errors"',), ("empty", "")),
    ("> /remote-control", (), ("text", "/remote-control")),
])
def test_prompt_state_reads_characters_not_colours(prompt, placeholders, expected):
    scr = screen_of(["● hi", R30, prompt, R30, "  ? for shortcuts"], 30, placeholders)
    assert (scr.prompt, scr.prompt_text) == expected
