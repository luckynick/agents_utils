"""claude-usage-guard: Remote Control signals, read from files.

What rc_reconnect.py (the reconnect daemon) and rc_drill.py (the live drill)
read to decide and to prove. Nothing here acts on a session; the only write
is write_atomic, which the callers use for files they own.

- The VS Code extension's window log, one per window and launch:
  <logs>/<launch>/window<N>/exthost/Anthropic.claude-code/"Claude VSCode.log",
  rotated by VS Code at 5 MB into "Claude VSCode.1.log", .2 ... It holds the
  extension's own lines and every line the CLI writes to stderr:

    2026-10-10 18:42:51.584 [info] The signed-in account changed outside this window ...
    2026-10-10 18:42:52.611 [info] From claude: 2026-10-10T16:42:52.611Z [DEBUG] [bridge:sdk] State change: failed — ...
    2026-10-10T19:39:22.369Z [DEBUG] [bridge:repl] Reattaching to persisted bridge session ...

  The prefix is local time at the moment of writing (it moves with the Mac's
  time zone); a CLI line also carries the CLI's own UTC stamp. Times are
  taken from the CLI stamp only; extension lines are ordered by their
  position in the file (WindowLog numbers every line: Event.seq).
  A message is matched only at the start of the CLI's or the extension's
  message text, so a prompt or a command that merely quotes these words is
  never an event, and a webview message is reduced to its type (and, for the
  Remote Control toggle, its channel and direction): no payload is kept.
  Which live session a window holds (session_index), strongest sign first:
  the session id in a resumed session's spawn line; the CLI's pid in its
  temp-file names ("Writing to temp file: <path>.tmp.<pid>.<12 hex>", written
  since the session started, so a reused pid does not count); the session id
  in the webview's session-state message (2.1.282 only: 2.1.292+ log
  "<string>" in its place); the working directory in a spawn line (the
  config probe at every account switch writes one too); a session of the
  same folder already found in a window. A busy window rotates its launch and
  spawn lines out within a day; its CLI keeps writing temp files.
- The session registry ~/.claude/sessions/<pid>.json (never the *.key files). Its
  "bridgeSessionId" names the session's live Remote Control bridge, null while it is
  off. From 2.1.347 (2026-12-15) the CLI writes none of its "State change" and
  "[remote-bridge]" lines to the window log, so there that field is the only sign:
  SessionFiles turns its changes into the events those lines gave. A window whose
  log still has the lines is read from the log alone.
- ~/.claude.json: oauthAccount.accountUuid / organizationUuid, nothing else.
- A session transcript: its last "bridge-session" row names the account that
  owns the conversation's persisted Remote Control session.
- ~/.claude/settings.json: whether remoteControlAtStartup is set, and whether
  the file is byte for byte what json.dumps(indent=2) + newline gives (Claude
  Code's own format), the only case in which it may be rewritten.

Python 3.9 (the launchd python).
"""
from __future__ import annotations

import json
import os
import re
import stat
import subprocess
import tempfile
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple

SETTINGS_KEY = "remoteControlAtStartup"
LOG_NAME = "Claude VSCode.log"
EXTENSION_DIR = "Anthropic.claude-code"
ACCOUNT_CHANGED = "signed-in claude.ai account or organization changed"
DETAIL_MAX = 200
KEEP_EVENTS = 2000
READ_CHUNK = 4 * 1024 * 1024
TRANSCRIPT_TAIL = 4 * 1024 * 1024

_UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
# A CLI line: after the extension's "From claude: " or bare (a later line of the
# same stderr chunk), the CLI's UTC stamp and level, then its message.
_CLI = re.compile(r"^(?:\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\.\d{3} \[\w+\] From claude: )?"
                  r"(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?)Z \[[A-Z]+\] (.*)$")
# An extension line: local time of writing, level, message.
_EXT = re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\.\d{3} \[\w+\] (.*)$")
_CSE = r"(cse_[A-Za-z0-9]+)"
# The CLI's log templates (2.1.282-2.1.296 binaries). The owner change has three
# forms: "... under <cse> (<reason>) — stopping", "... (<reason>, episode already
# dead) — stopping" and "... under teleported session <cse> (<reason>) — latched
# only" (that branch closes the bridge's transport too); only the prefix is matched.
# Every line that decides how a bridge comes back is a reattach decision: the
# persisted session restored (restored_owner_match[_pinned]), a veto on the owner
# (a fresh, non-persisted session: "Reattach was vetoed on owner identity",
# "<Restored-pointer|Host-directed|Env-handoff> reattach vetoed: ..."), or a
# reattach whose owner could not be confirmed (restored_owner_unknown /
# restored_identity_unreadable, "... as named by the carrier; owner unconfirmed",
# "Host-directed reattach: ...", "Env-handoff reattach: ...").
_CLI_KINDS = (
    ("state", re.compile(r"^\[bridge:(?:sdk|repl)\] State change: ([a-z_]+)(?: — (.*))?$")),
    ("owner_changed", re.compile(r"^\[remote-bridge\] Signed-in account changed under (teleported session )?"
                                 + _CSE + r"(.*)$")),
    ("restored", re.compile(r"^\[bridge:(?:repl|sdk)\] Reattaching to persisted bridge session " + _CSE + r"[^(]*\(([^)]*)\)")),
    ("vetoed", re.compile(r"^\[bridge:(?:sdk|repl)\] (?:(Reattach) was vetoed on owner identity|"
                          r"(Restored-pointer|Host-directed|Env-handoff) reattach vetoed)")),
    ("carrier", re.compile(r"^\[bridge:(?:repl|sdk)\] Reattaching to the recorded bridge session " + _CSE)),
    ("unconfirmed", re.compile(r"^\[bridge:(?:repl|sdk)\] (Host-directed|Env-handoff) reattach: ")),
    ("created", re.compile(r"^\[remote-bridge\] Created session " + _CSE)),
    ("reattaching", re.compile(r"^\[remote-bridge\] Reattaching to session " + _CSE)),
    ("settings_seen", re.compile(r"^Detected change to (.*settings\.json)$")),
    # `.tmp.${process.pid}.${randomBytes(6).toString("hex")}` (2.1.296; 2.1.282 and 2.1.292 logs agree)
    ("tmp_write", re.compile(r"^Writing to temp file: .*\.tmp\.(\d+)\.[0-9a-f]+$")),
)
_OWNER_TAIL = re.compile(r"^\s*\(([^)]*)\)\s*(?:—\s*(.*?))?\s*$")
_EXT_KINDS = (
    ("flip_error", re.compile(r"^Remote Control could not be turned (on|off) for channel (\S+) after the "
                              r"remoteControlAtStartup setting changed: (.*)$")),
    ("layers_error", re.compile(r"^Could not read channel (\S+?)'s settings layers after the "
                                r"remoteControlAtStartup setting changed: (.*)$")),
    ("auto_enable_failed", re.compile(r"^Remote Control auto-enable failed: (.*)$")),
    ("account_outside", re.compile(r"^The signed-in account changed outside this window")),
    ("launch", re.compile(r"^Launching Claude on channel: (\S+)")),
    ("probe", re.compile(r"^Loading config cache by launching Claude \(no channel\)")),
    ("spawn", re.compile(r"^Spawning Claude with SDK query function - cwd: (.*?), permission mode: [^,]*, "
                         r"version: ([^,]*), .*, resume: (\S+)\s*$")),
)
_WEBVIEW = "Received message from webview: "
_TOGGLE = '"type":"toggle_remote_control"'
_SESSION_STATE = '"type":"update_session_state"'
_ENABLE = re.compile(r'"enable":(true|false)')
_CHANNEL = re.compile(r'"channelId":"([A-Za-z0-9]+)"')
_SESSION_ID = re.compile(r'"sessionId":"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})"')
_PREFILTER = re.compile(r"State change: |Signed-in account changed under|[Rr]eattach|Created session|could not be turned|"
                        r"settings layers after|auto-enable failed|changed outside this window|Launching Claude on "
                        r"channel|\(no channel\)|Spawning Claude with SDK|Received message from webview|"
                        r"Detected change to|Writing to temp file: ")
