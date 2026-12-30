#!/usr/bin/env python3
"""claude-usage-guard: Remote Control reconnect watcher.

When `cswap auto` switches the signed-in claude.ai account, every running
Claude Code session stops Remote Control (the link that lets the owner drive
the session from the phone or the web) and prints

    Remote Control disconnected — signed-in claude.ai account or organization
    changed on this machine — run /remote-control to start a session ...

The session keeps running, but nobody can reach it remotely until someone
types /remote-control into it. A hook cannot run a slash command and the
model cannot run built-in commands, so this watcher does the typing for
sessions that run inside tmux (a terminal multiplexer: it can read any
pane's screen and type into it).

Typing /remote-control into a session that is still CONNECTED opens a status
panel (in VS Code it even disconnects), so the watcher types only on positive
proof that the session is disconnected right now, and refuses whenever it
cannot see:

1. the pane must be at least --min-width columns wide (Claude Code draws its
   Remote Control "pill" - "/rc active", later just "/rc", or "/rc failed" -
   only from 60 columns up; the default 100 leaves room for the rest of the
   footer). Narrower: alert, never type;
2. the pane must not be on tmux's alternate screen (#{alternate_on}): that is
   Claude Code's fullscreen renderer, whose conversation never reaches the
   scrollback and whose footer has no pill. Alert, never type;
3. REQUIRED STATE: the footer - the rows under the prompt box's bottom rule -
   must show the pill "/rc failed" (Claude Code sets that label in the same
   step that prints the disconnect notice), and no connected or connecting
   pill may be anywhere on screen. No pill, or a pill somewhere else: alert,
   never type;
4. the latest Remote Control line must be a disconnect notice ("Remote
   Control disconnected -" / "Remote Control stopped -" at column 0, after
   Claude Code's dot "⏺"/"●" or none), with no newer "/remote-control",
   session link or connected line after it. The dot is the same one the
   model's replies use, so this line cannot tell the notice from a quote; it
   only dates the failure (rule 3 proves it). Indented text (inside a reply,
   tool output under "⎿") never counts. After a switch, only lines that were
   NOT on screen before the switch count: the watcher keeps a copy of every
   Claude pane's screen from each cswap poll and compares against the copy
   taken before the switch;
5. tmux must deliver the keys to this session only: not when the window has
   synchronize-panes on (#{pane_synchronized}: tmux copies the keys to every
   pane of the window), not while the pane is in copy mode (#{pane_in_mode});
6. the prompt box is found by its OWN frame, and must be empty. Its frame is
   the two lowest rows that are one rule character ("─" or "━") repeated
   from column 0 across the pane, both identical; between them the first row
   must be the "> " prompt row and every further row indented by two spaces
   (the owner's text never reaches column 0, so dashes pasted into a draft
   can never pass for the border); under them at most a few footer rows, none
   a "> " row. The footer's label must be a free-standing "/rc …" element,
   exactly one. Any other layout: no box, no footer pill, so no typing (an
   alert). Empty means ONE row with nothing on it but an exactly known
   placeholder (--placeholder); every character, line break or box-drawing
   character counts as text: skip and alert. Colour is never read;
7. it types "/remote-control" and reads the screen back; it presses Enter
   only when one read shows the box holding exactly that on its single row,
   the footer still at "/rc failed" with no other label on screen, and the
   keys still reaching only this session. Otherwise it does not press Enter:
   it deletes what it typed when that visibly ends the box, checks it is
   gone, and its alert says whether the characters were removed or may
   remain.

After Enter, success is a positive sign: the footer pill says connected, or -
with the prompt box back on screen and no pill in the footer - a new line
with a claude.ai/code session link or "Remote Control connected" appears (a
link inside a panel or dialog does not count). A NEW disconnect/stopped line
with "/rc failed" still in the footer allows ONE more attempt. Anything else
within --confirm-timeout: alert and leave the pane alone - never a blind
retry.

An ALERT is a line in the log plus a macOS notification (osascript).

Modes
  (default)   poll cswap's active account every --poll seconds; on a change,
              handle every Claude pane as above, waiting up to
              --detect-timeout for the notice to appear.
  --once      handle every Claude pane now, using the whole scrollback (it
              cannot know when a line appeared), then exit: 0 = all fine,
              1 = something needed an alert, 2 = could not run. A pane that
              stays busy or shows no prompt box is given up after
              --wait-alert seconds (default 60 with --once), so the run
              always ends.
  --dry-run   report what it would do; never types.
  --quiet-when-no-panes   a switch while no tmux pane runs Claude is a log
              line, not an alert (the launchd agent runs with it: with no
              terminal session open that is the normal case).
  --heartbeat-file PATH   rewritten at every poll; rc_reconnect.py alerts
              when it goes stale (install_rc_agents.py --with-terminal).

Log: <guard dir>/rc_watcher.log (the guard's state dir: $CLAUDE_USAGE_GUARD_DIR
or ~/.claude/usage-guard). Only one typing instance runs at a time
(<guard dir>/rc_watcher.lock).
"""
from __future__ import annotations

import argparse
import difflib
import fcntl
import re
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, List, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent))
from guard_common import guard_dir, load_config  # noqa: E402
import cswap_accounts  # noqa: E402

LOG_FILE = "rc_watcher.log"
LOCK_FILE = "rc_watcher.lock"
LOG_MAX_BYTES = 256 * 1024
LOG_KEEP_LINES = 1000

