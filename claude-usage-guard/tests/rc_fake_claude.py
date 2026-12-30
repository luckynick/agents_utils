#!/usr/bin/env python3
"""A stand-in for an interactive Claude Code session, for test_rc_watcher.py.

It runs inside a real tmux pane and draws its screen the way Claude Code's
classic renderer does: conversation lines are printed ONCE and scroll up into
tmux's scrollback, while the bottom region (busy line, the prompt box between
two rule lines, the footer) is redrawn in place. The footer carries the
Remote Control "pill", modelled on Claude Code 2.1.278 (read from its
program file):

- "/rc active" while connected, or just "/rc" once the owner has seen the
  verbose label five times (--pill-label short);
- "/rc failed" while an error has stopped Remote Control (after an account
  switch, for instance);
- not drawn at all when the terminal is narrower than PILL_MIN_WIDTH (60)
  columns, when a status panel covers the bottom, with --pill never (the
  fullscreen renderer draws no footer pill), or, with --pill
  hide-when-connected, only while connected (a reconnect whose success the
  pill does not show).

Claude Code draws its warning-level system messages - the Remote Control
disconnect notice among them - with the same dot the model's replies use
("⏺" on macOS), so the fake does too: the notice cannot be told from a
quote by its glyph.

The prompt box holds a draft of one or more rows (--draft-row): the first
row after "> ", every further row - and every row too long for the box,
wrapped - indented by two spaces, as Claude Code's input draws them. It reads
keystrokes typed into the pane: printable keys are inserted at the cursor
(--cursor end: after the draft; start: before its first character),
Backspace deletes the character before the cursor, Enter submits the whole
draft. Every submission is appended to <state dir>/submitted.log as one line
(a line break inside the draft written as the two characters \\n).
Submitting "/remote-control":
- while CONNECTED opens the status panel and writes a line to
  <state dir>/toggle.log (this is the mistake the watcher must never make;
  in VS Code it would even disconnect the session);
- while disconnected, per --on-rc: connect (prints a session line with a
  claude.ai/code link), connect-quiet (connects, prints nothing), fail
  (prints a new "Remote Control stopped -" line), panel (opens the status
  panel, which shows a claude.ai/code link, and stays disconnected) or
  ignore.
Any key typed while the status panel is open is also logged to toggle.log.
With --on-type connect, the first key typed into a disconnected session
reconnects it (the pill turns to "/rc active" before Enter can be pressed).

Control:
- <state dir>/busy existing = the session is working (busy line shown);
- --account-file: a cswap sequence.json; when its activeAccountNumber
  changes (after --disconnect-delay seconds), a connected session drops with
  Claude Code's notice (--disconnect-style notice) or stays connected and
  only shows the notice's words quoted (quoted-bullet: a model reply that
  starts with them; quoted-indented: inside a model reply; quoted-tool: in
  tool output under "⎿");
- --fullscreen: draw on the alternate screen, as the fullscreen renderer
  does (nothing reaches tmux's scrollback). The footer pill is still drawn,
  so a test can show the watcher refuses such a pane for that reason alone.

It exits by itself after --max-seconds so it can never outlive a test run.
"""
from __future__ import annotations

import argparse
import json
import os
import select
import shutil
import sys
import termios
import time
import tty
from pathlib import Path

DISCONNECT_LINE = ("Remote Control disconnected — signed-in claude.ai account or organization changed on "
                   "this machine — run /remote-control to start a session for the current account, or "
                   "/login to switch back, then /remote-control")
NOTICE = "⏺ "                 # Claude Code's dot before a warning-level system message (macOS)
ASSISTANT = "⏺ "              # ... and before the model's own text: the same glyph
QUOTES = {
    "quoted-bullet": [ASSISTANT + DISCONNECT_LINE],
    "quoted-indented": [ASSISTANT + "The log says:", "  " + DISCONNECT_LINE],
    "quoted-tool": [ASSISTANT + "Bash(tail -n 1 rc.log)", "  ⎿  " + DISCONNECT_LINE],
}
SESSION_LINE = NOTICE + "Remote Control connected · https://claude.ai/code/session_fake01"
FAIL_LINE = NOTICE + "Remote Control stopped — could not start a session (fake)"
PILL_MIN_WIDTH = 60           # Claude Code 2.1.278: the pill needs columns >= 60
DIM = "\x1b[2m"
RESET = "\x1b[0m"