# Kinds kept in WindowLog.events (Remote Control history, and the CLI seeing settings.json
# change: the flip's delivery evidence); the others only feed indexes.
RC_KINDS = frozenset({"state", "owner_changed", "restored", "reattach_other", "vetoed", "created", "reattaching",
                      "toggle", "flip_error", "layers_error", "auto_enable_failed", "account_outside", "launch",
                      "probe", "spawn", "settings_seen", "file_bridge"})
# A pid's temp-file line counts for a session started at most this long after it.
PID_SLACK = 60.0
# A registry entry whose startedAt is this much before its pid's process started is stale.
START_SLACK = 300.0
START_CACHE_S = 60.0
# The reattach decision a bridge logs before it connects, and its label in a proof.
DECISIONS = ("restored", "vetoed", "reattach_other")
# A bridge minting or reattaching its session. A session with no persisted bridge record
# (Remote Control never connected in it) mints a fresh one and logs no decision at all:
# "Created session", ready, connected (2.1.296's fresh-mint path) - also a reconnect,
# labelled "no-decision" (after an account change, where a record exists, the CLI
# logs a decision: its absence there means the decision line's wording changed).
# "file_bridge": the same start, read from the session's file (SessionFiles) - there no
# decision line is expected, so its absence means nothing.
STARTS = ("created", "reattaching", "file_bridge")
NO_DECISION = "no-decision"
DECISION_LABEL = {"restored": "restored", "vetoed": "vetoed", "reattach_other": "reattach",
                  "created": NO_DECISION, "reattaching": NO_DECISION, "file_bridge": "session file"}
DECISION_TTL = 60.0
# A toggle-off in the window log explains a bridge that ends at most this long after it.
TOGGLE_OFF_S = 30.0
# "[bridge:sdk] Reattach was vetoed on owner identity" is logged when the rebuilt bridge
# attaches: the outcome of a reattach decision the CLI logged when it started rebuilding
# (on 2026-10-10T21:46Z: "Restored-pointer reattach vetoed" at :01.230, this at :02.342,
# connected at :02.841) - one reconnect, two lines.
ATTACH_VETO = "attach"


def short(value: object) -> str:
    """The first 8 characters of an id: enough to tell accounts apart, never the whole id."""
    return value[:8] if isinstance(value, str) else ""


def short_cse(cse: str) -> str:
    return cse[:12] + "…" if len(cse) > 12 else cse


def _epoch(text: str) -> Optional[float]:
    fmt = "%Y-%m-%dT%H:%M:%S.%f" if "." in text else "%Y-%m-%dT%H:%M:%S"
    try:
        return datetime.strptime(text, fmt).replace(tzinfo=timezone.utc).timestamp()
    except ValueError:
        return None


def iso(t: Optional[float]) -> str:
    if t is None:
        return "-"
    return datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


# --------------------------------------------------------------------------
# One log line -> one event
# --------------------------------------------------------------------------

@dataclass
class Event:
    kind: str
    seq: int = 0                    # position in the window's log family (file order)
    utc: Optional[float] = None     # the CLI's own UTC stamp (CLI lines only)
    state: str = ""                 # state: ready | connected | failed | policy_disabled | ...
    detail: str = ""                # a failure's text, a reattach reason, a path
    cse: str = ""                   # a Remote Control (bridge) session id
    channel: str = ""               # an extension channel id (one Claude tab)
    enable: Optional[bool] = None   # toggle / flip_error direction
    cwd: str = ""                   # spawn
    version: str = ""               # spawn
    resume: str = ""                # spawn: the resumed session id, or ""
    session_id: str = ""            # session_state
    probe: bool = False             # spawn: the config probe ("no channel"), not a session
    pid: int = 0                    # tmp_write: the CLI process that wrote the temp file
    read_at: Optional[float] = None  # when it was read, for a line that came while watching
    by_file: bool = False           # from the session's file (SessionFiles), not a log line

    def evidence(self) -> str:
        """What the line said, short and with nothing secret in it."""
        k = self.kind
        if k == "state":
            text = f"State change: {self.state}" + (f" — {self.detail}" if self.detail else "")
        elif k == "owner_changed":
            text = (f"stopped: signed-in account changed ({self.detail or 'owner_changed'}) under "
                    f"{short_cse(self.cse)}")
        elif k == "restored":
            text = f"reattached the persisted session {short_cse(self.cse)} (restored_owner_match)"
        elif k == "reattach_other":
            text = f"reattach ({self.detail})"
        elif k == "vetoed":
            text = ("reattach vetoed on owner identity: a fresh session, not persisted" if self.detail in ("", ATTACH_VETO)
                    else f"{self.detail} reattach vetoed: minting a fresh session")
        elif k in ("created", "reattaching"):
            text = f"{k} {short_cse(self.cse)}"
        elif k == "file_bridge":
            text = f"the session's file names the bridge {short_cse(self.cse)}"
        elif k == "toggle":
            text = f"webview toggle_remote_control enable={str(self.enable).lower()} channel {self.channel}"
        elif k in ("flip_error", "layers_error"):
            text = f"{k} {self.channel}: {self.detail}"
        elif k == "spawn":
            text = f"spawn {'probe ' if self.probe else ''}cwd {self.cwd} version {self.version}"
        else:
            text = k + (f" {self.channel}" if self.channel else "") + (f": {self.detail}" if self.detail else "")
        return (iso(self.utc) if self.utc is not None else f"line {self.seq}") + " " + text