# tmux names a pane after its process-group leader, symlinks resolved: a
# native install (~/.local/bin/claude -> .../versions/2.1.278) shows "2.1.278".
DEFAULT_COMMAND_PATTERN = r"^(claude|\d+\.\d+\.\d+)$"
DEFAULT_BUSY_MARKERS = ("esc to interrupt",)
DEFAULT_MIN_WIDTH = 100
RC_COMMAND = "/remote-control"

# Claude Code draws a warning-level system message at column 0 after the same
# dot the model's replies use ("⏺" on macOS, "●" elsewhere), so the glyph does
# NOT tell the notice from a quote; only the footer pill proves the state.
# Indented text (inside a reply, tool output under "⎿") is never the notice.
_DOT = r"(?:[⏺●] )?"
NOTICE_RE = re.compile(r"^" + _DOT + r"Remote Control (?:disconnected|stopped) — ")
CONNECTED_RE = re.compile(r"^\s*(?:\S{1,2}\s+)?Remote Control (?:connected|reconnected|session|active)\b")
SESSION_URL = "https://claude.ai/code"
ECHO_RE = re.compile(r"^\s*[>❯]\s*/(?:remote-control|rc)\b")
# The footer pill (Claude Code 2.1.278): "/rc active" (bare "/rc" once seen five
# times), "/rc connecting…", "/rc reconnecting", "/rc failed". PILL_RE finds a
# label anywhere, loosely (a connected-looking label anywhere must block typing);
# FOOTER_PILL_RE accepts only a free-standing footer element, never a quote.
PILL_RE = re.compile(r"(?<![\w/])/rc(?: (active|failed|reconnecting|connecting))?(?![\w/-])")
FOOTER_PILL_RE = re.compile(r"(?<!\S)/rc(?: (active|failed|reconnecting|connecting)…?)?(?!\S)")
# The prompt box (classic renderer): a full-width rule at column 0, the prompt
# row "> …" (or "❯ …"), further draft rows indented by two spaces, the same
# full-width rule again, then the footer. The owner's text never reaches column
# 0, so no row of the draft can pass for a border.
BORDER_CHARS = "─━"
PROMPT_ROW_RE = re.compile(r"^[>❯](?: |$)")
DRAFT_INDENT = "  "
FOOTER_MAX_ROWS = 6             # non-blank rows under the box: more means something else sits there
MAX_ATTEMPTS = 2
READBACK_SECONDS = 2.0          # how long to wait for the typed command to show in the prompt
CSWAP_FAILURE_ALERT_POLLS = 15  # consecutive unreadable polls before alerting
ONCE_SLACK_SECONDS = 30.0


# --------------------------------------------------------------------------
# Screen reading (pure)
# --------------------------------------------------------------------------

def is_claude_command(command: str, pattern: str) -> bool:
    return re.search(pattern, command) is not None


def _pill_labels(line: str) -> List[str]:
    return [m.group(1) or "active" for m in PILL_RE.finditer(line)]


def pill_state(lines: List[str]) -> str:
    """'connected' | 'connecting' | 'failed' | 'none' from the Remote Control pill
    on screen. Anything that reads as connected wins (the safe direction)."""
    labels = {label for line in lines for label in _pill_labels(line)}
    if "active" in labels:
        return "connected"
    if labels & {"connecting", "reconnecting"}:
        return "connecting"
    return "failed" if "failed" in labels else "none"


def is_connected_line(line: str) -> bool:
    """A line that shows Remote Control came back: a session link or a
    'Remote Control connected' row."""
    return SESSION_URL in line or CONNECTED_RE.match(line) is not None


def _supersedes(line: str) -> bool:
    return (ECHO_RE.match(line) is not None or is_connected_line(line)
            or bool(set(_pill_labels(line)) & {"active", "connecting", "reconnecting"}))


def rc_state(lines: List[str]) -> str:
    """'disconnected' when the latest Remote Control line is Claude Code's
    disconnect notice; 'superseded' when a newer /remote-control, session link,
    connected line or connected pill follows it; 'unknown' with no notice."""
    last_notice = -1
    for i, line in enumerate(lines):
        if NOTICE_RE.match(line):
            last_notice = i
    if last_notice < 0:
        return "unknown"
    if any(_supersedes(line) for line in lines[last_notice + 1:]):
        return "superseded"
    return "disconnected"


def fresh_lines(before: List[str], after: List[str]) -> List[str]:
    """Lines of `after` that were not in `before`: the output added (or redrawn)
    since the snapshot. Lines both screens share are matched in order."""
    matcher = difflib.SequenceMatcher(None, before, after, autojunk=False)
    out: List[str] = []
    for tag, _i1, _i2, j1, j2 in matcher.get_opcodes():
        if tag in ("insert", "replace"):
            out += after[j1:j2]
    return out


def _normal(text: str) -> str:
    return " ".join(text.split())


def is_border(line: str, width: int) -> bool:
    """A row of the prompt box's frame: one rule character repeated from column
    0 across the pane (tmux may leave the last column or two blank)."""
    return (len(line) >= max(width - 2, 1) and line[0] in BORDER_CHARS
            and line == line[0] * len(line))


@dataclass
class PromptBox:
    top: int                 # row of the top border
    bottom: int              # row of the bottom border
    rows: List[str]          # each draft row, the prompt character / indent removed
    footer: List[str]        # the rows under the bottom border