def read_account(path: Path | None) -> str | None:
    if path is None:
        return None
    try:
        return str(json.loads(path.read_text()).get("activeAccountNumber"))
    except (OSError, ValueError):
        return None


class Fake:
    def __init__(self, args: argparse.Namespace):
        self.state_dir = Path(args.state_dir)
        self.rc = args.rc
        self.pill = args.pill
        self.pill_label = args.pill_label
        self.on_rc = args.on_rc
        self.text_sgr = args.text_sgr
        self.buffer = args.lagging_text or "\n".join(args.draft_row) or args.prompt_text
        self.cursor = len(self.buffer) if args.cursor == "end" else 0
        self.lagging = bool(args.lagging_text)
        self.on_type = args.on_type
        self.suggestion = args.suggestion
        self.panel = args.panel
        self.account_file = Path(args.account_file) if args.account_file else None
        self.account = read_account(self.account_file)
        self.disconnect_delay = args.disconnect_delay
        self.disconnect_style = args.disconnect_style
        self.fullscreen = args.fullscreen
        self.disconnect_at: float | None = None
        self.busy = False
        self.drawn = 0                     # rows of the bottom region on screen
        self.pending = [ASSISTANT + "Working on the owner's task.", ""]
        for line in args.history:
            self.pending += [line, ""]
        if self.rc == "disconnected":
            self.pending += [NOTICE + DISCONNECT_LINE, ""]

    # --- behaviour --------------------------------------------------------
    def note(self, name: str, text: str) -> None:
        with open(self.state_dir / name, "a") as f:
            f.write(text + "\n")

    def submitted(self, text: str) -> None:
        self.note("submitted.log", text.replace("\n", "\\n"))
        self.pending += [f"> {text.splitlines()[0] if text.splitlines() else ''}", ""]
        if text != "/remote-control":
            return
        if self.rc == "active":
            self.note("toggle.log", "remote-control typed while connected")
            self.panel = True
        elif self.on_rc == "connect":
            self.rc = "active"
            self.pending += [SESSION_LINE, ""]
        elif self.on_rc == "connect-quiet":
            self.rc = "active"
        elif self.on_rc == "fail":
            self.rc = "disconnected"
            self.pending += [FAIL_LINE, ""]
        elif self.on_rc == "panel":
            self.panel = True

    def key(self, data: str) -> None:
        if self.panel:
            if data == "\x1b":
                self.panel = False
            else:
                self.note("toggle.log", f"keys typed into the status panel: {data!r}")
            return
        if self.lagging:
            self.lagging = False
        if self.on_type == "connect" and self.rc == "disconnected":
            self.rc = "active"
        for ch in data:
            if ch in ("\r", "\n"):
                if self.buffer:
                    text, self.buffer, self.cursor = self.buffer, "", 0
                    self.submitted(text)
            elif ch in ("\x7f", "\b"):
                if self.cursor:
                    self.buffer = self.buffer[:self.cursor - 1] + self.buffer[self.cursor:]
                    self.cursor -= 1
            elif ch.isprintable():
                self.buffer = self.buffer[:self.cursor] + ch + self.buffer[self.cursor:]
                self.cursor += 1

    def poll_controls(self) -> bool:
        changed = False
        busy = (self.state_dir / "busy").exists()
        if busy != self.busy:
            self.busy, changed = busy, True
        account = read_account(self.account_file)
        if account is not None and self.account is not None and account != self.account:
            self.account = account
            self.disconnect_at = time.time() + self.disconnect_delay
        if self.disconnect_at is not None and time.time() >= self.disconnect_at:
            self.disconnect_at = None
            if self.rc == "active" and self.disconnect_style == "notice":
                self.rc = "disconnected"
                self.pending += [NOTICE + DISCONNECT_LINE, ""]
            elif self.rc == "active":
                self.pending += QUOTES[self.disconnect_style] + [""]
            changed = True
        return changed

    # --- drawing ------------------------------------------------------------
    def pill_text(self, width: int) -> str:
        if self.rc == "none" or self.pill == "never" or width < PILL_MIN_WIDTH:
            return ""
        if self.rc == "active" and self.pill == "hide-when-connected":
            return ""
        if self.rc == "disconnected":
            return "/rc failed"
        return "/rc active" if self.pill_label == "verbose" else "/rc"

    def bottom(self, width: int) -> list[str]:
        if self.panel:
            return ["", "  Remote Control · status · https://claude.ai/code/session_fake01",
                    "  Enter to disconnect · Esc to close"]
        rule = "─" * width
        shown = "" if self.lagging else self.buffer
        if shown:
            style = f"\x1b[{self.text_sgr}m" if self.text_sgr else ""
            span = max(1, width - 2)
            rows = [row[i:i + span] for row in shown.split("\n") for i in range(0, max(len(row), 1), span)]
            prompt = "\r\n".join(("> " if n == 0 else "  ") + style + row + RESET
                                  for n, row in enumerate(rows))
            if self.cursor == len(shown) and len(rows[-1]) < span:   # a full row: no room, not drawn
                prompt += "\x1b[7m \x1b[27m"
        elif self.suggestion:
            prompt = "> \x1b[7m" + self.suggestion[0] + "\x1b[27m" + DIM + self.suggestion[1:] + RESET
        else:
            prompt = "> \x1b[7m \x1b[27m"
        left = "  ? for shortcuts"
        pill = self.pill_text(width)
        footer = left + (" " * max(1, width - len(left) - len(pill) - 2) + pill if pill else "")
        busy = [DIM + "✻ Working… (12s · esc to interrupt)" + RESET, ""] if self.busy else []
        return busy + [rule, prompt, rule, footer]

    def render(self) -> None:
        width, _ = shutil.get_terminal_size((100, 30))
        out = []
        if self.drawn:                      # back to the first row of the bottom region, erase it
            out.append("\r" + (f"\x1b[{self.drawn - 1}A" if self.drawn > 1 else "") + "\x1b[J")
        out += [line + "\r\n" for line in self.pending]
        self.pending = []
        bottom = self.bottom(width)
        out.append("\r\n".join(bottom))
        self.drawn = sum(line.count("\r\n") + 1 for line in bottom)
        sys.stdout.write("".join(out))
        sys.stdout.flush()


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--state-dir", required=True)
    p.add_argument("--rc", choices=["active", "disconnected", "none"], default="active")
    p.add_argument("--pill", choices=["auto", "never", "hide-when-connected"], default="auto")
    p.add_argument("--pill-label", choices=["verbose", "short"], default="verbose")
    p.add_argument("--history", action="append", default=[],
                   help="conversation lines printed before the session starts (repeatable)")
    p.add_argument("--prompt-text", default="")
    p.add_argument("--draft-row", action="append", default=[],
                   help="a row of a multi-row draft in the prompt box (repeatable)")
    p.add_argument("--cursor", choices=["end", "start"], default="end",
                   help="where typed keys go: after the draft or before its first character")
    p.add_argument("--on-type", choices=["none", "connect"], default="none",
                   help="connect: the first key typed into a disconnected session reconnects it")
    p.add_argument("--text-sgr", default="", help="SGR parameters the typed text is drawn with")
    p.add_argument("--lagging-text", default="",
                   help="text already in the prompt that is not drawn until the next key arrives")
    p.add_argument("--suggestion", default="", help="dim placeholder text in an empty prompt box")
    p.add_argument("--panel", action="store_true", help="start with the Remote Control status panel open")
    p.add_argument("--on-rc", choices=["connect", "connect-quiet", "fail", "panel", "ignore"], default="connect")
    p.add_argument("--account-file", default="")
    p.add_argument("--disconnect-delay", type=float, default=0.0)
    p.add_argument("--disconnect-style", choices=["notice", *QUOTES], default="notice")
    p.add_argument("--fullscreen", action="store_true", help="draw on the alternate screen")
    p.add_argument("--max-seconds", type=float, default=120.0)
    args = p.parse_args()
    fake = Fake(args)
    fd = sys.stdin.fileno()
    saved = termios.tcgetattr(fd)
    tty.setcbreak(fd)
    if args.fullscreen:
        sys.stdout.write("\x1b[?1049h\x1b[H")
    deadline = time.time() + args.max_seconds
    try:
        fake.poll_controls()
        fake.render()
        while time.time() < deadline:
            ready, _, _ = select.select([fd], [], [], 0.1)
            changed = fake.poll_controls()
            if ready:
                data = os.read(fd, 1024).decode("utf-8", errors="replace")
                fake.key(data)
                changed = True
            if changed or fake.pending:
                fake.render()
    finally:
        if args.fullscreen:
            sys.stdout.write("\x1b[?1049l")
            sys.stdout.flush()
        termios.tcsetattr(fd, termios.TCSADRAIN, saved)
    return 0


if __name__ == "__main__":
    sys.exit(main())