def parse_line(line: str) -> Optional[Event]:
    """The Remote Control event a window-log line carries, or None."""
    line = line.rstrip("\r\n")
    if not _PREFILTER.search(line):
        return None
    m = _CLI.match(line)
    if m:
        return _cli_event(_epoch(m.group(1)), m.group(2))
    m = _EXT.match(line)
    if not m:
        return None
    msg = m.group(1)
    if msg.startswith(_WEBVIEW):
        if _TOGGLE in msg:
            ch, en = _CHANNEL.search(msg), _ENABLE.search(msg)
            return Event("toggle", channel=ch.group(1) if ch else "",
                         enable=(en.group(1) == "true") if en else None)
        if _SESSION_STATE in msg:
            sid = _SESSION_ID.search(msg)
            return Event("session_state", session_id=sid.group(1)) if sid else None
        return Event("webview")
    for kind, rx in _EXT_KINDS:
        k = rx.match(msg)
        if k is None:
            continue
        if kind == "flip_error":
            return Event(kind, enable=k.group(1) == "on", channel=k.group(2), detail=k.group(3)[:DETAIL_MAX])
        if kind == "layers_error":
            return Event(kind, channel=k.group(1), detail=k.group(2)[:DETAIL_MAX])
        if kind == "auto_enable_failed":
            return Event(kind, detail=k.group(1)[:DETAIL_MAX])
        if kind == "launch":
            return Event(kind, channel=k.group(1))
        if kind == "spawn":
            resume = k.group(3) if _UUID.match(k.group(3)) else ""
            return Event(kind, cwd=k.group(1), version=k.group(2).strip(), resume=resume)
        return Event(kind)
    return None


def _cli_event(utc: Optional[float], msg: str) -> Optional[Event]:
    for kind, rx in _CLI_KINDS:
        k = rx.match(msg)
        if k is None:
            continue
        if kind == "state":
            return Event(kind, utc=utc, state=k.group(1), detail=(k.group(2) or "")[:DETAIL_MAX])
        if kind == "restored":
            reason = k.group(2)
            if "restored_owner_match" in reason:
                return Event("restored", utc=utc, cse=k.group(1), detail=reason)
            return Event("reattach_other", utc=utc, cse=k.group(1), detail=reason[:DETAIL_MAX])
        if kind == "owner_changed":
            tail = _OWNER_TAIL.match(k.group(3))
            detail = (tail.group(1) if tail else "owner_changed")
            if k.group(1):
                detail += ", teleported session"
            if tail and tail.group(2) and tail.group(2) != "stopping":
                detail += f", {tail.group(2)}"
            return Event(kind, utc=utc, cse=k.group(2), detail=detail[:DETAIL_MAX])
        if kind == "vetoed":
            return Event(kind, utc=utc, detail=ATTACH_VETO if k.group(1) else k.group(2))
        if kind == "carrier":
            return Event("reattach_other", utc=utc, cse=k.group(1), detail="named by the carrier; owner unconfirmed")
        if kind == "unconfirmed":
            return Event("reattach_other", utc=utc, detail=f"{k.group(1)}; owner unconfirmed")
        if kind in ("created", "reattaching"):
            return Event(kind, utc=utc, cse=k.group(1))
        if kind == "settings_seen":
            return Event(kind, utc=utc, detail=k.group(1))
        if kind == "tmp_write":
            return Event(kind, utc=utc, pid=int(k.group(1)))
        return Event(kind, utc=utc)
    return None


def is_account_change_failure(e: Event) -> bool:
    return e.kind == "owner_changed" or (e.kind == "state" and e.state == "failed" and ACCOUNT_CHANGED in e.detail)


def is_login_failure(detail: str) -> bool:
    """A failure that names /login and not the account change: a broken login no flip repairs."""
    return "/login" in detail and ACCOUNT_CHANGED not in detail


# --------------------------------------------------------------------------
# A window's log, read as it grows
# --------------------------------------------------------------------------

def window_label(path: Path) -> str:
    """'<launch>/<windowN>' for .../<launch>/<windowN>/exthost/Anthropic.claude-code/Claude VSCode.log"""
    p = Path(path)
    return f"{p.parents[3].name}/{p.parents[2].name}"


def _rotation_number(path: Path) -> Optional[int]:
    m = re.match(r"^Claude VSCode\.(\d+)\.log$", path.name)
    return int(m.group(1)) if m else None