def find_prompt_box(lines: List[str], width: int) -> tuple:
    """(PromptBox, '') when the prompt box is found by its own frame, else
    (None, why). The frame is the two LOWEST full-width borders; between them
    only the prompt may stand (its '>' row first, every further row indented),
    and under them only a short footer. why == 'missing' when fewer than two
    borders are on screen (a panel or dialog covers the box); any other why
    means the screen does not have the expected layout: never guess then."""
    borders = [i for i, line in enumerate(lines) if is_border(line, width)]
    if len(borders) < 2:
        return None, "missing"
    top, bottom = borders[-2], borders[-1]
    if lines[top] != lines[bottom]:
        return None, "its two lowest full-width rules differ"
    inside = lines[top + 1:bottom]
    if not inside or not PROMPT_ROW_RE.match(inside[0]):
        return None, "the row under its top border is not a '>' prompt row"
    if any(row and not row.startswith(DRAFT_INDENT) for row in inside[1:]):
        return None, "a row between its borders is not an indented prompt row"
    footer = lines[bottom + 1:]
    shown = [row for row in footer if row.strip()]
    if len(shown) > FOOTER_MAX_ROWS:
        return None, f"{len(shown)} rows under it (a footer has at most {FOOTER_MAX_ROWS})"
    if any(PROMPT_ROW_RE.match(row) for row in shown):
        return None, "a '>' row under it"
    rows = [inside[0][2:]] + [row[len(DRAFT_INDENT):] for row in inside[1:]]
    return PromptBox(top, bottom, rows, footer), ""


def _footer_pill(box: Optional[PromptBox]) -> str:
    """Exactly one free-standing '/rc …' label on the footer rows, or 'none'."""
    if box is None:
        return "none"
    labels = [(m.group(1) or "active") for row in box.footer for m in FOOTER_PILL_RE.finditer(row)]
    if len(labels) != 1:
        return "none"
    return {"active": "connected", "failed": "failed"}.get(labels[0], "connecting")


def _prompt_state(box: Optional[PromptBox], why: str, placeholders=()) -> tuple:
    if box is None:
        return ("missing", "") if why == "missing" else ("unclear", why)
    text = _normal(" ".join(box.rows))
    if len(box.rows) > 1:                      # line breaks in the box are a draft
        return "text", text or f"({len(box.rows)} empty rows)"
    if not text or text in {_normal(p) for p in placeholders}:
        return "empty", ""
    return "text", text


def footer_pill(lines: List[str], width: int) -> str:
    """The Remote Control pill in the footer: the rows under the prompt box's
    bottom border. 'none' when the prompt box is not found by its frame, or the
    footer holds no free-standing label or more than one - a label anywhere
    else on screen (a welcome header, a quote) is not the footer's."""
    return _footer_pill(find_prompt_box(lines, width)[0])


def prompt_state(lines: List[str], width: int, placeholders=()) -> tuple:
    """('empty' | 'text' | 'missing' | 'unclear', text or why) for the prompt box
    (see find_prompt_box). Any character counts as text unless the box is one
    row whose whole content is exactly one of `placeholders`."""
    box, why = find_prompt_box(lines, width)
    return _prompt_state(box, why, placeholders)


@dataclass
class Screen:
    width: int
    history: List[str]       # scrollback + visible screen, wrapped lines joined
    visible: List[str]
    busy: bool
    pill: str                # anywhere on screen: connected | connecting | failed | none
    footer_pill: str         # under the prompt box only: connected | connecting | failed | none
    prompt: str              # empty | text | missing | unclear
    prompt_text: str         # the text (text) or why the layout was not recognised (unclear)
    prompt_rows: List[str] = field(default_factory=list)   # the box's rows, as drawn
    alternate: bool = False      # tmux alternate_on: the fullscreen renderer
    synchronized: bool = False   # tmux pane_synchronized: keys go to every pane of the window
    in_mode: bool = False        # tmux pane_in_mode: copy/view mode takes the keys


def read_screen(width: int, history: str, visible: str, busy_markers, placeholders=(),
                alternate: bool = False, synchronized: bool = False, in_mode: bool = False) -> Screen:
    hist = [line.rstrip() for line in history.splitlines()]
    vis = [line.rstrip() for line in visible.splitlines()]
    low = "\n".join(vis).lower()
    box, why = find_prompt_box(vis, width)
    prompt, text = _prompt_state(box, why, placeholders)
    return Screen(width=width, history=hist, visible=vis,
                  busy=any(m.lower() in low for m in busy_markers),
                  pill=pill_state(vis), footer_pill=_footer_pill(box), prompt=prompt, prompt_text=text,
                  prompt_rows=box.rows if box else [],
                  alternate=alternate, synchronized=synchronized, in_mode=in_mode)


def keys_blocked(scr: Screen) -> str:
    """Why keys sent to this pane would not (only) reach its session, or ''."""
    if scr.synchronized:
        return ("synchronize-panes is on for its tmux window: keys typed into this pane would be "
                "typed into every pane of the window")
    if scr.in_mode:
        return "the pane is in tmux copy mode (scrolled back): keys would drive tmux, not the session"
    if scr.alternate:
        return "the pane switched to tmux's alternate screen (fullscreen renderer)"
    return ""


# --------------------------------------------------------------------------
# tmux (the system boundary)
# --------------------------------------------------------------------------