class WindowLog:
    """One window's 'Claude VSCode.log', with VS Code's rotated copies.

    load() reads the rotated files (oldest first) and the live file once;
    poll() reads what was appended since, following a rotation (the live
    file renamed to .1.log and a new one started). Every line gets the next
    sequence number; Remote Control events are kept (bounded), and the ids a
    window names - session ids (a resumed session's spawn line; the webview's
    session-state messages on 2.1.282), CLI pids (temp-file names, with the
    newest UTC stamp each was seen at), working directories, channels - are
    indexed."""

    def __init__(self, path: Path, keep: int = KEEP_EVENTS):
        self.path = Path(path)
        self.label = window_label(self.path)
        self.keep = keep
        self.events: List[Event] = []
        self.seq = 0
        self.session_ids: Set[str] = set()
        self.pids: Dict[int, float] = {}
        self.cwds: Set[str] = set()
        self.channels: List[str] = []
        self.versions: Set[str] = set()
        self.webview_requests = 0
        self.last_webview_seen: Optional[float] = None   # wall time a new webview request was read
        self.loaded = False
        self._ino: Optional[int] = None
        self._pos = 0
        self._buf = b""
        self._after_probe = False

    # --- reading -------------------------------------------------------------
    def rotated(self) -> List[Path]:
        found = [(n, p) for p in self.path.parent.glob("Claude VSCode.*.log")
                 for n in [_rotation_number(p)] if n is not None]
        return [p for n, p in sorted(found, reverse=True)]

    def load(self) -> List[Event]:
        new: List[Event] = []
        for p in self.rotated():
            new += self._read(p, 0, final=True)
        try:
            st = self.path.stat()
        except OSError:
            self.loaded = True
            return new
        self._ino, self._pos, self._buf = st.st_ino, 0, b""
        new += self._read(self.path, 0, final=False)
        self.loaded = True
        return new

    def poll(self) -> List[Event]:
        if not self.loaded:
            return self.load()
        try:
            st = self.path.stat()
        except OSError:
            return []
        new: List[Event] = []
        if self._ino is not None and st.st_ino != self._ino:
            old = self._find(self._ino)
            if old is not None:
                new += self._read(old, self._pos, final=True)
            self._ino, self._pos, self._buf = st.st_ino, 0, b""
        elif st.st_size < self._pos:
            self._pos, self._buf = 0, b""
        self._ino = st.st_ino
        new += self._read(self.path, self._pos, final=False)
        return new

    def mtime(self) -> float:
        try:
            return self.path.stat().st_mtime
        except OSError:
            return 0.0

    def names_pid(self, pid: int, started: Optional[float]) -> bool:
        """The CLI process `pid` wrote a temp file into this window's log since `started`
        (a pid is reused once its process is gone: older lines are another process's)."""
        seen = self.pids.get(pid)
        return seen is not None and (started is None or seen >= started - PID_SLACK)

    def _find(self, ino: int) -> Optional[Path]:
        for p in self.rotated()[::-1]:
            try:
                if p.stat().st_ino == ino:
                    return p
            except OSError:
                continue
        return None

    def _read(self, path: Path, start: int, final: bool) -> List[Event]:
        out: List[Event] = []
        try:
            f = open(path, "rb")
        except OSError:
            return out
        with f:
            f.seek(start)
            pos = start
            while True:
                chunk = f.read(READ_CHUNK)
                if not chunk:
                    break
                pos += len(chunk)
                data = self._buf + chunk
                lines = data.split(b"\n")
                self._buf = lines.pop()
                out += self._lines(lines)
        if final:
            if self._buf:
                out += self._lines([self._buf])
            self._buf = b""
        else:
            self._pos = pos
        return out

    def _lines(self, lines: List[bytes]) -> List[Event]:
        out: List[Event] = []
        for raw in lines:
            self.seq += 1
            ev = parse_line(raw.decode("utf-8", "replace"))
            if ev is None:
                continue
            ev.seq = self.seq
            ev.read_at = time.time() if self.loaded else None
            self._index(ev)
            if ev.kind in RC_KINDS:
                out.append(ev)
                self.events.append(ev)
        self._trim()
        return out

    def _trim(self) -> None:
        if len(self.events) > self.keep:
            del self.events[:len(self.events) - self.keep]

    def add(self, ev: Event) -> None:
        """An event read elsewhere (SessionFiles), placed after every line read so far."""
        self.seq += 1
        ev.seq, ev.by_file = self.seq, True
        self.events.append(ev)
        self._trim()

    def logs_bridges(self, started: Optional[float]) -> bool:
        """The log itself said 'connected' since `started`: this CLI still writes its
        Remote Control lines."""
        return any(e.kind == "state" and e.state == "connected" and not e.by_file
                   and (started is None or (e.utc or 0.0) >= started - PID_SLACK) for e in self.events)

    def _index(self, ev: Event) -> None:
        if ev.kind == "probe":
            self._after_probe = True
        elif ev.kind == "launch":
            self._after_probe = False
            self.channels.append(ev.channel)
        elif ev.kind == "spawn":
            ev.probe = self._after_probe
            self._after_probe = False
            if ev.cwd:
                self.cwds.add(ev.cwd)
            if ev.version:
                self.versions.add(ev.version)
            if ev.resume:
                self.session_ids.add(ev.resume)
        elif ev.kind == "session_state":
            self.session_ids.add(ev.session_id)
        elif ev.kind == "tmp_write" and ev.utc is not None:
            self.pids[ev.pid] = max(ev.utc, self.pids.get(ev.pid, ev.utc))
        if ev.kind in ("webview", "toggle"):        # a request from the webview: someone at the keyboard
            self.webview_requests += 1
            if self.loaded:
                self.last_webview_seen = time.time()


def window_logs(root: Path, max_age_days: float, now: Optional[float] = None) -> List[Path]:
    """Every window log under <root>/<launch>/window<N>/exthost/Anthropic.claude-code/
    whose family changed within max_age_days."""
    now = time.time() if now is None else now
    out = []
    for p in Path(root).glob(f"*/window*/exthost/{EXTENSION_DIR}/{LOG_NAME}"):
        try:
            newest = max(q.stat().st_mtime for q in [p, *p.parent.glob("Claude VSCode.*.log")])
        except OSError:
            continue
        if now - newest <= max_age_days * 86400:
            out.append(p)
    return sorted(out)


# --------------------------------------------------------------------------
# A window's Remote Control state, and the proof of a reconnect
# --------------------------------------------------------------------------

TURNED_OFF = "turned off with its toggle (the owner's choice)"
TURNED_ON = "turned on with its toggle"
STOPPED = "stopped: signed-in account changed (owner_changed)"


def _paired(events: List[Event]) -> List[Tuple[Event, Event]]:
    """(reattach decision, 'State change: connected') pairs, in file order: each
    connected line that follows a reconnect not used yet. One reconnect is a
    decision line, the attach-time veto that is its outcome, and the 'Created
    session' / 'Reattaching to session' line of the bridge it starts, in whichever
    order the CLI logs them; a reconnect with no decision at all (a first-ever
    connect: 'Created session', ready, connected) pairs as its start line, labelled
    no-decision. A connected line with none of these before it is not a reconnect
    (a proactive transport refresh logs exactly that, seen 2026-10-12T03:20Z). A
    reconnect older than DECISION_TTL (by the CLI's UTC stamps) when a connected line
    comes is void: it did not come up (real reconnects connect 0.5-1.5 s after their
    decision), so a connected line much later is not its. No line is attributed to a
    tab."""
    out: List[Tuple[Event, Event]] = []
    pending: List[Dict[str, Optional[Event]]] = []     # {"decision", "outcome", "start"}

    def age(d: Event, e: Event) -> float:
        return 0.0 if d.utc is None or e.utc is None else e.utc - d.utc

    def first(p: Dict[str, Optional[Event]]) -> Event:
        return min((x for x in p.values() if x is not None), key=lambda x: x.seq)

    def last(p: Dict[str, Optional[Event]]) -> Event:
        return max((x for x in p.values() if x is not None), key=lambda x: x.seq)

    def owner(e: Event, free: str, ok=lambda p: True) -> Optional[Dict[str, Optional[Event]]]:
        return next((p for p in pending if p[free] is None and ok(p) and age(first(p), e) <= DECISION_TTL), None)

    for e in events:
        if e.kind in DECISIONS and e.kind == "vetoed" and e.detail == ATTACH_VETO:
            p = owner(e, "outcome", lambda p: not (p["decision"] is not None and p["decision"].kind == "vetoed"
                                                   and p["decision"].detail == ATTACH_VETO))
            if p is not None:
                p["outcome"] = e                   # the outcome of a reconnect already counted
            else:
                pending.append({"decision": e, "outcome": None, "start": None})
        elif e.kind in DECISIONS:
            p = owner(e, "decision", lambda p: p["outcome"] is None)
            if p is not None:
                p["decision"] = e                  # the decision of a session already started
            else:
                pending.append({"decision": e, "outcome": None, "start": None})
        elif e.kind in STARTS:
            p = owner(e, "start")
            if p is not None:
                p["start"] = e                     # the session a decision already counted starts
            else:
                pending.append({"decision": None, "outcome": None, "start": e})
        elif e.kind == "state" and e.state == "connected":
            pending = [p for p in pending if age(last(p), e) <= DECISION_TTL]
            if pending:
                p = pending.pop(0)
                out.append((p["outcome"] or p["decision"] or p["start"], e))
    return out


def window_state(events: List[Event], live: int = 1) -> Tuple[str, str, Optional[float]]:
    """('up' | 'connecting' | 'down' | 'off' | 'unknown', detail, UTC of that line)
    from the window's latest bridge line or Remote Control toggle.

    'off': the owner turned Remote Control off with the webview toggle and has not
    turned it on since. The CLI logs no state line for that (seen on 2026-09-08:
    nothing between the toggle off and the next toggle on, 4 minutes later), so the
    toggle line is the only sign. A toggle on with no state line after it yet is
    'connecting'.

    live > 1: the window holds that many live sessions (Claude tabs). Their lines
    interleave in one log and a bridge line does not name its tab, so the window is
    judged by its bridges: down while a bridge an account change stopped is not back
    (down_bridges); otherwise up when a bridge connected since the last account
    change, whatever another tab logs after it (a broken login the flip turned on)."""
    if live > 1:
        needed, anchor = down_bridges(events, live)
        if needed:
            ev = next(e for e in events if e.seq == anchor)
            detail = ev.state + (f" — {ev.detail}" if ev.detail else "") if ev.kind == "state" else STOPPED
            return "down", detail, ev.utc
        last_stop = max((e.seq for e in events if is_account_change_failure(e)), default=0)
        ups = [e for e in events if e.kind == "state" and e.state == "connected" and e.seq > last_stop]
        if ups:
            return "up", "", ups[-1].utc
    for e in reversed(events):
        if e.kind == "toggle" and e.enable is not None:
            return ("connecting", TURNED_ON, None) if e.enable else ("off", TURNED_OFF, None)
        if e.kind == "state":
            if e.state == "connected":
                return "up", "", e.utc
            if e.state in ("ready", "connecting", "reconnecting"):
                return "connecting", e.state, e.utc
            return "down", e.state + (f" — {e.detail}" if e.detail else ""), e.utc
        if e.kind == "owner_changed":
            return "down", STOPPED, e.utc
    return "unknown", "no Remote Control line in this window's log", None


def failure_anchor(events: List[Event]) -> Optional[Event]:
    """The failure line a window is down on when that failure is not the account
    change (the network, an HTTP error, a broken login...): its latest bridge line,
    with no toggle of the owner's after it. None when the window is up, connecting,
    stopped by an account change (down_bridges owns those) or turned off."""
    for e in reversed(events):
        if e.kind == "toggle" and e.enable is not None:
            return None
        if e.kind == "owner_changed":
            return None
        if e.kind == "state":
            if e.state in ("connected", "ready", "connecting", "reconnecting") or is_account_change_failure(e):
                return None
            return e
    return None


def down_bridges(events: List[Event], live: Optional[int] = None) -> Tuple[int, Optional[int]]:
    """Remote Control sessions (bridges) an account change stopped that are not back:
    (how many reconnects must follow the anchor, the anchor) or (0, None).

    Read in file order: each owner_changed line stops one bridge (counted once per
    bridge id: a second line for the same bridge, as a quick switch and back logs,
    is not a second stop; a failure line for the account change with no
    owner_changed before it counts as one stop); each reconnect - a connected line
    after its own reattach decision (_paired) - brings one back. The anchor is the
    newest account-change failure line; what is owed after it is every bridge down
    at that moment, at most `live` (the window's live sessions: a closed tab's
    bridge cannot come back)."""
    down = 0
    counted: Set[str] = set()
    anchor: Optional[int] = None
    at_anchor = back = 0
    reconnects = {c.seq: d for d, c in _paired(events)}
    for e in events:
        if e.kind == "owner_changed":
            if e.cse not in counted:
                counted.add(e.cse)
                down += 1
            anchor, at_anchor, back = e.seq, down, 0
        elif is_account_change_failure(e):
            down = max(down, 1)
            anchor, at_anchor, back = e.seq, down, 0
        elif e.seq in reconnects and down:
            down -= 1
            back += 1
            counted.discard(reconnects[e.seq].cse)
            if not down:
                counted.clear()
                anchor, at_anchor, back = None, 0, 0
    if anchor is None:
        return 0, None
    owed = at_anchor if live is None else min(at_anchor, max(live, 0))
    return (owed, anchor) if back < owed else (0, None)