class TmuxError(RuntimeError):
    pass


@dataclass
class Pane:
    id: str
    command: str
    where: str       # session:window.pane

    @property
    def label(self) -> str:
        return f"{self.id} ({self.where}, {self.command})"


class Tmux:
    def __init__(self, socket_name: Optional[str] = None, socket_path: Optional[str] = None):
        self.base = ["tmux"]
        if socket_name:
            self.base += ["-L", socket_name]
        if socket_path:
            self.base += ["-S", socket_path]

    def run(self, *args: str) -> str:
        try:
            out = subprocess.run(self.base + list(args), capture_output=True, timeout=15)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise TmuxError(f"tmux {' '.join(args[:1])} failed: {exc}") from exc
        if out.returncode != 0:
            raise TmuxError(out.stderr.decode("utf-8", "replace").strip() or f"tmux exit {out.returncode}")
        return out.stdout.decode("utf-8", "replace")

    def panes(self) -> List[Pane]:
        out = self.run("list-panes", "-a", "-F",
                       "#{pane_id}\t#{pane_current_command}\t#{session_name}:#{window_index}.#{pane_index}")
        panes = []
        for line in out.splitlines():
            parts = line.split("\t")
            if len(parts) == 3:
                panes.append(Pane(*parts))
        return panes

    def history(self, pane_id: str, history_lines: int) -> List[str]:
        out = self.run("capture-pane", "-p", "-J", "-t", pane_id, "-S", f"-{history_lines}")
        return [line.rstrip() for line in out.splitlines()]

    def visible(self, pane_id: str) -> List[str]:
        return [line.rstrip() for line in self.run("capture-pane", "-p", "-t", pane_id).splitlines()]

    def screen(self, pane_id: str, history_lines: int, busy_markers, placeholders=()) -> Screen:
        raw = self.run("display-message", "-p", "-t", pane_id,
                       "#{pane_width}\t#{alternate_on}\t#{pane_synchronized}\t#{pane_in_mode}").strip()
        flags = raw.split("\t")
        if len(flags) != 4 or not flags[0].isdigit() or any(f not in ("0", "1") for f in flags[1:]):
            raise ValueError(f"unexpected pane flags from tmux: {raw!r}")
        history = self.run("capture-pane", "-p", "-J", "-t", pane_id, "-S", f"-{history_lines}")
        visible = self.run("capture-pane", "-p", "-t", pane_id)
        return read_screen(int(flags[0]), history, visible, busy_markers, placeholders,
                           alternate=flags[1] == "1", synchronized=flags[2] == "1", in_mode=flags[3] == "1")

    def type_checked(self, pane_id: str, text: str) -> "Typed":
        """Type `text`, read the screen back, and press Enter only when ONE screen
        read shows the prompt box (found by its frame) holding exactly `text` on
        its single row, the footer still reading '/rc failed' with no other
        Remote Control label on screen, and the keys still reaching only this
        session. Otherwise take the typed characters back when they visibly end
        the box, check that they are gone, and report what happened."""
        self.run("send-keys", "-t", pane_id, "-l", text)
        deadline = time.time() + READBACK_SECONDS
        why = ""
        while True:
            time.sleep(0.1)
            scr = self.screen(pane_id, 0, ())
            if scr.prompt_rows == [text]:
                blocked = keys_blocked(scr)
                if blocked:
                    why = f"by then {blocked}"
                elif scr.footer_pill != "failed" or scr.pill != "failed":
                    why = (f"by the time it showed in the prompt the Remote Control label read "
                           f"{scr.footer_pill} under the prompt box and {scr.pill} on screen, not "
                           "'/rc failed'")
                else:
                    self.run("send-keys", "-t", pane_id, "Enter")
                    return Typed(True, text, False, "")
                break
            if time.time() >= deadline:
                break
        seen = " / ".join(scr.prompt_rows) if scr.prompt_rows else f"(no prompt box: {scr.prompt})"
        why = why or f"the prompt then showed {seen[:60]!r}, not exactly the command"
        if keys_blocked(scr) or not scr.prompt_rows or not scr.prompt_rows[-1].endswith(text):
            return Typed(False, seen, False, why)
        self.run("send-keys", "-t", pane_id, *(["BSpace"] * len(text)))
        return Typed(False, seen, self._gone(pane_id, text), why)

    def _gone(self, pane_id: str, text: str) -> bool:
        """The typed text no longer ends the prompt box (read back up to READBACK_SECONDS)."""
        deadline = time.time() + READBACK_SECONDS
        while True:
            time.sleep(0.1)
            rows = self.screen(pane_id, 0, ()).prompt_rows
            if rows and not rows[-1].endswith(text):
                return True
            if time.time() >= deadline:
                return False


@dataclass
class Typed:
    entered: bool       # Enter was pressed
    seen: str           # what the prompt box showed
    removed: bool       # the typed characters were deleted again, and the screen shows them gone
    why: str            # why Enter was not pressed


# --------------------------------------------------------------------------
# Log + alerts
# --------------------------------------------------------------------------

class Reporter:
    def __init__(self, notify: bool, log_path: Path):
        self.notify = notify
        self.log_path = log_path
        self.alerts = 0

    def log(self, msg: str) -> None:
        line = f"{time.strftime('%Y-%m-%dT%H:%M:%S')} {msg}"
        print(line, flush=True)
        try:
            self.log_path.parent.mkdir(parents=True, exist_ok=True)
            with open(self.log_path, "a") as f:
                f.write(line + "\n")
            if self.log_path.stat().st_size > LOG_MAX_BYTES:
                keep = self.log_path.read_text().splitlines()[-LOG_KEEP_LINES:]
                self.log_path.write_text("\n".join(keep) + "\n")
        except OSError as exc:
            print(f"(could not write {self.log_path}: {exc})", file=sys.stderr, flush=True)

    def alert(self, msg: str) -> None:
        self.alerts += 1
        self.log(f"ALERT {msg}")
        self.show(msg)

    def show(self, msg: str) -> None:
        """A macOS notification (osascript), when notifications are on."""
        if not self.notify:
            return
        safe = msg.replace("\\", "\\\\").replace('"', '\\"')
        script = f'display notification "{safe}" with title "Claude Remote Control"'
        try:
            done = subprocess.run(["osascript", "-e", script], capture_output=True, timeout=15)
            if done.returncode != 0:
                self.log(f"notification failed: {done.stderr.decode('utf-8', 'replace').strip()}")
        except (OSError, subprocess.TimeoutExpired) as exc:
            self.log(f"notification failed: {exc}")


# --------------------------------------------------------------------------
# Per-pane jobs
# --------------------------------------------------------------------------

@dataclass
class Job:
    pane: Pane
    trigger: str
    baseline: Optional[List[str]]    # screen before the switch; None = whole scrollback counts
    detect_deadline: float
    phase: str = "pending"           # pending | sent | done
    attempts: int = 0
    sent_at: float = 0.0
    sent_snapshot: List[str] = field(default_factory=list)
    waiting_since: Optional[float] = None
    waiting_why: str = ""
    wait_alerted: bool = False
    outcome: str = ""


@dataclass
class Options:
    command_pattern: str = DEFAULT_COMMAND_PATTERN
    busy_markers: tuple = DEFAULT_BUSY_MARKERS
    placeholders: tuple = ()
    min_width: int = DEFAULT_MIN_WIDTH
    confirm_timeout: float = 60.0
    detect_timeout: float = 180.0
    wait_alert: float = 1800.0
    give_up_waiting: bool = False    # --once: stop waiting after wait_alert instead of alerting and waiting on
    history_lines: int = 300
    tick: float = 1.0
    dry_run: bool = False