@dataclass
class Proof:
    needed: int
    connected: int
    decisions: List[str]
    proven: bool
    last: str
    by_owner: bool
    errors: List[str] = field(default_factory=list)
    why: str = ""


def window_proof(events: List[Event], anchor_seq: int, needed: int, flip_seq: Optional[int] = None,
                 shared: bool = False) -> Proof:
    """Did the window's stopped Remote Control sessions come back, by the log alone?

    After the anchor (the account change's failure line), in file order: as many
    'State change: connected' lines as sessions were stopped, each preceded by
    its own reattach decision (_paired: 'Reattaching to persisted bridge session
    ... restored_owner_match', 'Reattach was vetoed on owner identity', or one of
    the CLI's other reattach decisions), and nothing stopped them since: the
    window's latest bridge line is still 'connected'. With shared (several live
    sessions in the window, see window_state) only the account change stopping a
    bridge again after those reconnects counts: another failure line may be
    another tab's."""
    after = [e for e in events if e.seq > anchor_seq]
    connects = [e for e in after if e.kind == "state" and e.state == "connected"]
    bridge = [e for e in after if e.kind in ("state", "owner_changed")]
    pairs = _paired(after)
    paired = [c for _, c in pairs]             # connects that follow a decision line of their own
    good = len(paired)
    first = connects[0].seq if connects else None
    by_owner = any(e.kind == "toggle" and e.enable for e in after if first is None or e.seq < first)
    errors = [f"{e.kind} {e.channel}: {e.detail}" for e in after
              if e.kind in ("flip_error", "layers_error") and (flip_seq is None or e.seq > flip_seq)]
    if shared:
        cut = paired[needed - 1].seq if 0 < needed <= good else None
        again = [e for e in after if cut is not None and e.seq > cut and is_account_change_failure(e)]
        last = again[-1] if again else (bridge[-1] if bridge else None)
        last_ok = cut is not None and not again
    else:
        last = bridge[-1] if bridge else None
        last_ok = last is not None and last.kind == "state" and last.state == "connected"
    proven = needed > 0 and good >= needed and last_ok
    why = ""
    if not proven:
        if not connects:
            why = "no 'State change: connected' line after the account change stopped it"
            if errors:
                why += f"; the extension said: {errors[-1]}"
            elif last is not None:
                why += f"; last: {last.evidence()}"
        elif len(connects) < needed:
            why = f"connected {len(connects)} of {needed} stopped Remote Control sessions"
        elif good < needed:
            why = ("connected without a reattach decision line (restored_owner_match / vetoed) before it: "
                   "the CLI's log format may have changed")
        elif not last_ok:
            why = f"stopped again after connecting: {last.evidence()}"
    labels = [DECISION_LABEL[d.kind] for d, _ in pairs]      # how each reconnect was decided
    return Proof(needed, len(connects), labels, proven, last.evidence() if last else "", by_owner, errors, why)


# --------------------------------------------------------------------------
# The session registry, ~/.claude.json, transcripts
# --------------------------------------------------------------------------

def _read_json(path: Path):
    try:
        return json.loads(Path(path).read_text())
    except (OSError, ValueError, UnicodeDecodeError):
        return None


def pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


@dataclass
class RegSession:
    pid: int
    session_id: str
    cwd: str
    kind: str
    entrypoint: str
    version: str
    name: str
    status: str
    status_since: Optional[float]
    started: Optional[float] = None     # startedAt: when the session's CLI process started
    bridge: str = ""                    # bridgeSessionId: its live Remote Control bridge, "" when off
    bridge_known: bool = False          # the file has that field at all (2.1.347 writes it)

    @property
    def vscode(self) -> bool:
        return self.entrypoint == "claude-vscode"


def _ms(value) -> Optional[float]:
    return value / 1000.0 if isinstance(value, (int, float)) and not isinstance(value, bool) else None


_STARTS: Dict[int, Tuple[float, Optional[float]]] = {}


def process_started(pid: int) -> Optional[float]:
    """When process `pid` started (`ps -o lstart=`, 1 s resolution), or None. Cached for
    START_CACHE_S: the registry and the window logs are read every poll."""
    now = time.time()
    hit = _STARTS.get(pid)
    if hit is not None and now - hit[0] < START_CACHE_S:
        return hit[1]
    value: Optional[float] = None
    try:
        out = subprocess.run(["/bin/ps", "-o", "lstart=", "-p", str(pid)], capture_output=True, text=True,
                             timeout=10, env=dict(os.environ, LC_ALL="C"))
        text = out.stdout.strip()
        if out.returncode == 0 and text:
            value = time.mktime(time.strptime(text, "%a %b %d %H:%M:%S %Y"))
    except (OSError, subprocess.SubprocessError, ValueError):
        value = None
    _STARTS[pid] = (now, value)
    return value


def registry_sessions(sessions_dir: Path) -> List[RegSession]:
    """Live sessions from <sessions_dir>/<pid>.json. Only *.json files are read:
    the *.key files next to them are private to Claude Code. An entry whose
    startedAt is more than START_SLACK before its pid's process started is stale:
    a Claude Code that died without removing its file, the pid since reused."""
    out: List[RegSession] = []
    for p in sorted(Path(sessions_dir).glob("*.json")):
        data = _read_json(p)
        if not isinstance(data, dict):
            continue
        pid = data.get("pid")
        if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0 or not pid_alive(pid):
            continue
        started = _ms(data.get("startedAt"))
        real = process_started(pid) if started is not None else None
        if started is not None and real is not None and started < real - START_SLACK:
            continue
        out.append(RegSession(
            pid=pid, session_id=str(data.get("sessionId") or ""), cwd=str(data.get("cwd") or ""),
            kind=str(data.get("kind") or ""), entrypoint=str(data.get("entrypoint") or ""),
            version=str(data.get("version") or ""), name=str(data.get("name") or ""),
            status=str(data.get("status") or ""),
            status_since=_ms(data.get("statusUpdatedAt", data.get("updatedAt"))), started=started,
            bridge=str(data.get("bridgeSessionId") or ""), bridge_known="bridgeSessionId" in data))
    return out