class Watcher:
    def __init__(self, tmux: Tmux, opts: Options, reporter: Reporter):
        self.tmux = tmux
        self.opts = opts
        self.r = reporter
        self.jobs: Dict[str, Job] = {}
        self.baselines: Dict[str, List[str]] = {}

    def claude_panes(self) -> List[Pane]:
        return [p for p in self.tmux.panes() if is_claude_command(p.command, self.opts.command_pattern)]

    def snapshot(self) -> Dict[str, List[str]]:
        """The current screen of every Claude pane (what 'before the switch' means)."""
        try:
            return {p.id: self.tmux.history(p.id, self.opts.history_lines) for p in self.claude_panes()}
        except TmuxError as exc:
            self.r.log(f"tmux unavailable for a snapshot: {exc}")
            return {}

    def start_jobs(self, trigger: str, detect_timeout: float, now: float,
                   baselines: Optional[Dict[str, List[str]]]) -> int:
        """baselines None: judge the whole scrollback (--once). Otherwise only lines
        that are not in the pane's baseline count; a pane with no baseline gets
        one now (lines already on its screen never count)."""
        panes = self.claude_panes()
        for pane in panes:
            base = None
            if baselines is not None:
                base = baselines.get(pane.id)
                if base is None:
                    base = self.tmux.history(pane.id, self.opts.history_lines)
                    self.r.log(f"{pane.label}: no screen copy from before the switch; only lines "
                               "printed from now on count")
            self.jobs[pane.id] = Job(pane, trigger, base, now + detect_timeout)
        self.r.log(f"{trigger}: {len(panes)} Claude pane(s): " + (", ".join(p.label for p in panes) or "-"))
        return len(panes)

    def pending(self) -> bool:
        return any(j.phase != "done" for j in self.jobs.values())

    def tick(self, now: float) -> None:
        try:
            live = {p.id: p for p in self.claude_panes()}
        except TmuxError as exc:
            self.r.log(f"tmux unavailable: {exc}")
            return
        for job in list(self.jobs.values()):
            if job.phase == "done":
                continue
            if job.pane.id not in live:
                self._finish(job, "gone", f"{job.pane.label}: pane closed or no longer runs Claude; nothing done")
                continue
            try:
                scr = self.tmux.screen(job.pane.id, self.opts.history_lines, self.opts.busy_markers,
                                       self.opts.placeholders)
                self._step(job, scr, now)
            except (TmuxError, ValueError) as exc:
                self._finish(job, "failed", f"{job.pane.label}: tmux error: {exc}", alert=True)

    def give_up(self, why: str) -> None:
        for job in self.jobs.values():
            if job.phase != "done":
                self._finish(job, "failed", f"{job.pane.label}: gave up ({why}); nothing more typed"
                             + (f"; last state: {job.waiting_why}" if job.waiting_why else ""), alert=True)

    def _finish(self, job: Job, outcome: str, msg: str, alert: bool = False) -> None:
        job.phase, job.outcome = "done", outcome
        if self.opts.dry_run:
            msg = "DRY-RUN " + msg
        (self.r.alert if alert else self.r.log)(msg)

    def _waiting(self, job: Job, scr: Screen, now: float) -> bool:
        """The session cannot take a command right now (busy, or no prompt box on
        screen: a dialog, menu or panel is open)."""
        if not (scr.busy or scr.prompt in ("missing", "unclear")):
            job.waiting_since, job.waiting_why = None, ""
            return False
        why = "busy" if scr.busy else "no prompt box on screen (a dialog or panel may be open)"
        job.waiting_why = f"session {why}"
        if job.waiting_since is None:
            job.waiting_since = now
            self.r.log(f"{job.pane.label}: waiting — session {why}")
        elif now - job.waiting_since >= self.opts.wait_alert:
            waited = int(now - job.waiting_since)
            if self.opts.give_up_waiting:
                self._finish(job, "failed", f"{job.pane.label}: Remote Control disconnected but the session "
                             f"could not take a command for {waited} s ({why}); nothing typed — run "
                             f"{RC_COMMAND} there by hand", alert=True)
            elif not job.wait_alerted:
                job.wait_alerted = True
                self.r.alert(f"{job.pane.label}: Remote Control disconnected; waited {waited} s for the "
                             f"session ({why}); still waiting")
        return True

    @staticmethod
    def _proven_disconnected(scr: Screen, state: str) -> bool:
        """The only state the watcher types in: Claude Code's '/rc failed' pill in
        the footer under the prompt box, no connected/connecting pill anywhere on
        screen, and a disconnect notice as the latest Remote Control line."""
        return state == "disconnected" and scr.footer_pill == "failed" and scr.pill == "failed"

    @staticmethod
    def _blocker(scr: Screen) -> str:
        return keys_blocked(scr)

    def _step(self, job: Job, scr: Screen, now: float) -> None:
        label = job.pane.label
        if scr.width < self.opts.min_width:
            self._finish(job, "narrow", f"{label}: pane is too narrow ({scr.width} columns, needs "
                         f"{self.opts.min_width}) to see the Remote Control pill; not typing — widen the "
                         f"window, then check it (or run {RC_COMMAND} there by hand)", alert=True)
            return
        if scr.alternate:
            self._finish(job, "blind", f"{label}: the session draws on tmux's alternate screen (Claude Code's "
                         "fullscreen renderer): its scrollback and footer pill cannot be read; not typing — "
                         f"use the classic renderer for tmux sessions, or run {RC_COMMAND} there by hand",
                         alert=True)
            return
        if job.phase == "sent":
            self._confirm(job, scr, now)
            return
        lines = scr.history if job.baseline is None else fresh_lines(job.baseline, scr.history)
        state = rc_state(lines)
        if not self._proven_disconnected(scr, state):
            job.waiting_since, job.waiting_why = None, ""
            if now < job.detect_deadline:
                return
            self._settle_without_typing(job, scr, state)
            return
        if self.opts.dry_run:
            self._dry_run(job, scr)
            return
        blocker = self._blocker(scr)
        if blocker:
            self._finish(job, "blocked", f"{label}: Remote Control disconnected but {blocker}; not typing — "
                         f"run {RC_COMMAND} there by hand", alert=True)
            return
        if scr.prompt == "text":
            self._finish(job, "skipped", f"{label}: Remote Control disconnected but the prompt already "
                         f"has text ({scr.prompt_text[:60]!r}); not typing over it — run {RC_COMMAND} "
                         "there by hand", alert=True)
            return
        if self._waiting(job, scr, now):
            return
        self._send(job, scr, now)

    def _settle_without_typing(self, job: Job, scr: Screen, state: str) -> None:
        label = job.pane.label
        seen = f"(footer pill: {scr.footer_pill}" + (
            f"; prompt box not recognised: {scr.prompt_text}" if scr.prompt == "unclear" else "") + ")"
        if scr.footer_pill == "connected":
            self._finish(job, "active", f"{label}: Remote Control already connected (pill in the footer); "
                         "nothing to do")
        elif scr.footer_pill == "connecting":
            self._finish(job, "unknown", f"{label}: Remote Control is still connecting; nothing typed — "
                         "check it in a minute", alert=True)
        elif scr.pill != scr.footer_pill:
            self._finish(job, "unknown", f"{label}: a Remote Control label ('/rc …') on screen outside the "
                         f"footer disagrees with the footer {seen}; nothing typed — check it by hand",
                         alert=True)
        elif state == "disconnected":
            self._finish(job, "unknown", f"{label}: a Remote Control disconnect notice is on screen but the "
                         f"footer under the prompt box does not read '/rc failed' {seen}, so nothing proves the "
                         "session is disconnected; nothing typed — check it by hand", alert=True)
        elif state == "superseded":
            self._finish(job, "unknown", f"{label}: a newer Remote Control line follows the last disconnect "
                         f"notice but no connected pill is showing {seen}; nothing typed — check it by hand",
                         alert=True)
        elif job.baseline is None:
            self._finish(job, "unknown", f"{label}: no Remote Control disconnect notice on screen and no "
                         f"connected pill {seen}; nothing typed — check it by hand", alert=True)
        else:
            self._finish(job, "unknown", f"{label}: no new Remote Control disconnect notice since the switch "
                         f"({self.opts.detect_timeout:g} s) and no connected pill {seen}; nothing typed — check "
                         "it by hand", alert=True)

    def _send(self, job: Job, scr: Screen, now: float) -> None:
        job.sent_snapshot = scr.history
        typed = self.tmux.type_checked(job.pane.id, RC_COMMAND)
        job.attempts += 1
        if not typed.entered:
            left = ("removed the typed characters" if typed.removed else
                    f"the typed characters may remain in the prompt ({typed.seen[:60]!r}): delete them")
            self._finish(job, "failed", f"{job.pane.label}: typed {RC_COMMAND} but {typed.why}; did not "
                         f"press Enter; {left} — check the session by hand", alert=True)
            return
        job.phase, job.sent_at = "sent", now
        self.r.log(f"{job.pane.label}: typed {RC_COMMAND} (attempt {job.attempts})")

    def _confirm(self, job: Job, scr: Screen, now: float) -> None:
        label = job.pane.label
        fresh = fresh_lines(job.sent_snapshot, scr.history)
        if scr.footer_pill == "connected":
            self._finish(job, "reconnected", f"{label}: reconnected — connected pill in the footer")
            return
        # A session line counts only in the conversation: with the prompt box back
        # (not inside a panel or dialog) and the footer no longer saying failed.
        if (scr.prompt in ("empty", "text") and scr.footer_pill == "none"
                and any(is_connected_line(line) for line in fresh)):
            self._finish(job, "reconnected", f"{label}: reconnected — new session line in the conversation")
            return
        if self._proven_disconnected(scr, rc_state(fresh)):   # a NEW failure line after our keystroke
            if job.attempts >= MAX_ATTEMPTS:
                self._finish(job, "failed", f"{label}: did not reconnect after {job.attempts} attempt(s) of "
                             f"{RC_COMMAND} (each ended in a new disconnect line); leaving it alone — "
                             "reconnect by hand", alert=True)
                return
            blocker = self._blocker(scr)
            if blocker:
                self._finish(job, "failed", f"{label}: {RC_COMMAND} failed and {blocker}; not typing again — "
                             "reconnect by hand", alert=True)
                return
            if scr.prompt == "text":
                self._finish(job, "failed", f"{label}: {RC_COMMAND} failed and the prompt now has text "
                             f"({scr.prompt_text[:60]!r}); not typing again — reconnect by hand", alert=True)
                return
            if self._waiting(job, scr, now):
                return
            self.r.log(f"{label}: a new disconnect line followed attempt {job.attempts}; trying once more")
            self._send(job, scr, now)
            return
        if now - job.sent_at >= self.opts.confirm_timeout:
            self._finish(job, "failed", f"{label}: could not confirm the reconnect {self.opts.confirm_timeout:g} "
                         "s after typing (no connected pill, no session line, no new failure line); not "
                         "typing again — check it by hand", alert=True)

    def _dry_run(self, job: Job, scr: Screen) -> None:
        blocker = self._blocker(scr)
        if blocker:
            verdict = f"would alert and not type: {blocker}"
        elif scr.prompt == "text":
            verdict = f"would skip and alert: prompt already has text ({scr.prompt_text[:60]!r})"
        elif scr.busy:
            verdict = "would wait: session busy"
        elif scr.prompt == "missing":
            verdict = "would wait: no prompt box on screen"
        else:
            verdict = f"would type {RC_COMMAND}"
        self._finish(job, "dry-run", f"{job.pane.label}: disconnect notice on screen, footer pill "
                     f"{scr.footer_pill}; {verdict}")

    def run_until_done(self, deadline: Optional[float] = None) -> None:
        while self.pending():
            if deadline is not None and time.time() >= deadline:
                self.give_up("--once time limit reached")
                return
            self.tick(time.time())
            if self.pending():
                time.sleep(self.opts.tick)


# --------------------------------------------------------------------------
# Modes
# --------------------------------------------------------------------------

BAD_OUTCOMES = {"failed", "skipped", "unknown", "narrow", "blind", "blocked"}


def run_once(watcher: Watcher) -> int:
    now = time.time()
    try:
        count = watcher.start_jobs("manual check", 0.0, now, baselines=None)
    except TmuxError as exc:
        watcher.r.log(f"cannot list tmux panes: {exc}")
        return 2
    if count == 0:
        return 0
    o = watcher.opts
    watcher.run_until_done(now + o.wait_alert + MAX_ATTEMPTS * (o.confirm_timeout + READBACK_SECONDS)
                           + ONCE_SLACK_SECONDS)
    return 1 if any(j.outcome in BAD_OUTCOMES for j in watcher.jobs.values()) else 0


def _beat(path: Optional[Path]) -> None:
    if path is None:
        return
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"{time.time():.3f}\n")
    except OSError:
        pass


def run_daemon(watcher: Watcher, read_account: Callable[[], Optional[str]], poll: float,
               quiet_no_panes: bool = False, heartbeat: Optional[Path] = None) -> int:
    """quiet_no_panes: a switch while no tmux pane runs Claude is a log line, not an
    alert (under launchd, with no terminal session open, that is the normal case).
    heartbeat: a file rewritten at every poll, so a supervisor can tell it runs."""
    r = watcher.r
    watcher.baselines = watcher.snapshot()        # taken BEFORE the account is read
    baseline = read_account()
    if baseline is None:
        print("rc_watcher: cannot read cswap's active account (sequence.json under the guard's "
              "cswap_dir / CLAUDE_USAGE_GUARD_CSWAP_DIR); refusing to run blind", file=sys.stderr)
        return 2
    r.log(f"watching cswap account {baseline} (poll {poll:g} s, dry_run={watcher.opts.dry_run})")
    _beat(heartbeat)
    failures = 0
    next_poll = time.time() + poll
    while True:
        now = time.time()
        if now >= next_poll:
            next_poll = now + poll
            _beat(heartbeat)
            snaps = watcher.snapshot()             # before reading: a copy that predates any switch seen now
            account = read_account()
            if account is None:
                failures += 1
                if failures == CSWAP_FAILURE_ALERT_POLLS:
                    r.alert(f"cannot read cswap's active account for {failures} polls; "
                            "a switch would go unnoticed")
            elif account == baseline:
                failures = 0
                watcher.baselines = snaps
            else:
                failures = 0
                trigger = f"account switched {baseline} -> {account}"
                baseline = account
                try:
                    count = watcher.start_jobs(trigger, watcher.opts.detect_timeout, now, watcher.baselines)
                except TmuxError as exc:
                    count = 0
                    r.log(f"cannot list tmux panes: {exc}")
                watcher.baselines = snaps
                if count == 0:
                    (r.log if quiet_no_panes else r.alert)(
                        f"{trigger}, but no tmux pane runs Claude; sessions outside tmux need "
                        f"{RC_COMMAND} typed by hand")
        if watcher.pending():
            watcher.tick(now)
        time.sleep(watcher.opts.tick)