Login = Tuple[Optional[str], Optional[str]]     # (cswap's active account, ~/.claude.json's accountUuid)


@dataclass
class _Session:
    window: WindowLog
    bridge: str = ""                             # the bridge the window's events say is up
    login: Login = (None, None)                  # the login it came up on
    since: float = 0.0
    coming: Optional[Tuple[str, float]] = None   # a bridge the file names that no event tells of yet


class SessionFiles:
    """Remote Control as the sessions' own files tell it (RegSession.bridge), turned into
    the window events the CLI's log lines gave up to 2.1.346, so that everything read from
    a window's events (its state, what a switch stopped, the proof) holds for both.

    A bridge named for `grace` seconds with no 'connected' line in the log comes up. One
    that goes is, in this order: the owner's toggle-off when the log has one that nothing
    else explains yet (no event: the toggle line says it); stopped by an account change
    when the login moved since it came up; otherwise lost. A session first seen with no
    bridge tells nothing: why it is off is not known."""

    def __init__(self, grace: float):
        self.grace = grace
        self.seen: Dict[Tuple[int, Optional[float]], _Session] = {}
        self.used: Set[Tuple[str, int]] = set()       # toggle-off lines already matched: (window, line)

    def update(self, mapped: Dict[str, List[RegSession]], windows: Dict[str, WindowLog], login: Login,
               switched_at: Optional[float], now: float) -> None:
        # A file being rewritten is missing for one read: kept while its process lives.
        self.seen = {k: v for k, v in self.seen.items() if pid_alive(k[0])}
        for label, sessions in mapped.items():
            w = windows.get(label)
            for s in sessions if w is not None else []:
                if not s.bridge_known or w.logs_bridges(s.started):
                    continue
                st = self.seen.get((s.pid, s.started))
                if st is None or st.window is not w:
                    st = self.seen[(s.pid, s.started)] = _Session(w)
                if s.bridge == st.bridge:
                    st.coming = None
                elif s.bridge:
                    self._up(st, s.bridge, login, now)
                else:
                    self._gone(st, login, switched_at, now)

    def reads(self, label: str) -> bool:
        """This window's Remote Control is read from its sessions' files, not from its log."""
        return any(st.window.label == label for st in self.seen.values())

    def _up(self, st: _Session, bridge: str, login: Login, now: float) -> None:
        if st.coming is None or st.coming[0] != bridge:
            st.coming = (bridge, now)
        if now - st.coming[1] < self.grace:
            return
        st.bridge, st.since, st.login, st.coming = bridge, st.coming[1], login, None
        st.window.add(Event("file_bridge", utc=st.since, cse=bridge))
        st.window.add(Event("state", utc=st.since, state="connected"))

    def _gone(self, st: _Session, login: Login, switched_at: Optional[float], now: float) -> None:
        w, bridge = st.window, st.bridge
        st.bridge, st.coming = "", None
        w.poll()                                      # the toggle's line comes before its effect
        off = next((e for e in w.events if e.kind == "toggle" and e.enable is False and e.read_at is not None
                    and now - e.read_at <= TOGGLE_OFF_S and (w.label, e.seq) not in self.used), None)
        if off is not None:
            self.used.add((w.label, off.seq))
            return
        moved = (any(a and b and a != b for a, b in zip(st.login, login))
                 or (switched_at is not None and switched_at >= st.since))     # 1 -> 2 -> 1
        if moved:
            w.add(Event("owner_changed", utc=now, cse=bridge, detail="owner_changed"))
        w.add(Event("state", utc=now, state="failed", detail=ACCOUNT_CHANGED if moved else
                    "Remote Control went off with no account change (its session file)"))


def registry_shape(sessions_dir: Path) -> str:
    """What the registry holds, for an alert: entries, entrypoints, kinds (no ids)."""
    entries = [d for d in (_read_json(p) for p in sorted(Path(sessions_dir).glob("*.json"))) if isinstance(d, dict)]
    eps = sorted({str(d.get("entrypoint")) for d in entries})
    kinds = sorted({str(d.get("kind")) for d in entries})
    return (f"{len(entries)} entries in {sessions_dir}" + (f", entrypoints {', '.join(eps)}, kinds {', '.join(kinds)}"
                                                           if entries else ""))


def orphan_pids(w: WindowLog, claimed: Set[int]) -> List[Tuple[int, float]]:
    """Claude Code processes that wrote temp files into this window's log, still run,
    and are no registered VS Code session (not in `claimed`): [(pid, started)]. A pid
    counts only when its process started before it last wrote here (a reused pid is
    another process). A live window log no registered session maps to means the
    session registry changed (a CLI update renamed or moved it)."""
    out: List[Tuple[int, float]] = []
    for pid, seen in sorted(w.pids.items()):
        if pid in claimed or not pid_alive(pid):
            continue
        started = process_started(pid)
        if started is not None and started <= seen + 1.0:
            out.append((pid, started))
    return out


def claude_identity(path: Path) -> Tuple[Optional[str], Optional[str]]:
    """(accountUuid, organizationUuid) of the login Claude Code uses, from ~/.claude.json."""
    data = _read_json(path)
    oa = data.get("oauthAccount") if isinstance(data, dict) else None
    if not isinstance(oa, dict):
        return None, None
    acc, org = oa.get("accountUuid"), oa.get("organizationUuid")
    return (acc if isinstance(acc, str) and acc else None, org if isinstance(org, str) and org else None)


def transcript_path(projects_dir: Path, cwd: str, session_id: str) -> Path:
    return Path(projects_dir) / re.sub(r"[^A-Za-z0-9]", "-", cwd) / f"{session_id}.jsonl"


def transcript_owner(path: Path, tail_bytes: int = TRANSCRIPT_TAIL) -> Optional[Tuple[str, str]]:
    """(ownerAccountUuid, ownerOrganizationUuid) of the transcript's last bridge-session row."""
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - tail_bytes))
            data = f.read()
    except OSError:
        return None
    for raw in reversed(data.split(b"\n")):
        if b"bridge-session" not in raw:
            continue
        try:
            row = json.loads(raw.decode("utf-8", "replace"))
        except ValueError:
            continue
        if isinstance(row, dict) and row.get("type") == "bridge-session":
            return str(row.get("ownerAccountUuid") or ""), str(row.get("ownerOrganizationUuid") or "")
    return None


# --------------------------------------------------------------------------
# settings.json
# --------------------------------------------------------------------------

STYLES = ({"indent": 2, "ensure_ascii": False}, {"indent": 2, "ensure_ascii": True})
_ABSENT = object()


@dataclass
class Settings:
    path: Path
    exists: bool = False
    raw: Optional[bytes] = None
    doc: Optional[dict] = None
    error: str = ""
    style: Optional[dict] = None     # the json.dumps arguments that give the file back byte for byte
    mode: Optional[int] = None

    @property
    def key(self) -> str:
        """'true' | 'false' | 'absent' | 'other' | 'unreadable' | 'missing'"""
        if not self.exists:
            return "missing"
        if self.doc is None:
            return "unreadable"
        value = self.doc.get(SETTINGS_KEY, _ABSENT)
        if value is _ABSENT:
            return "absent"
        return "true" if value is True else "false" if value is False else "other"

    def key_index(self) -> int:
        return list(self.doc).index(SETTINGS_KEY) if self.doc is not None and SETTINGS_KEY in self.doc else -1


def dump_settings(doc: dict, style: dict) -> bytes:
    return (json.dumps(doc, **style) + "\n").encode("utf-8")


def canonical_style(raw: bytes, doc: dict) -> Optional[dict]:
    for style in STYLES:
        if dump_settings(doc, style) == raw:
            return dict(style)
    return None


def read_settings(path: Path) -> Settings:
    path = Path(path)
    try:
        raw = path.read_bytes()
        mode = stat.S_IMODE(path.stat().st_mode)
    except FileNotFoundError:
        return Settings(path, exists=False, error="missing")
    except OSError as exc:
        return Settings(path, exists=True, error=f"cannot be read ({exc})")
    try:
        doc = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        return Settings(path, True, raw, None, f"not valid JSON ({exc})", None, mode)
    if not isinstance(doc, dict):
        return Settings(path, True, raw, None, "not a JSON object", None, mode)
    return Settings(path, True, raw, doc, "", canonical_style(raw, doc), mode)


def without_key(doc: dict, key: str = SETTINGS_KEY) -> Tuple[dict, int]:
    """(a copy without `key`, the index it had or -1); every other key keeps its order."""
    keys = list(doc)
    return {k: v for k, v in doc.items() if k != key}, (keys.index(key) if key in doc else -1)


def with_key_at(doc: dict, key: str, value, index: int) -> dict:
    """A copy with `key` set to `value`: in place when present, else inserted at
    `index` (appended when index < 0 or past the end)."""
    if key in doc:
        return {k: (value if k == key else v) for k, v in doc.items()}
    items = list(doc.items())
    at = len(items) if index < 0 or index > len(items) else index
    return dict(items[:at] + [(key, value)] + items[at:])


def write_atomic(path: Path, data: bytes, mode: Optional[int] = None) -> None:
    """Write via a temp file in the same folder, fsync, rename over. The temp
    name starts with a dot, so a watcher of the exact file name never sees it.
    A symlink is followed: the file it points to is replaced, the link stays."""
    path = Path(os.path.realpath(path))
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".rc-tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        if mode is not None:
            os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def project_opt_out(cwd: str) -> Optional[str]:
    """The project/local settings file under <cwd>/.claude that sets
    remoteControlAtStartup to false (the extension lets it win over the user's
    true: a flip would turn Remote Control OFF there), or None."""
    if not cwd:
        return None
    for name in ("settings.json", "settings.local.json"):
        path = Path(cwd) / ".claude" / name
        data = _read_json(path)
        if isinstance(data, dict) and data.get(SETTINGS_KEY) is False:
            return str(path)
    return None


def managed_settings_block(path: Path) -> Optional[str]:
    """Why the managed (system) settings file stops Remote Control, or None."""
    data = _read_json(path)
    if not isinstance(data, dict):
        return None
    if data.get("disableRemoteControl") is True:
        return f"{path} sets disableRemoteControl"
    if data.get(SETTINGS_KEY) is False:
        return f"{path} sets {SETTINGS_KEY} to false"
    return None


def session_index(sessions: List[RegSession], logs: List[WindowLog]) -> Tuple[Dict[str, List[RegSession]],
                                                                             List[RegSession]]:
    """Which window log each live VS Code session belongs to: the window whose log
    names its session id (a resumed spawn; the session state on 2.1.282) or its
    CLI's pid (temp-file names written since the session started); else the one
    whose spawn lines name its working directory; else the window already holding
    a session of the same folder (an idle tab next to a busy one that rotated the
    log). The most recently written window when several do. Returns ({label:
    sessions}, sessions with no window), sessions in registry order."""
    found: Dict[int, WindowLog] = {}
    rest: List[RegSession] = []
    vscode = [s for s in sessions if s.vscode]
    for s in vscode:
        cands = [w for w in logs if (s.session_id and s.session_id in w.session_ids) or w.names_pid(s.pid, s.started)]
        if not cands:
            cands = [w for w in logs if s.cwd and s.cwd in w.cwds]
        if cands:
            found[s.pid] = max(cands, key=lambda w: w.mtime())
        else:
            rest.append(s)
    for s in rest:
        cands = [found[o.pid] for o in vscode if o.pid in found and s.cwd and o.cwd == s.cwd]
        if cands:
            found[s.pid] = max(cands, key=lambda w: w.mtime())
    by_label: Dict[str, List[RegSession]] = {}
    unmapped: List[RegSession] = []
    for s in vscode:
        if s.pid in found:
            by_label.setdefault(found[s.pid].label, []).append(s)
        else:
            unmapped.append(s)
    return by_label, unmapped