def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Retype /remote-control into Claude Code tmux panes after "
                                            "a cswap account switch.")
    p.add_argument("--once", action="store_true", help="check every Claude pane now, then exit")
    p.add_argument("--dry-run", action="store_true", help="report what would be done; never type")
    p.add_argument("--poll", type=float, default=20.0, help="seconds between cswap account reads")
    p.add_argument("--tick", type=float, default=1.0, help="seconds between screen reads while working")
    p.add_argument("--confirm-timeout", type=float, default=60.0,
                   help="seconds to wait for a sign of success after typing")
    p.add_argument("--detect-timeout", type=float, default=180.0,
                   help="after a switch, seconds to wait for Claude Code's disconnect notice")
    p.add_argument("--wait-alert", type=float, default=None,
                   help="seconds a pane may stay busy/unready: the watcher alerts once and keeps waiting; "
                        "--once gives up (default 1800, with --once 60)")
    p.add_argument("--min-width", type=int, default=DEFAULT_MIN_WIDTH,
                   help="narrower panes are never typed into (Claude Code hides the pill below 60)")
    p.add_argument("--placeholder", action="append", default=[],
                   help="exact text that may stand in an empty prompt box (repeatable)")
    p.add_argument("--command-pattern", default=DEFAULT_COMMAND_PATTERN,
                   help="regex on tmux's pane_current_command that marks a Claude pane")
    p.add_argument("--busy-marker", action="append", default=None,
                   help="screen text meaning the session is busy (repeatable; default 'esc to interrupt')")
    p.add_argument("--history-lines", type=int, default=300,
                   help="scrollback lines read from each pane")
    p.add_argument("--socket-name", help="tmux -L socket name (default: the default tmux server)")
    p.add_argument("--socket-path", help="tmux -S socket path")
    p.add_argument("--no-notify", action="store_true", help="log alerts only; no macOS notification")
    p.add_argument("--quiet-when-no-panes", action="store_true",
                   help="a switch while no tmux pane runs Claude is logged, not alerted")
    p.add_argument("--heartbeat-file", help="file rewritten at every poll (for a supervisor)")
    return p.parse_args(argv)


def acquire_lock(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    fh = open(path, "a")
    try:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        fh.close()
        return None
    return fh


def main(argv: Optional[List[str]] = None) -> int:
    args = parse_args(argv)
    wait_alert = args.wait_alert if args.wait_alert is not None else (60.0 if args.once else 1800.0)
    opts = Options(command_pattern=args.command_pattern,
                   busy_markers=tuple(args.busy_marker or DEFAULT_BUSY_MARKERS),
                   placeholders=tuple(args.placeholder), min_width=args.min_width,
                   confirm_timeout=args.confirm_timeout, detect_timeout=args.detect_timeout,
                   wait_alert=wait_alert, give_up_waiting=args.once, history_lines=args.history_lines,
                   tick=args.tick, dry_run=args.dry_run)
    gdir = guard_dir()
    lock = None
    if not args.dry_run:
        lock = acquire_lock(gdir / LOCK_FILE)
        if lock is None:
            print(f"rc_watcher: another instance holds {gdir / LOCK_FILE}; not starting a second typist",
                  file=sys.stderr)
            return 2
    reporter = Reporter(notify=not args.no_notify and not args.dry_run, log_path=gdir / LOG_FILE)
    watcher = Watcher(Tmux(args.socket_name, args.socket_path), opts, reporter)
    try:
        if args.once:
            return run_once(watcher)
        cfg = load_config()
        return run_daemon(watcher, lambda: cswap_accounts.active_account(cfg), args.poll,
                          quiet_no_panes=args.quiet_when_no_panes,
                          heartbeat=Path(args.heartbeat_file).expanduser() if args.heartbeat_file else None)
    except KeyboardInterrupt:
        reporter.log("stopped")
        return 0


if __name__ == "__main__":
    sys.exit(main())
