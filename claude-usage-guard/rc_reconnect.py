#!/usr/bin/env python3
"""claude-usage-guard: bring Remote Control back after every cswap account switch.

When `cswap auto` switches the signed-in claude.ai account, every running
Claude Code session stops Remote Control (the link that lets the owner drive
it from the phone or claude.ai), and nothing in Claude Code starts it again.
In the VS Code extension it can be started again from outside, without
touching the session: the extension watches ~/.claude/settings.json, and
when remoteControlAtStartup goes from absent to true it turns Remote Control
on for every channel (Claude tab) whose Remote Control is disconnected or in
error - the same code path as the owner's click on the toggle.

This daemon does exactly that, ~35 s after every switch:

1. Switch detection. Polls cswap's sequence.json (activeAccountNumber, via
   cswap_accounts.active_account) every --poll s; a change counts at once when
   ~/.claude.json's oauthAccount.accountUuid equals the new account's uuid in
   sequence.json, and after --confirm-account-seconds when it does not (cswap
   writes ~/.claude.json first and sequence.json last, so a changed
   sequence.json is a finished switch; a long-lived Claude Code process can
   write an old oauthAccount back afterwards, seen on 2026-10-13, so
   ~/.claude.json is a cross-check, logged as a note, never a gate; on this
   machine a window's own CLI wrote the old account back ~2 s after the
   switch of 2026-10-12 23:36, the one write-back of 16 switches since 10-03
   that persisted, and the file then disagreed for hours). The two are
   compared on every poll. The CLIs logging an account change that cswap did
   not make (a cswap switch cut short, a /login by hand: a 'witness' stop
   within --confirm-account-seconds of ~/.claude.json moving to an account
   cswap does not show; a stop long after it moved is a plain witness under
   cswap's account) is a problem until cswap records a switch, even when a
   write-back makes the two files agree again. Whatever ~/.claude.json shows,
   a window up on the old account is expected to log a stop at a switch (the
   CLIs follow the login, not that file). Which
   account a bridge connected on is judged against sequence.json's lastUpdated
   (cswap's own stamp, when at most 60 s old), not the poll that saw it; the
   settle runs from the poll. A
   window whose own log shows its Remote Control stopped by an account change
   that no episode has handled (the daemon started late, the Mac slept
   through a switch) starts an episode too ("catch-up" at start, "witness"
   later); a second sign of a switch an episode already serves changes
   nothing. A newer switch replaces a running episode (newest account wins).
2. Settle --settle-seconds (35: a running Claude Code may keep the old login
   for up to ~30 s), then up to --failed-wait more until every window whose
   bridge logged owner_changed also logged its 'State change: failed' (the
   extension marks the channel disconnected on that event; a flip before it
   would skip the channel). What the flip is for: every bridge the switch
   stopped (rc_signals.down_bridges); a window down on another failure that
   is not a broken login (the network dropped it before the switch: the flip
   turns error channels on too, rc_signals.failure_anchor); a window that was
   up at the switch, on the old account, and logged no stop this agent can
   read by now (a CLI update reworded its lines: alerted once, re-armed
   anyway, and shown 'unknown' until a line it can read appears); and live
   VS Code sessions whose window log cannot be found (flipped for, never
   proven: they stay a problem).
3. Pre-checks, any failure = an alert and no write: the owner's consent file
   (<guard>/rc_reconnect.consent, written by install_rc_agents.py
   --allow-settings-edit); settings.json is valid JSON in Claude Code's own
   format (json.dumps(indent=2) gives it back byte for byte); the key is true
   (false = the owner turned auto-connect off: respected, alerted once; absent
   = ours to put back); no live session's project turns Remote Control off
   (.claude/settings[.local].json false would make the flip turn it OFF);
   at most --max-episodes-per-hour flipped episodes. A switch that ended
   for want of consent is re-armed once when the consent file appears
   (trigger 'consent'); one blocked by something the owner can remove
   (settings.json unusable or not writable, a managed-settings block, a
   project opt-out) is re-armed when the tick finds it gone (trigger
   'repaired'): remembered until a flip is written or that episode ends
   otherwise than blocked, and an attempt that is blocked again (a write
   that still fails, the hourly budget) is retried after a growing backoff
   (a tick, two, three ... at most 20 ticks); a missing
   key is put back (at the end of the proof
   window, on the tick) only while consent stands. A project opt-out counts
   for a window with no registered session too (the folders its spawn lines
   name).
4. The flip, crash-safe: a journal (<guard>/rc_flip.inprogress, mode 600, the
   original bytes and the key's position) is written first; write 1 = the file
   without the key; --flip-gap s later (3 s: the extension reads the file
   200 ms after its watcher delivers the change, ~0.8 s after a write on
   2026-10-10; the second attempt waits twice as long) write 2 = the key back
   as true at its position, applied to a fresh read (other writers' changes
   are kept); verified --verify-delay s later and re-added up to 3 times if
   another writer dropped it; the journal is removed only then. A journal
   found at start or on any tick means a flip was cut off: the key is put
   back. Each window's CLI logs 'Detected change to .../settings.json' when
   it sees the file change: logged with its delay after write 1 (evidence
   that the write reached the processes).
5. Proof, from the window log only (rc_signals.window_proof): after the
   account change's failure line, one 'State change: connected' per stopped
   session (rc_signals.down_bridges: every bridge the switch stopped, at most
   one per live tab), each after its own reattach decision line
   (restored_owner_match: the same conversation on the account that owns it;
   vetoed: a fresh session on the other account; or another of the CLI's
   reattach decisions), and nothing stopped it again by the end of
   --confirm-seconds. A first-ever connect (no record to decide on) logs no
   decision: 'Created session', ready, connected counts too; after a switch
   stopped a bridge a missing decision line means its wording changed (told
   once per extension version). Not proven: one more flip after --retry-gap
   (--max-attempts 2), then an alert naming the window and the reason. A
   window closed meanwhile is dropped (nothing there can come back). The
   transcript's owning account is only a label.
6. Bounded retries. A window whose flips failed on something a later flip
   can fix (the network, claude.ai; not /login, not the owner's toggle-off)
   gets one more flip after each of --recovery-minutes (5, 15, 60), at most
   --recovery-per-day a day, and at once when the healthcheck answers again
   after failing (the agent's own sign that the network is back); the next
   switch drops them (it re-arms everything anyway).

Which VS Code sessions exist: the registry (~/.claude/sessions, entries whose
startedAt is not long before their pid's process started), mapped to window
logs by rc_signals.session_index. A window log a live Claude Code process
writes (its temp-file names) that no registered VS Code session maps to is
watched and re-armed from its log all the same, and is a problem (the
registry's format may have changed: a CLI update).

Every --tick s it also checks the key (absent: put back, with consent; put
back 3 times within an hour: alerted, something keeps removing it),
finishes a cut-off flip, reads every live VS Code session's window state,
writes <guard>/rc_status.json, alerts once when a window has been down for
--down-minutes (once more if the reason changes, a reminder after
--reminder-hours, a line when it is back), and pings --healthcheck-url:
<url> when all is well, <url>/fail with the problems otherwise - the channel
that reaches the owner (healthchecks.io pages by e-mail/Telegram, and a
missing ping pages too: a dead daemon cannot stay silent). Problems are, for
--down-minutes: a window down; a window whose state cannot be read (no
line this agent can read since the switch, or none at all since its Claude
tab launched while auto-connect is on); a live VS Code session whose window
log cannot be found (not watched). Also: settings.json not usable, cswap
unreadable, an account change cswap did not make (above), a stale
terminal-watcher heartbeat, an internal
error (reported once per --tick however often it recurs; it ends a running
episode only when it comes from that episode's own step), a window log no
registered session maps to, and the outside check itself not answering 3
pings in a row (alerted on the Mac: it cannot page about itself). A window whose last failure is
/login with no switch-stopped bridge still owed (a broken login no flip
repairs) or whose sessions have been idle for --idle-ignore-hours is
reported but never alerted on or counted (a window the switch stopped whose
flip then failed on /login is down: alerted); a window whose Remote Control
the owner turned off with its toggle is reported as 'off' (the owner's
choice: no alert, no reason to flip).

Never: keystrokes, slash commands, any write but the one key, a write without
consent, reading credentials, calling cswap, killing or restarting anything.

Modes: (default) the daemon; --flip-once [--reason TEXT] one flip now (asks a
running daemon through <guard>/rc_flip.request, or does it itself; a request
older than REQUEST_MAX_AGE, which its requester no longer waits for, is dropped);
--self-test (read-only: what a flip would do now; writes nothing);
--ping-healthcheck URL (one success ping, exit 0/1: the installer's check
that this python reaches the URL); --dry-run (never writes settings.json).
--guard-dir / --cswap-dir name a non-default dir; --flip-once and
--self-test (run by hand) refuse a CLAUDE_USAGE_GUARD_DIR /
CLAUDE_USAGE_GUARD_CSWAP_DIR merely inherited from the shell (exit 2), as the
installer does; the agent itself takes them from launchd's plist.
Exit 2 when cswap's active account cannot be read at start or another
instance holds <guard>/rc_reconnect.lock. Python 3.9.
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import secrets
import signal
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parent))
from guard_common import DEFAULT_CONFIG, DEFAULT_GUARD_DIR, GUARD_DIR_ENV, guard_dir, load_config  # noqa: E402
import cswap_accounts  # noqa: E402
from cswap_accounts import CSWAP_DIR_ENV  # noqa: E402
import rc_signals as sig  # noqa: E402
from rc_watcher import Reporter, acquire_lock  # noqa: E402
from usage_probe import DEAD_FLAG_FILE as SIGNIN_FLAG_FILE  # noqa: E402

LOG_FILE = "rc_reconnect.log"
LOCK_FILE = "rc_reconnect.lock"
HEARTBEAT_FILE = "rc_reconnect.heartbeat"
STATUS_FILE = "rc_status.json"
STATE_FILE = "rc_reconnect_state.json"
JOURNAL_FILE = "rc_flip.inprogress"
BACKUP_FILE = "rc_settings_backup.json"
CONSENT_FILE = "rc_reconnect.consent"
REQUEST_FILE = "rc_flip.request"
AGENTS_FILE = "rc_agents.json"
KEY = sig.SETTINGS_KEY
MANAGED_SETTINGS = "/Library/Application Support/ClaudeCode/managed-settings.json"
KEY_REPAIRS = 3
HC_TIMEOUT = 10.0
HC_FAILS_ALERT = 3          # failed pings in a row before the dead outside channel is alerted here
PUT_BACKS_ALERT = 3         # the key put back this often within an hour: something keeps removing it
HISTORY_KEEP = 20
SWITCH_STAMP_MAX_AGE = 60.0  # cswap's lastUpdated dates a switch only when at most this old at the poll
REQUEST_MAX_AGE = 300.0     # a flip request older than its requesters wait (drill 240 s, --flip-once ~200 s) is dropped


def _now() -> float:
    return time.time()


def write_private(path: Path, data: bytes) -> None:
    """Atomic, mode 600 (the guard's own files)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    sig.write_atomic(path, data, 0o600)


def write_private_json(path: Path, doc) -> None:
    write_private(path, (json.dumps(doc, indent=2) + "\n").encode())


def read_json(path: Path):
    try:
        return json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return None


def consent_given(gdir: Path) -> bool:
    return (gdir / CONSENT_FILE).is_file()


def default_dirs() -> Tuple[Path, Path]:
    """(guard dir, cswap dir) the agent uses when nothing overrides them."""
    return Path(DEFAULT_GUARD_DIR).expanduser(), Path(str(DEFAULT_CONFIG["cswap_dir"])).expanduser()


def inherited_dirs(guard_flag: str, cswap_flag: str, harm: str) -> List[str]:
    """CLAUDE_USAGE_GUARD_DIR / CLAUDE_USAGE_GUARD_CSWAP_DIR set in the environment, not the
    defaults, and not named again by --guard-dir / --cswap-dir: a dir a test or drill left in
    the shell. `harm` says what acting on it would do. One refusal text per variable."""
    guard_default, cswap_default = default_dirs()
    out = []
    for env, flag, given, default in ((GUARD_DIR_ENV, "--guard-dir", guard_flag, guard_default),
                                      (CSWAP_DIR_ENV, "--cswap-dir", cswap_flag, cswap_default)):
        value = os.environ.get(env)
        if value and not given and Path(value).expanduser() != default:
            out.append(f"{env} is set to {value} in this shell, not the agent's dir ({harm}): unset it, or pass "
                       f"{flag} {value} if that is really the agent's dir")
    return out


def name_dirs(guard_flag: str, cswap_flag: str) -> None:
    """A dir named with --guard-dir / --cswap-dir is the one every later read uses."""
    if guard_flag:
        os.environ[GUARD_DIR_ENV] = str(Path(guard_flag).expanduser())
    if cswap_flag:
        os.environ[CSWAP_DIR_ENV] = str(Path(cswap_flag).expanduser())


def unregistered_session(pid: int, started: Optional[float]) -> sig.RegSession:
    """A live Claude Code process found only in a window log (no registry entry maps it)."""
    return sig.RegSession(pid=pid, session_id="", cwd="", kind="", entrypoint="", version="",
                          name=f"unregistered pid {pid}", status="", status_since=None, started=started)


def orphan_text(label: str, pids: List[Tuple[int, float]], shape: str) -> str:
    return (f"the VS Code window log {label} is written by a live Claude Code process (pid "
            f"{', '.join(str(p) for p, _ in pids)}) that no registered VS Code session maps to (session registry: "
            f"{shape}): the registry's format may have changed — the window is watched and re-armed from its log "
            "alone; update rc_signals.py")


def cswap_switched_at(cfg, now: float) -> Optional[float]:
    """When cswap last switched: its sequence.json's lastUpdated (UTC, written with every
    switch it makes, a reconciled one too), or None when it is missing, unreadable or not
    within SWITCH_STAMP_MAX_AGE before `now` (a stamp older than a poll can be late is not
    the switch just seen)."""
    d = cswap_accounts.cswap_dir(cfg)
    seq = read_json(d / "sequence.json") if d is not None else None
    raw = seq.get("lastUpdated") if isinstance(seq, dict) else None
    t = sig._epoch(raw[:-1]) if isinstance(raw, str) and raw.endswith("Z") else None
    return t if t is not None and now - SWITCH_STAMP_MAX_AGE <= t <= now + 5 else None


def cswap_mark(cfg) -> Tuple[object, object]:
    """(activeAccountNumber, lastUpdated) of cswap's sequence.json: it changes with every
    switch cswap records, including one to the account it already shows (a reconcile)."""
    d = cswap_accounts.cswap_dir(cfg)
    seq = read_json(d / "sequence.json") if d is not None else None
    seq = seq if isinstance(seq, dict) else {}
    return seq.get("activeAccountNumber"), seq.get("lastUpdated")


def signin_text(doc) -> str:
    """The alert for usage_probe.py's signin_dead.json, in plain words."""
    doc = doc if isinstance(doc, dict) else {}
    since = doc.get("since")
    when = (time.strftime("%a %d %b %H:%M", time.localtime(since)) if isinstance(since, (int, float))
            else "an unknown time")
    n = doc.get("attempts")
    if isinstance(n, int) and not isinstance(n, bool):
        tried = (f"{n} automatic repair{' was' if n == 1 else 's were'} tried (a switch to the other "
                 "account and back)")
    else:
        tried = "an unknown number of automatic repairs were tried"
    why = doc.get("why")
    return (f"the Claude sign-in on this Mac has not worked since {when}; {tried}"
            + (f" ({why})" if isinstance(why, str) and why else "")
            + "; nothing can run until someone runs /login in Claude Code at the Mac")


SURVIVED = ("or Remote Control survived the switch on the other account's login (then the Claude app on "
            "account {account} does not list this window: click its Remote Control toggle off and on)")


def request_flip(gdir: Path, reason: str) -> str:
    """Ask a running daemon for one flip now; returns the request id."""
    rid = secrets.token_hex(4)
    write_private_json(gdir / REQUEST_FILE, {"id": rid, "reason": reason, "requested_at": _now()})
    return rid


# --------------------------------------------------------------------------
# Alerts: once per (subject, text); a reminder at most every reminder_s
# --------------------------------------------------------------------------

class Alerts:
    """One alert per subject (key): when it first appears, again only when its
    reason changes (reason defaults to the text: the episode and the monitor word
    the same down window differently but give the same reason, the window's
    state line), a reminder at most every reminder_s unless remind=False (the
    owner's own choice is told once), and a line when it clears."""

    def __init__(self, reporter: Reporter, store: dict, reminder_s: float):
        self.r = reporter
        self.store = store              # key -> {"text", "reason", "since", "last"}
        self.reminder_s = reminder_s

    def is_open(self, key: str) -> bool:
        return key in self.store

    def raise_(self, key: str, text: str, now: Optional[float] = None, reason: Optional[str] = None,
               remind: bool = True) -> bool:
        now = _now() if now is None else now
        reason = text if reason is None else reason
        cur = self.store.get(key)
        if cur is None or cur.get("reason", cur.get("text")) != reason:
            self.store[key] = {"text": text, "reason": reason, "since": cur["since"] if cur else now, "last": now}
            self.r.alert(text)
            return True
        if remind and now - cur.get("last", 0) >= self.reminder_s:
            cur["last"] = now
            self.r.alert("still: " + cur.get("text", text))
            return True
        return False

    def clear(self, key: str, note: str = "") -> bool:
        if self.store.pop(key, None) is None:
            return False
        if note:
            self.r.log(note)
            self.r.show(note)
        return True


def ping_once(url: str, body: str = "") -> Tuple[bool, str]:
    """One healthchecks.io ping: GET <url> (all well) or POST <url>/fail with `body`.
    (answered, error text); the error never carries the URL."""
    url = url.rstrip("/")
    try:
        if body:
            req = urllib.request.Request(url + "/fail", data=body.encode("utf-8")[:10000], method="POST")
        else:
            req = urllib.request.Request(url, method="GET")
        with urllib.request.urlopen(req, timeout=HC_TIMEOUT) as resp:
            resp.read()
        return True, ""
    except urllib.error.HTTPError as exc:
        error = f"HTTP {exc.code} {exc.reason}"
    except urllib.error.URLError as exc:
        error = str(exc.reason)
    except (OSError, ValueError) as exc:
        error = str(exc)
    return False, error.replace(url, "<the ping URL>")[:200]


def url_host(url: str) -> str:
    """The host of a ping URL: what may be shown (the path is the check's key)."""
    return urllib.parse.urlsplit(url).netloc or "the ping URL"


class Healthcheck:
    """healthchecks.io: GET <url> = all well, POST <url>/fail = problems (the body
    names them). Sent from a thread, one at a time; failures are counted (in a row)
    and logged at most every 10 minutes."""

    def __init__(self, url: str, reporter: Reporter):
        self.url = url.rstrip("/") if url else ""
        self.r = reporter
        self.last_ok_at: Optional[float] = None
        self.last_error = ""
        self.failures = 0
        self._logged_error_at = 0.0
        self._thread: Optional[threading.Thread] = None

    def ping(self, problems: List[str]) -> None:
        if not self.url or (self._thread is not None and self._thread.is_alive()):
            return
        body = "\n".join(problems)
        self._thread = threading.Thread(target=self._send, args=(body,), daemon=True)
        self._thread.start()

    def _send(self, body: str) -> None:
        ok, error = ping_once(self.url, body)
        if ok:
            self.last_ok_at, self.last_error, self.failures = _now(), "", 0
            return
        self.last_error = error
        self.failures += 1
        if _now() - self._logged_error_at >= 600:
            self._logged_error_at = _now()
            self.r.log(f"healthcheck ping to {url_host(self.url)} failed: {error}")

    def wait(self, timeout: float = HC_TIMEOUT + 1) -> None:
        if self._thread is not None:
            self._thread.join(timeout)


# --------------------------------------------------------------------------
# Episodes
# --------------------------------------------------------------------------

@dataclass
class Target:
    label: str
    needed: int
    anchor: int
    idle: bool
    cause: str = "stopped"          # stopped (by the switch) | down (another failure) | unreadable (no stop it can read)


@dataclass
class Episode:
    id: str
    account: str
    trigger: str
    t0: float
    settle_until: float
    request_id: str = ""
    phase: str = "settle"           # settle | wait_failed | confirm | retry_wait | done
    max_attempts: int = 0           # 0: --max-attempts (a recovery episode flips once)
    recovery_step: int = 0          # a recovery episode: which of --recovery-minutes it is
    attempt: int = 0
    flips: int = 0
    wait_until: float = 0.0
    confirm_until: float = 0.0
    retry_at: float = 0.0
    flip_time: Optional[float] = None
    write1_time: Optional[float] = None
    targets: Dict[str, Target] = field(default_factory=dict)
    closed: List[str] = field(default_factory=list)     # target windows closed before their proof
    flip_seq: Dict[str, int] = field(default_factory=dict)
    proofs: Dict[str, sig.Proof] = field(default_factory=dict)
    expect: Dict[str, int] = field(default_factory=dict)  # windows up on the old account at the switch: seq then
    unwatched: List[str] = field(default_factory=list)    # live VS Code sessions with no window log, flipped for
    seen: Dict[str, float] = field(default_factory=dict)  # s from write 1 to each window's CLI seeing the change
    outcome: str = ""
    reason: str = ""
    ended: Optional[float] = None

    def summary(self) -> dict:
        windows = []
        for label, t in self.targets.items():
            p = self.proofs.get(label)
            windows.append({"window": label, "cause": t.cause, "needed": t.needed, "idle": t.idle,
                            "proven": bool(p and p.proven), "decisions": p.decisions if p else [],
                            "by": ("owner" if p.by_owner else "flip") if p and p.proven else "",
                            "why": p.why if p else "", "errors": p.errors if p else []})
        counted = [w for w in windows if not w["idle"]]
        return {"id": self.id, "account": self.account, "trigger": self.trigger, "request_id": self.request_id,
                "started_at": self.t0, "ended_at": self.ended, "phase": self.phase, "outcome": self.outcome,
                "reason": self.reason, "attempts": self.attempt, "flips": self.flips, "flip_time": self.flip_time,
                "windows": windows, "closed_windows": list(self.closed), "unwatched_sessions": list(self.unwatched),
                "settings_seen_s": dict(self.seen),
                "channels_needed": sum(w["needed"] for w in counted),
                "channels_proven": sum(w["needed"] for w in counted if w["proven"])}


@dataclass
class Options:
    home: Path
    vscode_logs: Path
    managed_settings: Path
    poll: float = 2.0
    tick: float = 30.0
    settle: float = 35.0
    failed_wait: float = 15.0
    flip_gap: float = 3.0
    verify_delay: float = 2.0
    confirm: float = 45.0
    retry_gap: float = 30.0
    max_attempts: int = 2
    max_per_hour: int = 12
    confirm_account: float = 10.0
    down_minutes: float = 5.0
    reminder_hours: float = 24.0
    idle_ignore_hours: float = 24.0
    cswap_alert_minutes: float = 5.0
    stale_seconds: float = 180.0
    log_max_age_days: float = 14.0
    healthcheck_url: str = ""
    notify: bool = True
    notify_success: bool = False
    dry_run: bool = False
    catch_up: bool = True
    recovery_minutes: Tuple[float, ...] = (5.0, 15.0, 60.0)
    recovery_per_day: int = 3


class Stop(Exception):
    pass


class Daemon:
    def __init__(self, opts: Options, reporter: Reporter):
        self.o = opts
        self.r = reporter
        self.gdir = guard_dir()
        self.cfg = load_config()
        self.settings_path = opts.home / ".claude" / "settings.json"
        self.claude_json = opts.home / ".claude.json"
        self.sessions_dir = opts.home / ".claude" / "sessions"
        self.projects_dir = opts.home / ".claude" / "projects"
        self.hc = Healthcheck(opts.healthcheck_url, reporter)
        self.windows: Dict[str, sig.WindowLog] = {}
        self.session_files = sig.SessionFiles(grace=opts.poll)
        self.loaded_seq: Dict[str, int] = {}
        self.seen_account: Optional[str] = None
        self.account: Optional[str] = None
        self.pending: Optional[Tuple[str, float]] = None   # (account, when this agent saw the switch)
        self.pending_at = 0.0                               # when cswap stamped it (switched_at)
        self.episode: Optional[Episode] = None
        self.last_episode: Optional[dict] = None
        self.counter = 0
        st = read_json(self.gdir / STATE_FILE)
        self.state = st if isinstance(st, dict) else {}
        for k, v in (("handled", {}), ("episodes", []), ("alerts", {}), ("key_index", None), ("recoveries", {})):
            self.state.setdefault(k, v)
        self.alerts = Alerts(reporter, self.state["alerts"], opts.reminder_hours * 3600)
        self.problems: Dict[str, str] = {}
        self.cswap_fail_since: Optional[float] = None
        self.down_since: Dict[str, float] = {}
        self.settings_key = "unknown"
        self.key_failures = 0
        self.next_key_try = 0.0
        self.next_tick = 0.0
        self.windows_status: List[dict] = []
        self.unmapped: List[dict] = []
        self.others: List[dict] = []
        self.stopping = False
        self.owner_cache: Dict[str, Tuple[float, Optional[str]]] = {}
        self.journal_note = ""
        self.history: List[Tuple[float, str]] = []      # (since when, account): the confirmed switches
        self.unreadable: Dict[str, dict] = {}           # window label -> the switch it logged no readable line since
        self.unmapped_since: Dict[int, float] = {}
        self.put_backs: List[float] = []
        self.orphans: Dict[str, List[Tuple[int, float]]] = {}   # window label -> unregistered live CLI pids
        self.orphan_since: Dict[str, float] = {}
        self.recovery: Dict[str, dict] = {}             # window label -> {"step", "at"}: a retry flip is due
        self.hc_failures_before = 0
        self.stepping = False
        self.ticked = False
        self.next_internal_ping = 0.0
        self.identity_agrees = True
        self.identity_noted: Optional[Tuple[Optional[str], Optional[str]]] = None   # (account, uuid) told once
        self.identity_witness: Optional[float] = None   # a login change: a 'witness' stop as ~/.claude.json moved
        self.identity_witness_mark: Tuple[object, object] = (None, None)   # cswap's mark then (cswap_mark)
        self.identity_witness_uuid: Optional[str] = None  # the account the login moved to
        self.identity_cur: Optional[str] = None         # the uuid ~/.claude.json showed at the last poll
        self.identity_checked_at: Optional[float] = None
        # Between which two polls ~/.claude.json last moved to an account cswap did not show,
        # and that account's uuid; kept when a write-back makes the two agree again (the
        # login may have moved all the same: login_change_at is bounded in time). None: no
        # such move seen, or the file disagreed already when this agent started.
        self.identity_moved: Optional[Tuple[float, float, str]] = None
        self.repair_tries = 0                           # check_repaired's backoff (in ticks)
        self.next_repair_try = 0.0

    # --- small helpers ---------------------------------------------------------
    def save_state(self) -> None:
        now = _now()
        self.state["episodes"] = [t for t in self.state["episodes"] if now - t < 86400]
        self.state["recoveries"] = {label: [t for t in ts if now - t < 86400]
                                    for label, ts in self.state["recoveries"].items()
                                    if any(now - t < 86400 for t in ts)}
        for label in list(self.state["handled"]):
            self.state["handled"][label] = self.state["handled"][label][-50:]
        try:
            write_private_json(self.gdir / STATE_FILE, self.state)
        except OSError as exc:
            self.r.log(f"could not save {STATE_FILE}: {exc}")

    def consent(self) -> bool:
        return consent_given(self.gdir)

    def identity_matches(self, account: str) -> bool:
        ids = cswap_accounts.account_ids(self.cfg, account)
        cur = sig.claude_identity(self.claude_json)
        if ids is None or cur[0] is None:
            return False
        uuid, org = ids
        return cur[0] == uuid if uuid else (org is not None and cur[1] == org)

    def beat(self, now: float) -> None:
        try:
            (self.gdir / HEARTBEAT_FILE).write_text(f"{now:.3f}\n")
        except OSError:
            pass

    # --- window logs and sessions ----------------------------------------------
    def refresh_windows(self) -> None:
        """Windows whose logs changed within --log-max-age-days; a window whose log
        family is gone or went quiet that long is dropped (a VS Code launch long closed)."""
        found = {str(p): p for p in sig.window_logs(self.o.vscode_logs, self.o.log_max_age_days)}
        for key in [k for k in self.windows if k not in found]:
            del self.windows[key]
        for key, path in found.items():
            if key not in self.windows:
                w = sig.WindowLog(path)
                w.load()
                self.windows[key] = w
                self.loaded_seq[w.label] = w.seq

    def read_logs(self) -> None:
        """The window logs, then the session files: where the CLI logs no Remote Control
        line any more (2.1.347) they are the only sign (rc_signals.SessionFiles)."""
        for w in self.windows.values():
            w.poll()
        now = _now()
        self.session_files.update(self.live()[0], {w.label: w for w in self.windows.values()},
                                  (self.seen_account, sig.claude_identity(self.claude_json)[0]),
                                  cswap_switched_at(self.cfg, now), now)

    def by_label(self, label: str) -> Optional[sig.WindowLog]:
        for w in self.windows.values():
            if w.label == label:
                return w
        return None

    def live(self) -> Tuple[Dict[str, List[sig.RegSession]], List[sig.RegSession], List[sig.RegSession]]:
        """({window label: live VS Code sessions}, VS Code sessions with no window log, other sessions).

        A window log written by a live Claude Code process that no registered VS Code
        session maps to (rc_signals.orphan_pids: the registry renamed or moved by a CLI
        update) is a window too, held by an unregistered session per such process: it is
        watched, re-armed and proven from its log like any other, and reported as a
        problem (self.orphans, check_windows)."""
        sessions = [s for s in sig.registry_sessions(self.sessions_dir) if s.kind in ("interactive", "")]
        mapped, unmapped = sig.session_index(sessions, list(self.windows.values()))
        claimed = {s.pid for ss in mapped.values() for s in ss}
        self.orphans = {}
        for w in self.windows.values():
            if w.label in mapped:
                continue
            pids = sig.orphan_pids(w, claimed)
            if pids:
                self.orphans[w.label] = pids
                mapped[w.label] = [unregistered_session(pid, started) for pid, started in pids]
        orphan_pids = {pid for pids in self.orphans.values() for pid, _ in pids}
        return mapped, unmapped, [s for s in sessions if not s.vscode and s.pid not in orphan_pids]

    def idle(self, sessions: List[sig.RegSession], now: float) -> bool:
        limit = self.o.idle_ignore_hours * 3600
        return bool(sessions) and all(s.status == "idle" and s.status_since is not None
                                      and now - s.status_since >= limit for s in sessions)

    def window_state(self, label: str, sessions: List[sig.RegSession]) -> Tuple[str, str, Optional[float]]:
        """The window's Remote Control state; a window holding several live sessions
        (Claude tabs) is judged by its bridges (rc_signals.window_state, live). A window
        that has logged no line this agent can read since a switch that should have
        stopped it is 'unknown' (its last readable line, from before the switch, says
        nothing about now); so is one with no readable line at all."""
        w = self.by_label(label)
        events = w.events if w else []
        mark = self.unreadable.get(label)
        if mark is not None and any(e.seq > mark["seq"] and e.kind in ("state", "owner_changed") for e in events):
            del self.unreadable[label]                    # a line it can read again: the state is known
            mark = None
        if mark is not None:
            return "unknown", (f"no Remote Control line this agent can read since the switch to account "
                               f"{mark['account']} at {time.strftime('%H:%M', time.localtime(mark['t0']))} "
                               f"(extension {self.versions(w)}): the CLI's log lines may have changed, "
                               + SURVIVED.format(account=mark["account"])), mark["t0"]
        state, detail, since = sig.window_state(events, live=max(1, len(sessions)))
        if state == "unknown" and any(s.bridge_known for s in sessions):
            detail = (f"its session file shows Remote Control off and nothing says since when or why (extension "
                      f"{self.versions(w)}): turn it on there, or the next switch re-arms it")
        elif state == "unknown" and w is not None and w.channels:
            detail = (f"no Remote Control line this agent can read since its Claude tab launched (extension "
                      f"{self.versions(w)}): the CLI's log lines may have changed")
        return state, detail, since

    @staticmethod
    def versions(w: Optional[sig.WindowLog]) -> str:
        return ", ".join(sorted(w.versions)) if w is not None and w.versions else "version unknown"

    def unreadable_is_a_problem(self, label: str, state: str, sessions: List[sig.RegSession]) -> bool:
        """An 'unknown' window is a problem when a switch should have left a line in it,
        or when its Claude tab launched with auto-connect on (the CLI then always logs
        how Remote Control started) and nothing it logged can be read."""
        if state != "unknown":
            return False
        if label in self.unreadable:
            return True
        w = self.by_label(label)
        return (w is not None and bool(w.channels) and self.settings_key == "true"
                and not any(sig.project_opt_out(c) for c in self.project_cwds(label, sessions)))

    def project_cwds(self, label: str, sessions: List[sig.RegSession]) -> List[str]:
        """The project folders a window's sessions run in: each registered session's cwd;
        for a window held by unregistered sessions (no registry entry, so no cwd) every
        folder its own spawn lines name (rc_signals.WindowLog.cwds)."""
        out = [s.cwd for s in sessions if s.cwd]
        w = self.by_label(label)
        if label in self.orphans and w is not None:
            out += sorted(w.cwds)
        return list(dict.fromkeys(out))

    def account_at(self, t: Optional[float]) -> Optional[str]:
        """The account that was active at time t, by the switches this agent confirmed
        (before the first one: the account it found at start)."""
        if t is None or not self.history:
            return None
        acct = self.history[0][1]
        for since, a in self.history:
            if since <= t:
                acct = a
        return acct

    def note_put_back(self, now: float) -> None:
        """The key was missing and put back: something other than the flip removed it."""
        self.put_backs = [t for t in self.put_backs if now - t < 3600] + [now]

    def owed(self, label: str, sessions: List[sig.RegSession]) -> Tuple[int, Optional[int]]:
        """(bridges an account change stopped in this window that are not back, at most
        one per live session; the anchor a reconnect must follow) - rc_signals.down_bridges."""
        w = self.by_label(label)
        return sig.down_bridges(w.events, live=len(sessions)) if w else (0, None)

    @staticmethod
    def reason(state: str, detail: str) -> str:
        """What a down window's alert is about: its state line. The episode's alert and
        the monitor's give the same reason for the same window, so one is enough."""
        return f"{state}: {detail}"

    def anchor_id(self, w: sig.WindowLog, seq: int) -> str:
        for e in w.events:
            if e.seq == seq:
                return f"{e.utc:.3f}" if e.utc is not None else f"line{seq}"
        return f"line{seq}"

    def handled(self, label: str, aid: str) -> bool:
        return aid in self.state["handled"].get(label, [])

    def mark_handled(self, label: str, aid: str) -> None:
        lst = self.state["handled"].setdefault(label, [])
        if aid not in lst:
            lst.append(aid)

    # --- the loop -------------------------------------------------------------
    def start(self) -> Optional[int]:
        first = cswap_accounts.active_account(self.cfg)
        if first is None:
            print("rc_reconnect: cannot read cswap's active account (sequence.json under the guard's "
                  "cswap_dir / CLAUDE_USAGE_GUARD_CSWAP_DIR); refusing to run blind", file=sys.stderr)
            return 2
        self.seen_account = first
        self.account = first                  # cswap's word; ~/.claude.json is a cross-check (check_identity)
        self.history.append((_now(), first))
        self.check_identity(_now())
        self.repair_journal()
        self.refresh_windows()
        self.r.log(f"watching cswap account {first} (poll {self.o.poll:g} s, consent="
                   f"{'yes' if self.consent() else 'no'}, dry_run={self.o.dry_run}, healthcheck="
                   f"{'on' if self.hc.url else 'off'}, windows {len(self.windows)})")
        if not self.hc.url:
            self.r.log("no outside alert channel (--healthcheck-url): a dead daemon or a Remote Control that "
                       "stays down reaches the owner only as a macOS notification")
        return None

    def run(self) -> int:
        code = self.start()
        if code is not None:
            return code
        while not self.stopping:
            self.ticked = False
            try:
                self.loop_once()
            except Exception as exc:  # noqa: BLE001 - keep pinging, so the outside check pages
                self.internal_error(exc)
            else:
                if self.ticked and self.problems.pop("internal", None) is not None:
                    self.alerts.clear("internal", "rc_reconnect runs clean again after an internal error")
            time.sleep(self.o.poll)
        self.r.log("stopped")
        return 0

    def internal_error(self, exc: Exception) -> None:
        """A bug must not crash-loop the agent (each restart could flip again) nor go
        quiet: it is logged with its traceback once, alerted, and reported to the
        healthcheck as a problem (at most once per --tick, however often it recurs)
        until a loop that ran the tick runs clean again. An error inside the episode's
        own step ends that episode ("crashed": the same step would fail again); one
        elsewhere (the tick, the log reading) leaves a running episode alone. A flip cut
        off by it is finished from the journal on the next tick."""
        import traceback
        now = _now()
        text = f"rc_reconnect hit an internal error: {exc!r}"
        if self.problems.get("internal") != text:
            self.r.log(text + "\n" + traceback.format_exc())
        self.problems["internal"] = text
        self.alerts.raise_("internal", text)
        if self.stepping and self.episode is not None and self.episode.phase != "done":
            self.episode.phase, self.episode.outcome, self.episode.ended = "done", "crashed", now
            self.last_episode = self.episode.summary()
        self.stepping = False
        if now < self.next_internal_ping:
            return
        self.next_internal_ping = now + self.o.tick
        try:
            self.write_status(now)
            self.hc.ping(list(self.problems.values()))
        except Exception:  # noqa: BLE001
            pass

    def loop_once(self) -> None:
        now = _now()
        self.beat(now)
        self.poll_account(now)
        self.read_logs()
        self.check_request(now)
        if self.o.catch_up:
            self.check_witnesses(now)
        self.check_consent(now)
        if self.episode is not None and self.episode.phase != "done":
            self.stepping = True
            self.step(_now())
            self.stepping = False
        self.check_recovery(_now())
        if now >= self.next_tick:
            self.next_tick = now + self.o.tick      # before the tick: a tick that raises waits its turn too
            self.tick(_now())
            self.ticked = True

    # --- switches --------------------------------------------------------------
    def poll_account(self, now: float) -> None:
        acct = cswap_accounts.active_account(self.cfg)
        if acct is None:
            if self.cswap_fail_since is None:
                self.cswap_fail_since = now
            if now - self.cswap_fail_since >= self.o.cswap_alert_minutes * 60:
                text = (f"cannot read cswap's active account for {self.o.cswap_alert_minutes:g} min; a switch "
                        "would go unnoticed")
                self.problems["cswap"] = text
                self.alerts.raise_("cswap", text)
            return
        if self.cswap_fail_since is not None:
            self.cswap_fail_since = None
            self.problems.pop("cswap", None)
            self.alerts.clear("cswap", "cswap's active account is readable again")
        if acct != self.seen_account:
            self.r.log(f"account switched {self.seen_account} -> {acct}")
            self.seen_account = acct
            self.pending = (acct, now)
            self.pending_at = self.switched_at(now)
        if self.pending is not None:
            target, since = self.pending
            agrees = self.identity_matches(target)
            if not agrees and now - since < self.o.confirm_account:
                return                                    # cswap's two writes are milliseconds apart: a grace
            self.pending = None
            self.r.log(f"switch to account {target} " + (
                "confirmed by ~/.claude.json" if agrees else
                f"taken from cswap's sequence.json: ~/.claude.json shows another account after "
                f"{self.o.confirm_account:g} s (a note, not a gate; cswap writes sequence.json last)"))
            if target != self.account:
                self.account = target
                # The account history is dated by cswap's own stamp; the settle runs from
                # this agent's sight of the switch (a stamp too early must never make the
                # flip run before the CLIs have logged their stops).
                self.history = (self.history + [(min(since, self.pending_at), target)])[-HISTORY_KEEP:]
                # The CLIs follow the login (the token cswap writes first), not ~/.claude.json's
                # oauthAccount: a window up on the old account is expected to log a stop
                # whatever that file shows now (a long-lived CLI can write an old copy back ~2 s
                # after the switch, before a busy agent may first look).
                self.start_episode(target, "switch", since, now)
        self.check_identity(now)

    def identity_slot(self, uuid: Optional[str]) -> Optional[str]:
        """The cswap account number whose uuid is `uuid`, or None."""
        d = cswap_accounts.cswap_dir(self.cfg)
        seq = read_json(d / "sequence.json") if d is not None else None
        accounts = seq.get("accounts") if isinstance(seq, dict) else None
        if not isinstance(accounts, dict) or not uuid:
            return None
        return next((str(n) for n, rec in accounts.items() if isinstance(rec, dict) and rec.get("uuid") == uuid), None)

    def check_identity(self, now: float) -> None:
        """~/.claude.json against cswap's account, every poll. A disagreement on its own is a
        note, told once per pair (a long-lived Claude Code process can write an old
        oauthAccount back: on this machine once so far, 2026-10-12 23:36, ~2 s after a switch,
        and it then lasted for hours; the login and Remote Control follow the token, not that
        field). Where the file last moved to an account cswap does not show is kept
        (identity_moved: between this poll and the one before, and to which uuid)."""
        target = self.seen_account
        cur = sig.claude_identity(self.claude_json)[0]
        before, self.identity_checked_at = self.identity_checked_at, now
        moved, self.identity_cur = cur != self.identity_cur, cur
        agrees = target is not None and self.identity_matches(target)
        self.identity_agrees = agrees
        if agrees:
            self.identity_noted = None
        else:
            if moved:
                # It moved to the account it shows now since the last poll; at the first poll
                # (the agent's start) nobody knows when, so no stop is ever tied to it.
                self.identity_moved = (before, now, cur) if before is not None and cur else None
            if self.identity_noted != (target, cur):
                self.identity_noted = (target, cur)
                self.r.log(f"note: cswap says account {target} but ~/.claude.json shows another account "
                           f"({sig.short(cur) or 'none'}); acting on cswap's account (a Claude Code process may "
                           "have written an old copy back)")
        self.check_login_change(now, target)

    def check_login_change(self, now: float, target: Optional[str]) -> None:
        """A login change (check_witnesses: the CLIs logged an account change cswap did not
        make as ~/.claude.json moved; a cswap switch cut short, a /login by hand) is a problem
        after --confirm-account-seconds, until cswap records a switch (its sequence.json mark
        changes: the owner's `cswap switch`, cswap auto, the guard). Not until the two files
        merely agree: a window's CLI writing its old account back makes them agree within
        seconds while the login stays where it moved."""
        if self.identity_witness is None:
            return
        if cswap_mark(self.cfg) != self.identity_witness_mark:
            self.identity_witness = None
            if self.problems.pop("identity", None) is not None:
                self.alerts.clear("identity", f"cswap switched since the account change it did not make (now account "
                                              f"{target}); the login and cswap agree again")
            return
        if now - self.identity_witness < self.o.confirm_account:
            return
        when = time.strftime("%H:%M:%S", time.localtime(self.identity_witness))
        text = (f"the signed-in account changed with no cswap switch at {when}: the CLIs logged an account change to "
                f"{sig.short(self.identity_witness_uuid) or 'another account'} while cswap says account {target} "
                "(a cswap switch cut short, or a /login by hand; ~/.claude.json may show either account now, a "
                "Claude Code process writes old copies back); Remote Control was re-armed on the account the "
                "sessions hold now — run `cswap status`, then `cswap switch <the account you want>`")
        self.problems["identity"] = text
        self.alerts.raise_("identity", text, reason="login change")

    def switched_at(self, now: float) -> float:
        """When cswap switched (cswap_switched_at: its own stamp), not this agent's poll (up
        to a poll late, longer when a flip or an alert held the loop): a bridge that
        connects on the new account between the two must count as the new account's. The
        poll time when the stamp is missing, unreadable or too old."""
        t = cswap_switched_at(self.cfg, now)
        return now if t is None else t

    def start_episode(self, account: str, trigger: str, t0: float, now: float, request_id: str = "",
                      settle_now: bool = False) -> None:
        cur = self.episode
        carried: Dict[str, int] = {}
        if cur is not None and cur.phase != "done":
            if cur.account == account and not request_id:
                return
            self.r.log(f"episode {cur.id} replaced by a newer switch (account {account})")
            cur.phase, cur.outcome, cur.ended = "done", "replaced", now
            self.last_episode = cur.summary()
            carried = dict(cur.expect)
        self.counter += 1
        settle = now if request_id or settle_now else max(now, t0 + self.o.settle)
        ep = Episode(id=f"e{self.counter}-{int(now) % 100000}", account=account, trigger=trigger, t0=t0,
                     settle_until=settle, request_id=request_id)
        if trigger == "switch":
            # A switch replacing one still settling (1 -> 2 -> 1): the windows the first
            # switch had to stop are still expected to log a stop (its own expectation
            # sees them up on the account they connected on, so it expects none).
            ep.expect = self.expected_stops(account)
            for label, seq in carried.items():
                ep.expect[label] = min(seq, ep.expect.get(label, seq))
            if self.recovery:
                self.r.log(f"episode {ep.id}: the switch re-arms every window; pending retries dropped")
                self.recovery.clear()
        self.episode = ep
        self.r.log(f"episode {ep.id}: account {account} (trigger: {trigger})")

    def expected_stops(self, account: str) -> Dict[str, int]:
        """The windows this switch must stop: up now, on a bridge that connected while
        another account was active. {label: the window's last line number now}."""
        self.read_logs()
        mapped, _, _ = self.live()
        out: Dict[str, int] = {}
        for label, sessions in mapped.items():
            w = self.by_label(label)
            state, _, since = self.window_state(label, sessions)
            on = self.account_at(since)
            if w is not None and state == "up" and on is not None and on != account:
                out[label] = w.seq
        return out

    def check_witnesses(self, now: float) -> None:
        if (self.episode is not None and self.episode.phase != "done") or self.account is None or self.pending:
            return
        mapped, _, _ = self.live()
        for label, sessions in mapped.items():
            w = self.by_label(label)
            if w is None:
                continue
            needed, anchor = self.owed(label, sessions)
            if not needed:
                continue
            aid = self.anchor_id(w, anchor)
            if self.handled(label, aid):
                continue
            trigger = "catch-up" if anchor <= self.loaded_seq.get(label, 0) else "witness"
            ev = next((e for e in w.events if e.seq == anchor), None)
            t0 = ev.utc if ev is not None and ev.utc is not None else now
            account = self.account
            moved_to = self.login_change_at(min(t0, now))
            if trigger == "witness" and moved_to is not None:
                # The CLIs logged an account change that cswap did not make, as ~/.claude.json
                # moved to another account (check_identity): the login is that account, even
                # when a window's CLI has written cswap's account back into the file since.
                # Bridges connect on it from now on (the account history), and the episode is
                # labelled with it. A stop long after the file moved (an old copy written back
                # hours ago) is a plain witness under cswap's account.
                if self.identity_witness is None:
                    self.identity_witness = now
                    self.identity_witness_mark = cswap_mark(self.cfg)
                self.identity_witness_uuid = moved_to
                slot = self.identity_slot(moved_to)
                if slot is not None:
                    account = slot
                    self.history = (self.history + [(min(t0, now), slot)])[-HISTORY_KEEP:]
            self.start_episode(account, trigger, min(t0, now), now)
            return

    def login_change_at(self, t: float) -> Optional[str]:
        """An account-change stop logged at t is the login moving (not cswap's switch, not an
        old copy written back long ago) when ~/.claude.json moved to an account cswap does
        not show within --confirm-account-seconds of it: the CLIs log the stop ~2 s after the
        login changes, and the file moves with the login (or a moment after the token).
        Returns the uuid it moved to, or None."""
        if self.identity_moved is None:
            return None
        lo, hi, uuid = self.identity_moved
        if not lo - self.o.confirm_account <= t <= hi + self.o.confirm_account:
            return None
        return None if self.account is not None and self.identity_slot(uuid) == self.account else uuid

    def check_consent(self, now: float) -> None:
        """A switch that ended 'no-consent' left its windows down. Once the owner's consent
        file is there (given while the agent ran, or found at a start), those windows are
        re-armed once: an episode with trigger 'consent' (nothing owed: nothing written)."""
        deferred = self.state.get("deferred")
        if (not deferred or (self.episode is not None and self.episode.phase != "done") or self.account is None
                or self.pending or self.o.dry_run or not self.consent()):
            return
        self.state.pop("deferred", None)
        when = time.strftime("%H:%M", time.localtime(deferred.get("at", now))) if isinstance(deferred, dict) else "?"
        self.r.log(f"consent given: re-arming what the switch without consent ({when}) left down")
        self.start_episode(self.account, "consent", now, now, settle_now=True)
        self.save_state()

    def check_request(self, now: float) -> None:
        path = self.gdir / REQUEST_FILE
        if not path.exists():
            return
        req = read_json(path)
        try:
            path.unlink()
        except OSError:
            pass
        if not isinstance(req, dict) or not req.get("id"):
            return
        asked = req.get("requested_at")
        if not isinstance(asked, (int, float)) or not now - REQUEST_MAX_AGE <= asked <= now + 5:
            if not isinstance(asked, (int, float)):
                why = "undated"
            elif asked > now:
                why = f"dated in the future ({asked - now:.0f} s ahead of this Mac's clock)"
            else:
                why = f"{now - asked:.0f} s old, too old"
            self.r.log(f"dropped flip request {req.get('id')} ({req.get('reason') or 'flip'}): {why} "
                       f"(its requester waits at most {REQUEST_MAX_AGE:g} s); not flipping unasked")
            return
        account = self.account or self.seen_account or "?"
        self.start_episode(account, f"request: {req.get('reason') or 'flip'}", now, now, request_id=str(req["id"]))

    # --- one episode, step by step -------------------------------------------------
    def step(self, now: float) -> None:
        ep = self.episode
        if ep.phase == "settle":
            if now < ep.settle_until:
                return
            ep.phase, ep.wait_until = "wait_failed", now + self.o.failed_wait
        if ep.phase == "wait_failed":
            if self.failed_pending() and now < ep.wait_until:
                return
            self.attempt(ep)
            return
        if ep.phase == "confirm" and now >= ep.confirm_until:
            self.evaluate(ep, now)
            return
        if ep.phase == "retry_wait" and now >= ep.retry_at:
            self.attempt(ep)

    def failed_pending(self) -> bool:
        """A window whose bridge logged owner_changed but not yet its failed line."""
        mapped, _, _ = self.live()
        for label in mapped:
            w = self.by_label(label)
            bridge = [e for e in (w.events if w else []) if e.kind in ("state", "owner_changed")]
            if bridge and bridge[-1].kind == "owner_changed":
                return True
        return False

    def attempt(self, ep: Episode) -> None:
        now = _now()
        ep.attempt += 1
        self.read_logs()
        mapped, unmapped, _ = self.live()
        unwatched = [s for s in unmapped if not self.idle([s], now)]
        if not mapped and not unwatched:
            return self.finish(ep, "nothing-to-do", "no VS Code session; nothing to re-arm")
        # A retry keeps the windows the first attempt set out to prove (a window that
        # shows 'connected' without proof is still owed one), except a window closed
        # since; a window stopped again since is measured from its new failure line.
        self.drop_closed(ep, mapped)
        targets: Dict[str, Target] = dict(ep.targets)
        for label, sessions in mapped.items():
            needed, anchor = self.owed(label, sessions)
            if needed:
                targets[label] = Target(label, needed, anchor, self.idle(sessions, now))
        if ep.attempt == 1:
            self.unreadable_stops(ep, mapped, targets, now)
            self.down_on_other_failures(mapped, targets, now)
        ep.unwatched = [s.name or str(s.pid) for s in unwatched]
        if not targets and not ep.request_id and not unwatched:
            if ep.closed:
                return self.finish(ep, "nothing-to-do", "every window it was for was closed")
            return self.finish(ep, "nothing-to-do", "no channel lost Remote Control; nothing to re-arm")
        ep.targets = targets
        if self.blocked(ep, mapped, unwatched, now):
            return
        ep.flip_seq = {label: self.by_label(label).seq for label in mapped if self.by_label(label)}
        ok, why, io_error = self.flip(ep)
        if not ok:
            self.alerts.raise_("flip", f"the settings flip failed for account {ep.account}: {why}")
            if io_error:                # a folder not writable, a full disk: the owner can fix it
                self.remember_blocked(ep, "settings", now)
            return self.finish(ep, "blocked", why)
        if ep.attempt == 1:
            self.state["episodes"].append(now)
            self.save_state()
        ep.phase, ep.confirm_until = "confirm", _now() + self.o.confirm

    def unreadable_stops(self, ep: Episode, mapped: Dict[str, List[sig.RegSession]], targets: Dict[str, Target],
                         now: float) -> None:
        """A window this switch must have stopped (up on the old account at the switch)
        that has logged no bridge line this agent can read since: the CLI's wording
        changed (or Remote Control survived the switch). Alerted once per window and
        extension version; re-armed anyway, and 'unknown' until a readable line comes.
        A readable stop clears an earlier such alert."""
        for label, seq0 in ep.expect.items():
            w = self.by_label(label)
            if w is None or label not in mapped:
                continue
            after = [e for e in w.events if e.seq > seq0 and e.kind in ("state", "owner_changed")]
            if any(sig.is_account_change_failure(e) for e in after):
                self.alerts.clear(f"format:{label}", f"the CLI's stop lines in {label} can be read again")
                continue
            if after:
                continue                  # a readable line, if not the stop: the state is known
            self.unreadable[label] = {"seq": seq0, "account": ep.account, "t0": ep.t0}
            self.alerts.raise_(f"format:{label}", (
                f"the switch to account {ep.account} stopped nothing this agent can read in {label} (extension "
                f"{self.versions(w)}): either the CLI's log lines may have changed (run rc_drill.py --mode flip, "
                f"and update rc_signals.py), " + SURVIVED.format(account=ep.account) + "; re-arming it anyway"),
                reason=f"unreadable {self.versions(w)}")
            if label not in targets:
                targets[label] = Target(label, 1, seq0, self.idle(mapped[label], now), cause="unreadable")

    def down_on_other_failures(self, mapped: Dict[str, List[sig.RegSession]], targets: Dict[str, Target],
                               now: float) -> None:
        """A one-tab window down on another failure (the network dropped it before the
        switch, so the switch stopped nothing there): the flip turns error channels on
        too. Not a broken login (no flip repairs that) and not the owner's toggle-off.
        Nor is a window left out whose session file says off while nothing says why (it went
        off before this agent started)."""
        for label, sessions in mapped.items():
            w = self.by_label(label)
            if (label not in targets and w is not None and any(s.bridge_known for s in sessions)
                    and self.window_state(label, sessions)[0] == "unknown"):
                targets[label] = Target(label, 1, w.seq, self.idle(sessions, now), cause="down")
                continue
            if label in targets or w is None or len(sessions) != 1:
                continue
            failure = sig.failure_anchor(w.events)
            if failure is not None and not sig.is_login_failure(failure.detail):
                targets[label] = Target(label, 1, failure.seq, self.idle(sessions, now), cause="down")

    def blocked(self, ep: Episode, mapped: Dict[str, List[sig.RegSession]], unwatched: List[sig.RegSession],
                now: float) -> bool:
        what = ", ".join(f"{t.label} ({t.needed})" for t in ep.targets.values()) or "no window down"
        if unwatched:
            what += f"; sessions with no window log: {', '.join(ep.unwatched)}"
        if self.o.dry_run:
            self.r.log(f"DRY-RUN episode {ep.id}: would flip {KEY} now for account {ep.account}: {what}")
            self.finish(ep, "dry-run", "dry run: nothing written")
            return True
        if not self.consent():
            self.r.log(f"episode {ep.id}: no consent file ({CONSENT_FILE}); would flip {KEY} now for account "
                       f"{ep.account} ({what}) — not writing (install_rc_agents.py --allow-settings-edit)")
            self.finish(ep, "no-consent", "no consent file")
            return True
        s = sig.read_settings(self.settings_path)
        problem = self.settings_problem(s)
        if problem:
            key, text = problem
            self.alerts.raise_(key, text, remind=key != "settings-off")
            if key != "settings-off":       # the owner's own choice is not a fault to wait out
                self.remember_blocked(ep, key, now)
            self.finish(ep, "blocked", text)
            return True
        if s.key == "absent":
            ok, why = self.put_key_back("before the flip")
            if not ok:
                self.remember_blocked(ep, "settings", now)
                self.finish(ep, "blocked", f"{KEY} is missing and could not be put back: {why}")
                return True
            self.note_put_back(now)
        blocker = sig.managed_settings_block(self.o.managed_settings)
        if blocker:
            text = f"Remote Control is off by system policy ({blocker}); not flipping"
            self.alerts.raise_("managed", text)
            self.remember_blocked(ep, "managed", now)
            self.finish(ep, "blocked", text)
            return True
        opt_out = self.project_opt_out(mapped, unwatched)
        if opt_out:
            cwd, opt = opt_out
            text = (f"project {cwd} turns Remote Control off ({opt}): a flip would turn it OFF for "
                    "that project's connected sessions; not flipping — remove that setting or close "
                    "the window")
            self.alerts.raise_("optout", text)
            self.remember_blocked(ep, "optout", now)
            self.finish(ep, "blocked", text)
            return True
        if ep.attempt == 1:
            recent = [t for t in self.state["episodes"] if now - t < 3600]
            if len(recent) >= self.o.max_per_hour:
                text = (f"episode budget reached ({len(recent)} flips in the last hour, at most "
                        f"{self.o.max_per_hour}); not flipping for account {ep.account}")
                self.alerts.raise_("budget", text)
                self.finish(ep, "blocked", text)
                return True
        return False

    def project_opt_out(self, mapped: Dict[str, List[sig.RegSession]],
                        unwatched: List[sig.RegSession]) -> Optional[Tuple[str, str]]:
        """(project folder, the file) of the first live session's project that turns Remote
        Control off, or None."""
        cwds = [c for label, sessions in sorted(mapped.items()) for c in self.project_cwds(label, sessions)]
        for cwd in dict.fromkeys(cwds + [x.cwd for x in unwatched]):
            opt = sig.project_opt_out(cwd)
            if opt:
                return cwd, opt
        return None

    def remember_blocked(self, ep: Episode, cause: str, now: float) -> None:
        """A switch blocked by something the owner can remove (settings.json unusable or not
        writable, a managed-settings block, a project opt-out) is owed a re-arm once it is
        gone (check_repaired), not only at the next switch. A block met by a `repaired`
        attempt itself keeps the backoff running; a new one starts it afresh."""
        if ep.trigger != "repaired":
            self.repair_tries, self.next_repair_try = 0, 0.0
        self.state["blocked"] = {"at": now, "account": ep.account, "cause": cause}

    def block_standing(self) -> Optional[str]:
        """What still blocks a flip that the owner can remove, or None (the pre-checks of
        `blocked`, read-only; a missing key is not one: the flip puts it back)."""
        problem = self.settings_problem(sig.read_settings(self.settings_path))
        if problem:
            return problem[0]
        if sig.managed_settings_block(self.o.managed_settings):
            return "managed"
        mapped, unmapped, _ = self.live()
        unwatched = [s for s in unmapped if not self.idle([s], _now())]
        return "optout" if self.project_opt_out(mapped, unwatched) else None

    def check_repaired(self, now: float) -> None:
        """A switch that ended 'blocked' on something the owner can remove left its windows
        down. Once the tick finds that cause gone (the owner fixed the file, removed the
        opt-out), those windows are re-armed: an episode with trigger 'repaired' (nothing
        owed: nothing written). The memory is spent only by that episode's end (finish), not
        by its start: an attempt that meets the cause again (a file-system error no read-only
        check sees) or the hourly budget keeps it, and the next attempt waits a growing
        backoff (a tick, two, three ... at most 20 ticks: 30 s up to 10 min)."""
        blocked = self.state.get("blocked")
        if (not blocked or (self.episode is not None and self.episode.phase != "done") or self.account is None
                or self.pending or self.o.dry_run or now < self.next_repair_try or not self.consent()
                or self.block_standing() is not None):
            return
        self.repair_tries += 1
        self.next_repair_try = now + min(20, self.repair_tries) * self.o.tick
        cause = blocked.get("cause", "?") if isinstance(blocked, dict) else "?"
        when = time.strftime("%H:%M", time.localtime(blocked.get("at", now))) if isinstance(blocked, dict) else "?"
        self.r.log(f"what blocked the re-arm at {when} ({cause}) is gone: re-arming what that switch left down"
                   + (f" (attempt {self.repair_tries})" if self.repair_tries > 1 else ""))
        self.start_episode(self.account, "repaired", now, now, settle_now=True)
        self.save_state()

    def settings_problem(self, s: sig.Settings) -> Optional[Tuple[str, str]]:
        """Why the flip cannot run on this file, as (alert key, text), or None.
        'settings-off' (an explicit false) is the owner's choice, not a fault."""
        if s.key == "missing":
            return "settings", "~/.claude/settings.json is missing; Remote Control cannot be re-armed"
        if s.key == "unreadable":
            return "settings", (f"~/.claude/settings.json is not valid JSON ({s.error}); Remote Control cannot "
                                "be re-armed until it is fixed")
        if s.key == "false":
            return "settings-off", (f"{KEY} is turned off in ~/.claude/settings.json (the owner's choice): "
                                    "Remote Control is not re-armed after account switches")
        if s.key == "other":
            return "settings", f"{KEY} in ~/.claude/settings.json is neither true nor false; not flipping"
        if s.style is None:
            return "settings", ("~/.claude/settings.json is not in Claude Code's own format (JSON with a "
                                "2-space indent, as Claude Code writes it); not rewriting it — Remote Control "
                                "will not come back by itself until Claude Code rewrites the file")
        return None

    # --- the flip ----------------------------------------------------------------
    def flip(self, ep: Episode) -> Tuple[bool, str, bool]:
        """(ok, why not, whether it failed on a file-system error the owner can fix)."""
        s = sig.read_settings(self.settings_path)
        if s.key != "true" or s.style is None:
            return False, f"settings.json changed before the flip ({s.key})", False
        index = s.key_index()
        self.state["key_index"] = index
        journal = {"started_at": _now(), "episode": ep.id, "index": index, "mode": s.mode,
                   "original": base64.b64encode(s.raw).decode()}
        try:
            write_private_json(self.gdir / JOURNAL_FILE, journal)
            write_private(self.gdir / BACKUP_FILE, s.raw)
        except OSError as exc:
            return False, f"cannot write the flip journal: {exc}", True
        doc, _ = sig.without_key(s.doc)
        try:
            sig.write_atomic(self.settings_path, sig.dump_settings(doc, s.style), s.mode)
        except OSError as exc:
            self.remove_journal()
            return False, f"cannot write ~/.claude/settings.json: {exc}", True
        ep.flips += 1
        ep.write1_time = _now()
        self.r.log(f"episode {ep.id}: flip {ep.attempt}: removed {KEY} (write 1)")
        time.sleep(self.o.flip_gap * ep.attempt)
        ok, why = self.put_key_back(f"episode {ep.id}: flip {ep.attempt} (write 2)", index, quiet=True)
        if not ok:
            return False, f"could not re-add {KEY} after write 1: {why}", why.startswith("cannot write")
        ep.flip_time = _now()
        self.r.log(f"episode {ep.id}: flip {ep.attempt}: re-added {KEY}: true (write 2)")
        for repair in range(1, KEY_REPAIRS + 1):
            time.sleep(self.o.verify_delay)
            if sig.read_settings(self.settings_path).key == "true":
                break
            self.r.log(f"episode {ep.id}: another writer dropped {KEY} after write 2; putting it back "
                       f"(repair {repair})")
            if self.put_key_back(f"episode {ep.id}: repair {repair}", index, quiet=True)[0]:
                self.note_put_back(_now())
        else:
            if sig.read_settings(self.settings_path).key != "true":
                return False, f"another writer keeps removing {KEY} from ~/.claude/settings.json", False
        self.remove_journal()
        self.r.log(f"episode {ep.id}: flip {ep.attempt}: verified")
        return True, "", False

    def put_key_back(self, why: str, index: Optional[int] = None, quiet: bool = False) -> Tuple[bool, str]:
        """Make the key true again in the file as it is now (other writers' changes
        kept, the key at its old position). Never rewrites a file that is not in
        Claude Code's own format. (ok, why not)."""
        index = self.state.get("key_index") if index is None else index
        index = -1 if index is None else index
        s = sig.read_settings(self.settings_path)
        for _ in range(5):
            if s.key == "true":
                return True, ""
            if s.key == "false":
                self.r.log(f"{why}: {KEY} is now false (someone turned it off); left as is")
                return False, f"{KEY} is now false (turned off by someone else)"
            if s.key in ("absent", "other") and s.doc is not None:
                if s.style is None:
                    return False, ("the file is not in Claude Code's own format (JSON with a 2-space indent); "
                                   "not rewriting it")
                doc = sig.with_key_at(s.doc, KEY, True, index)
                try:
                    sig.write_atomic(self.settings_path, sig.dump_settings(doc, s.style), s.mode)
                except OSError as exc:
                    self.r.log(f"{why}: could not write {KEY} back: {exc}")
                    return False, f"cannot write the file: {exc}"
                if not quiet:
                    self.r.log(f"{why}: {KEY} was missing from ~/.claude/settings.json; put it back")
                return True, ""
            time.sleep(0.2)                         # missing or half-written: another writer at work
            s = sig.read_settings(self.settings_path)
        journal = read_json(self.gdir / JOURNAL_FILE)
        if isinstance(journal, dict) and journal.get("original"):
            sig.write_atomic(self.settings_path, base64.b64decode(journal["original"]), journal.get("mode"))
            self.alerts.raise_("settings-restored", f"~/.claude/settings.json was {s.key} during a flip; "
                                                    "restored the copy taken just before it")
            return True, ""
        return False, f"the file is {s.key}"

    def remove_journal(self) -> None:
        try:
            (self.gdir / JOURNAL_FILE).unlink()
        except OSError:
            pass

    def repair_journal(self) -> None:
        """A journal means a flip was cut off between its writes (or just before
        removing the journal): put the key back. The journal stays until that
        worked, so a later start still knows the missing key is ours."""
        journal = read_json(self.gdir / JOURNAL_FILE)
        if journal is None:
            if (self.gdir / JOURNAL_FILE).exists():
                self.remove_journal()
            return
        s = sig.read_settings(self.settings_path)
        started = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(journal.get("started_at", 0)))
        if s.key == "absent":
            ok, why = self.put_key_back("interrupted flip", journal.get("index", -1), quiet=True)
            if not ok:
                note = f"an interrupted flip (started {started}) left {KEY} out and it cannot be put back yet: {why}"
                if self.journal_note != note:
                    self.journal_note = note
                    self.r.log(note)
                return
            self.r.log(f"finished an interrupted flip (started {started}): put {KEY} back in "
                       "~/.claude/settings.json")
        elif s.key in ("unreadable", "missing") and journal.get("original"):
            sig.write_atomic(self.settings_path, base64.b64decode(journal["original"]), journal.get("mode"))
            self.alerts.raise_("settings-restored", f"~/.claude/settings.json was {s.key} after an interrupted "
                                                    f"flip (started {started}); restored the copy taken before it")
        else:
            self.r.log(f"removed the journal of a flip that had finished (started {started})")
        self.journal_note = ""
        self.remove_journal()

    # --- proof --------------------------------------------------------------------
    def drop_closed(self, ep: Episode, mapped: Dict[str, List[sig.RegSession]]) -> None:
        """A target window with no live session any more was closed: nothing there can
        come back, so it is neither waited for, flipped for, counted nor alerted."""
        for label in [x for x in ep.targets if x not in mapped]:
            del ep.targets[label]
            ep.proofs.pop(label, None)
            ep.closed.append(label)
            self.r.log(f"episode {ep.id}: window {label} was closed; not waited for")

    def settings_seen(self, ep: Episode, mapped: Dict[str, List[sig.RegSession]]) -> None:
        """Delivery evidence: how long after write 1 each window's CLI logged seeing
        settings.json change (its own watcher; the extension's is not logged)."""
        for label in mapped:
            w = self.by_label(label)
            if w is None or label in ep.seen or ep.write1_time is None:
                continue
            seen = next((e for e in w.events if e.kind == "settings_seen" and e.utc is not None
                         and e.seq > ep.flip_seq.get(label, w.seq)), None)
            if seen is not None:
                ep.seen[label] = round(seen.utc - ep.write1_time, 2)
                self.r.log(f"episode {ep.id}: the CLI in {label} saw settings.json change "
                           f"{ep.seen[label]:.1f} s after write 1")

    def evaluate(self, ep: Episode, now: float) -> None:
        self.read_logs()
        # A key gone by the end of the proof window is put back only while the owner's
        # consent still stands (it may have been withdrawn since the flip; the tick then
        # reports the missing key instead).
        if (self.settings_key_now() == "absent" and self.consent() and not self.o.dry_run
                and self.put_key_back(f"episode {ep.id}: end of the proof window")[0]):
            self.note_put_back(now)
        mapped, _, _ = self.live()
        self.settings_seen(ep, mapped)
        self.drop_closed(ep, mapped)
        if not ep.targets:
            if ep.closed:
                self.finish(ep, "nothing-to-do", "every window it was for was closed")
            elif ep.unwatched:
                self.finish(ep, "flipped", f"flip written for {', '.join(ep.unwatched)}, whose window log was not "
                                           "found: cannot be proven")
            else:
                self.finish(ep, "flipped", "flip written and verified; no window was down after a switch")
            return
        for label, t in ep.targets.items():
            w = self.by_label(label)
            t.needed = min(t.needed, len(mapped[label]))       # a tab closed since cannot come back
            ep.proofs[label] = sig.window_proof(w.events if w else [], t.anchor, t.needed, ep.flip_seq.get(label),
                                                shared=len(mapped[label]) > 1)
        if all(p.proven for p in ep.proofs.values()):
            self.finish(ep, "reconnected", "")
            return
        for label, p in ep.proofs.items():
            if not p.proven:
                self.r.log(f"episode {ep.id}: window {label}: not back after flip {ep.attempt}: {p.why}")
        if ep.attempt < (ep.max_attempts or self.o.max_attempts):
            self.r.log(f"episode {ep.id}: attempt {ep.attempt + 1} in {self.o.retry_gap:g} s")
            ep.phase, ep.retry_at = "retry_wait", now + self.o.retry_gap
            return
        self.finish(ep, "not-reconnected", "; ".join(f"{l}: {p.why}" for l, p in ep.proofs.items() if not p.proven))

    def finish(self, ep: Episode, outcome: str, reason: str) -> None:
        """Ends the episode. Every state change and alert first, then rc_status.json,
        and the outcome line last: whoever reads the status on seeing that line (the
        drill, --flip-once, a test) finds this episode in it."""
        now = _now()
        ep.phase, ep.outcome, ep.reason, ep.ended = "done", outcome, reason, now
        for label, t in ep.targets.items():
            w = self.by_label(label)
            if w is not None:
                self.mark_handled(label, self.anchor_id(w, t.anchor))
        mapped, _, _ = self.live()
        for label, sessions in mapped.items():
            w = self.by_label(label)
            if w is None:
                continue
            needed, anchor = self.owed(label, sessions)
            if needed:
                self.mark_handled(label, self.anchor_id(w, anchor))
        if outcome == "no-consent":
            # What this switch left down is owed a flip once the owner's consent is
            # there (check_consent), not only at the next switch.
            self.state["deferred"] = {"at": now, "account": ep.account}
        elif ep.flips or (ep.trigger == "repaired" and outcome != "blocked"):
            # A written flip re-armed everything a remembered block left down; a `repaired`
            # episode that ended otherwise (nothing down any more, a window closed) owes
            # nothing either. One that was blocked again keeps the memory (check_repaired).
            if ep.flips:
                self.state.pop("deferred", None)
            self.state.pop("blocked", None)
            self.repair_tries, self.next_repair_try = 0, 0.0
        summary = ep.summary()
        self.last_episode = summary
        lines: List[str] = []
        if outcome == "reconnected":
            for label, p in ep.proofs.items():
                how = "+".join(sorted(set(p.decisions))) or "-"
                idle = " (idle window)" if ep.targets[label].idle else ""
                lines.append(f"episode {ep.id}: window {label}: proven ({how}, by "
                             f"{'the owner' if p.by_owner else 'the flip'}){idle}")
                self.down_since.pop(label, None)
                self.recovery.pop(label, None)
                self.alerts.clear(f"window:{label}", f"Remote Control back in {label} (account {ep.account})")
                if sig.NO_DECISION in p.decisions and ep.targets[label].cause == "stopped":
                    # A bridge the switch stopped had a record, so the CLI logs a decision
                    # before it connects: none readable means its wording changed. Told
                    # once per extension version; Remote Control itself is back.
                    v = self.versions(self.by_label(label))
                    self.alerts.raise_("format-decision", (
                        f"Remote Control came back in {label} (account {ep.account}), but the CLI logged no reattach "
                        f"decision line this agent can read before it connected (extension {v}): the CLI's log "
                        "format may have changed — run rc_drill.py --mode flip, and update rc_signals.py"),
                        reason=f"no decision line {v}", remind=False)
            lines.append(f"episode {ep.id}: reconnected (account {ep.account}, channels "
                         f"{summary['channels_proven']}/{summary['channels_needed']})")
        elif outcome == "not-reconnected":
            for label, p in ep.proofs.items():
                if p.proven:
                    continue
                if ep.targets[label].idle:
                    lines.append(f"episode {ep.id}: idle window {label} not back (not alerted): {p.why}")
                    continue
                state, detail, _ = self.window_state(label, mapped.get(label, []))
                retry = self.schedule_recovery(ep, label, p, state, detail, now)
                lines.append(f"episode {ep.id}: window {label}: {retry}")
                text = (f"Remote Control did not come back on account {ep.account} in {label} after "
                        f"{ep.flips} flip(s): {p.why} ({retry})")
                self.alerts.raise_(f"window:{label}", text, reason=self.reason(state, detail))
            lines.append(f"episode {ep.id}: not-reconnected: {reason}")
        else:
            lines.append(f"episode {ep.id}: {outcome}" + (f": {reason}" if reason else ""))
        self.write_status(now)
        for line in lines:
            self.r.log(line)
        if outcome == "reconnected" and self.o.notify_success:
            self.r.show(f"Remote Control back on account {ep.account} — open the Claude app on that account")

    # --- bounded retries after a failed reconnect ------------------------------------------
    def schedule_recovery(self, ep: Episode, label: str, p: sig.Proof, state: str, detail: str, now: float) -> str:
        """A window the switch stopped (or one down on another failure) whose flips failed
        for a reason no flip repairs by itself only now - the network, claude.ai - gets one
        more flip after each of --recovery-minutes (5, 15, 60), at most --recovery-per-day
        a day, without waiting for the next switch, hours away. Not a broken login, not
        the owner's toggle-off, not a window whose log the agent cannot read. Returns
        what will happen, for the log and the alert."""
        t = ep.targets[label]
        login = sig.is_login_failure(detail) or any("/login" in e for e in p.errors)
        if t.cause not in ("stopped", "down") or state == "off" or login:
            return "no automatic retry: " + ("a broken login (run /login there)" if login else
                                             "turned off by its toggle" if state == "off" else
                                             "its log cannot be read: its log lines may have changed, "
                                             + SURVIVED.format(account=ep.account))
        step = ep.recovery_step + 1 if ep.trigger == "recovery" else 0
        today = [x for x in self.state["recoveries"].get(label, []) if now - x < 86400]
        if step >= len(self.o.recovery_minutes) or len(today) >= self.o.recovery_per_day:
            return (f"no more automatic retries ({len(today)} today, at most {self.o.recovery_per_day}); the next "
                    "switch re-arms it")
        at = now + self.o.recovery_minutes[step] * 60
        self.recovery[label] = {"step": step, "at": at}
        return (f"retrying one flip at {time.strftime('%H:%M:%S', time.localtime(at))} (retry {step + 1} of "
                f"{len(self.o.recovery_minutes)}), or as soon as the outside check answers again")

    def check_recovery(self, now: float) -> None:
        """Starts the due retry (one flip for every due window), when no episode runs.
        Due: its backoff passed, or the healthcheck answers again after failing (this
        agent's own sign that the network is back). A window up again needs none."""
        failures, before = self.hc.failures, self.hc_failures_before
        self.hc_failures_before = failures
        if (not self.recovery or (self.episode is not None and self.episode.phase != "done") or self.pending
                or self.account is None):
            return
        back = before >= 1 and failures == 0
        due = [label for label, r in self.recovery.items() if back or now >= r["at"]]
        if not due:
            return
        mapped, _, _ = self.live()
        for label in list(due):
            if label not in mapped or self.window_state(label, mapped[label])[0] == "up":
                self.recovery.pop(label, None)
                due.remove(label)
        if not due:
            return
        step = min(self.recovery[label]["step"] for label in due)
        for label in due:
            self.recovery.pop(label, None)
            self.state["recoveries"].setdefault(label, []).append(now)
        self.r.log(f"retrying {', '.join(due)}: " + ("the outside check answers again" if back else
                                                    f"retry {step + 1} of {len(self.o.recovery_minutes)}"))
        self.start_episode(self.account, "recovery", now, now, settle_now=True)
        self.episode.recovery_step, self.episode.max_attempts = step, 1

    # --- the regular tick ----------------------------------------------------------
    def settings_key_now(self) -> str:
        self.settings_key = sig.read_settings(self.settings_path).key
        return self.settings_key

    def tick(self, now: float) -> None:
        self.refresh_windows()
        self.read_logs()
        if self.episode is None or self.episode.phase == "done":
            self.repair_journal()
        self.check_key(now)
        self.check_put_backs(now)
        self.check_repaired(now)
        self.check_windows(now)
        self.check_layers(now)
        self.check_signin(now)
        self.check_healthcheck()
        self.write_status(now)
        self.hc.ping([text for key, text in self.problems.items() if key != "healthcheck"])

    def check_put_backs(self, now: float) -> None:
        """The key put back PUT_BACKS_ALERT times within an hour: some tool keeps removing
        it, and the agent rewrites the owner's file each time. Told, and a problem."""
        self.put_backs = [t for t in self.put_backs if now - t < 3600]
        if len(self.put_backs) >= PUT_BACKS_ALERT:
            text = (f"something keeps removing {KEY} from ~/.claude/settings.json: put back "
                    f"{len(self.put_backs)} times in the last hour (a settings sync, an old copy written back?) — "
                    "find the writer; until then every new session may start without Remote Control")
            self.problems["settings-war"] = text
            self.alerts.raise_("settings-war", text, reason="keeps removing")
        elif self.problems.pop("settings-war", None) is not None:
            self.alerts.clear("settings-war", f"{KEY} stayed in ~/.claude/settings.json for the last hour")

    def check_healthcheck(self) -> None:
        """The outside channel itself: HC_FAILS_ALERT failed pings in a row means a wrong
        URL or no route to it; it cannot page about itself, so the Mac says it."""
        if not self.hc.url:
            return
        if self.hc.failures >= HC_FAILS_ALERT:
            text = (f"the outside alert channel does not answer: {self.hc.failures} pings to healthchecks.io "
                    f"({url_host(self.hc.url)}) failed in a row ({self.hc.last_error}); nothing reaches your phone "
                    "until it does — check the ping URL and the network")
            self.problems["healthcheck"] = text
            self.alerts.raise_("healthcheck", text, reason="unreachable")
        elif self.hc.failures == 0 and self.problems.pop("healthcheck", None) is not None:
            self.alerts.clear("healthcheck", "the outside alert channel (healthchecks.io) answers again")

    def check_key(self, now: float) -> None:
        """Every tick: the key the flip needs. True in Claude Code's format: all well.
        Absent: ours to put back (with consent; logged, no alert); without consent a
        problem. False: the owner's choice, told once. Anything else that stops the
        flip (missing, invalid JSON, not Claude Code's format): a problem."""
        s = sig.read_settings(self.settings_path)
        self.settings_key = s.key
        problem = self.settings_problem(s)
        if problem is None and s.key == "true":
            self.state["key_index"] = s.key_index()
            self.key_failures = 0
            for k in ("settings-key", "settings"):
                self.problems.pop(k, None)
            for k in ("settings-key", "settings", "settings-off"):
                self.alerts.clear(k)
            return
        if problem is None:                                   # absent, in Claude Code's format
            self.problems.pop("settings", None)
            for k in ("settings", "settings-off"):
                self.alerts.clear(k)
            if not self.consent() or self.o.dry_run:
                text = (f"{KEY} is missing from ~/.claude/settings.json and there is "
                        + ("no consent to put it back (install_rc_agents.py --allow-settings-edit)"
                           if not self.consent() else "a dry run: it is not put back")
                        + ": new sessions will not start Remote Control and the flip cannot work")
                self.problems["settings-key"] = text
                self.alerts.raise_("settings-key", text)
                return
            if now < self.next_key_try:
                return
            ok, why = self.put_key_back("check")
            if ok:
                self.note_put_back(now)
                self.key_failures = 0
                self.problems.pop("settings-key", None)
                self.alerts.clear("settings-key")
                return
            self.key_failures += 1
            self.next_key_try = now + min(600, 30 * self.key_failures)
            text = (f"{KEY} is missing from ~/.claude/settings.json and could not be put back ({why}): "
                    "new sessions will not start Remote Control and the flip cannot work")
            self.problems["settings-key"] = text
            self.alerts.raise_("settings-key", text)
            return
        key, text = problem
        self.problems.pop("settings-key", None)
        self.alerts.clear("settings-key")
        if key == "settings-off":
            self.problems.pop("settings", None)
            self.alerts.clear("settings")
            self.alerts.raise_(key, text, remind=False)
            return
        self.alerts.clear("settings-off")
        self.problems["settings"] = text
        self.alerts.raise_(key, text)

    def check_windows(self, now: float) -> None:
        mapped, unmapped, others = self.live()
        running = self.episode is not None and self.episode.phase != "done"
        rows = []
        for label, sessions in sorted(mapped.items()):
            w = self.by_label(label)
            state, detail, since = self.window_state(label, sessions)
            ignored = ""
            # A /login failure with no bridge an account change stopped still owed (a
            # window left on a broken login) is ignored; one the switch stopped and
            # the flip could not bring back is down: the switch's doing, alerted.
            if state == "down" and sig.is_login_failure(detail) and not self.owed(label, sessions)[0]:
                ignored = "its last Remote Control failure is /login: close the window or run /login there"
            elif state != "up" and self.idle(sessions, now):
                ignored = f"its sessions have been idle for over {self.o.idle_ignore_hours:g} h"
            rc = "ignored" if ignored else state
            key = f"window:{label}"
            names = ", ".join(s.name or str(s.pid) for s in sessions)
            if rc == "up":
                self.recovery.pop(label, None)
                self.down_since.pop(label, None)
                self.alerts.clear(key, f"Remote Control back in {label} ({names})")
                self.problems.pop(key, None)
            elif rc in ("down", "connecting") or self.unreadable_is_a_problem(label, rc, sessions):
                first = self.down_since.setdefault(label, since if since is not None else now)
                if not running and now - first >= self.o.down_minutes * 60:
                    what = f"stuck at '{detail}', never connected" if rc == "connecting" else detail
                    text = (f"Remote Control {'down' if rc != 'unknown' else 'state unknown'} in {label} "
                            f"({names}): {what}")
                    self.problems[key] = text
                    self.alerts.raise_(key, text, reason=self.reason(state, detail))
            else:                           # ignored, off (the owner's choice), unknown with nothing expected
                self.down_since.pop(label, None)
                self.problems.pop(key, None)
                if rc in ("ignored", "off"):
                    self.alerts.clear(key)
            owner = self.owning_account(sessions[0], now) if sessions else None
            rows.append({"window": label, "rc": rc, "detail": detail, "since": since, "ignored": ignored,
                         "sessions": [{"pid": s.pid, "name": s.name, "cwd": s.cwd, "status": s.status}
                                      for s in sessions],
                         "channels": len(w.channels) if w else 0, "versions": sorted(w.versions) if w else [],
                         "owning_account": owner})
        live_pids = {f"unmapped:{s.pid}" for s in unmapped if not self.idle([s], now)}
        for key in list(self.problems):
            gone = ((key.startswith("window:") and key[len("window:"):] not in mapped)
                    or (key.startswith("unmapped:") and key not in live_pids))
            if gone:
                self.problems.pop(key)
        for key in list(self.state["alerts"]):
            gone = ((key.startswith(("window:", "format:")) and key.split(":", 1)[1] not in mapped)
                    or (key.startswith("unmapped:") and key not in live_pids))
            if gone:                       # the window was closed / the session ended or was found
                self.alerts.clear(key)
                self.down_since.pop(key.split(":", 1)[1], None)
        for label in [x for x in self.unreadable if x not in mapped]:
            del self.unreadable[label]
        self.unmapped_since = {pid: t for pid, t in self.unmapped_since.items() if f"unmapped:{pid}" in live_pids}
        for s in unmapped:
            if self.idle([s], now):
                continue
            first = self.unmapped_since.setdefault(s.pid, now)
            if now - first < self.o.down_minutes * 60:
                continue
            text = (f"cannot find the VS Code window log of session {s.name or s.pid} ({s.cwd}): its Remote "
                    "Control is not watched (a switch still flips for it, but nothing can prove it came back)")
            self.problems[f"unmapped:{s.pid}"] = text
            self.alerts.raise_(f"unmapped:{s.pid}", text)
        self.check_orphans(now)
        self.windows_status = rows
        self.unmapped = [{"pid": s.pid, "name": s.name, "cwd": s.cwd} for s in unmapped]
        self.others = [{"pid": s.pid, "name": s.name, "entrypoint": s.entrypoint, "rc": "unknown"} for s in others]

    def check_orphans(self, now: float) -> None:
        """A window log a live Claude Code process writes that no registered VS Code
        session maps to (self.orphans, from live()): the registry changed under the agent.
        The window is watched and re-armed anyway; the registry is a problem after
        --down-minutes (one alert, /fail) until the window maps again or closes."""
        current = {f"orphan:{label}" for label in self.orphans}
        for key in [k for k in self.problems if k.startswith("orphan:") and k not in current]:
            self.problems.pop(key)
        for key in [k for k in self.state["alerts"] if k.startswith("orphan:") and k not in current]:
            self.alerts.clear(key, f"the window log {key[len('orphan:'):]} maps to a registered session again "
                                   "(or its process ended)")
        self.orphan_since = {label: t for label, t in self.orphan_since.items() if label in self.orphans}
        shape = ""
        for label, pids in sorted(self.orphans.items()):
            first = self.orphan_since.setdefault(label, now)
            if now - first < self.o.down_minutes * 60:
                continue
            shape = shape or sig.registry_shape(self.sessions_dir)
            text = orphan_text(label, pids, shape)
            self.problems[f"orphan:{label}"] = text
            self.alerts.raise_(f"orphan:{label}", text, reason="no registered session")

    def owning_account(self, s: sig.RegSession, now: float) -> Optional[str]:
        """The account owning the conversation's persisted Remote Control session (the
        transcript's last bridge-session row), 8 characters; a label only, re-read at
        most every 5 minutes."""
        if not s.session_id:
            return None
        path = sig.transcript_path(self.projects_dir, s.cwd, s.session_id)
        cached = self.owner_cache.get(str(path))
        if cached is not None and now - cached[0] < 300:
            return cached[1]
        o = sig.transcript_owner(path)
        value = sig.short(o[0]) if o else None
        self.owner_cache[str(path)] = (now, value)
        return value

    def check_layers(self, now: float) -> None:
        agents = read_json(self.gdir / AGENTS_FILE)
        beat = agents.get("rc_watcher_heartbeat") if isinstance(agents, dict) else None
        if not beat:
            self.problems.pop("layer:rc_watcher", None)
            return
        try:
            age = now - Path(beat).stat().st_mtime
        except OSError:
            age = float("inf")
        if age > self.o.stale_seconds:
            text = (f"the terminal watcher (rc_watcher) has not run for "
                    f"{'ever' if age == float('inf') else f'{age / 60:.0f} min'}; terminal sessions are not watched")
            self.problems["layer:rc_watcher"] = text
            self.alerts.raise_("layer:rc_watcher", text, reason="stale")
        else:
            self.problems.pop("layer:rc_watcher", None)
            self.alerts.clear("layer:rc_watcher", "the terminal watcher (rc_watcher) runs again")

    def check_signin(self, now: float) -> None:
        """usage_probe.py's flag of a dead Claude sign-in (its own repair, a cswap round trip,
        did not help or may not run): ONE alert (no reminder) and a problem - the healthcheck fails -
        while the flag exists; cleared when the first probe that works removes it."""
        if not (self.gdir / SIGNIN_FLAG_FILE).exists():
            self.problems.pop("signin", None)
            self.alerts.clear("signin", "the Claude sign-in on this Mac works again (a probe worked)")
            return
        text = signin_text(read_json(self.gdir / SIGNIN_FLAG_FILE))
        self.problems["signin"] = text
        self.alerts.raise_("signin", text, now=now, reason="the sign-in is dead", remind=False)

    def write_status(self, now: float) -> None:
        ep = self.episode
        cur = sig.claude_identity(self.claude_json)[0]
        status = {
            "schema": 1, "updated_at": now, "pid": os.getpid(), "consent": self.consent(), "dry_run": self.o.dry_run,
            "active_account": self.seen_account, "confirmed": self.pending is None and self.identity_agrees,
            "identity_agrees": self.identity_agrees,
            "account_id": sig.short(cur), "settings_key": self.settings_key,
            "journal": (self.gdir / JOURNAL_FILE).exists(),
            "windows": self.windows_status, "unmapped_sessions": self.unmapped, "other_sessions": self.others,
            "unregistered_windows": [{"window": label, "pids": [p for p, _ in pids]}
                                     for label, pids in sorted(self.orphans.items())],
            "retries": [{"window": label, "at": r["at"], "retry": r["step"] + 1}
                        for label, r in sorted(self.recovery.items())],
            "episode": ep.summary() if ep is not None and ep.phase != "done" else None,
            "last_episode": self.last_episode,
            "episodes_last_hour": len([t for t in self.state["episodes"] if now - t < 3600]),
            "healthcheck": {"configured": bool(self.hc.url), "last_ok_at": self.hc.last_ok_at,
                            "last_error": self.hc.last_error, "failures_in_a_row": self.hc.failures},
            "alerts_open": [{"key": k, "text": v.get("text"), "since": v.get("since")}
                            for k, v in sorted(self.state["alerts"].items())],
            "problems": sorted(self.problems.values()),
        }
        try:
            write_private_json(self.gdir / STATUS_FILE, status)
        except OSError as exc:
            self.r.log(f"could not write {STATUS_FILE}: {exc}")
        self.save_state()


# --------------------------------------------------------------------------
# One-shot modes
# --------------------------------------------------------------------------

def flip_once(opts: Options, reason: str, timeout: float) -> int:
    gdir = guard_dir()
    lock = acquire_lock(gdir / LOCK_FILE)
    if lock is None:
        rid = request_flip(gdir, reason)
        print(f"asked the running rc_reconnect for a flip (request {rid})")
        deadline = _now() + timeout
        while _now() < deadline:
            st = read_json(gdir / STATUS_FILE) or {}
            last = st.get("last_episode") or {}
            if last.get("request_id") == rid and last.get("phase") == "done":
                return _report_outcome(last)
            time.sleep(0.2)
        print(f"no answer to flip request {rid} within {timeout:g} s", file=sys.stderr)
        return 1
    reporter = Reporter(notify=opts.notify, log_path=gdir / LOG_FILE)
    d = Daemon(opts, reporter)
    code = d.start()
    if code is not None:
        return code
    d.start_episode(d.account or d.seen_account, f"request: {reason}", _now(), _now(), request_id="inline")
    deadline = _now() + timeout
    while d.episode.phase != "done" and _now() < deadline:
        d.read_logs()
        d.step(_now())
        time.sleep(opts.poll)
    d.write_status(_now())
    return _report_outcome(d.episode.summary())


def ping_healthcheck(url: str) -> int:
    """One success ping (GET <url>) with this python: the installer's proof that the
    agent will reach the outside check (TLS included). Writes nothing."""
    ok, error = ping_once(url)
    print(f"healthcheck ping to {url_host(url)}: " + ("answered" if ok else f"FAILED ({error})"))
    return 0 if ok else 1


def _report_outcome(ep: dict) -> int:
    print(f"flip outcome: {ep.get('outcome')}" + (f" ({ep.get('reason')})" if ep.get("reason") else ""))
    for w in ep.get("windows", []):
        print(f"  {w['window']}: {'back' if w['proven'] else 'not back'} {w.get('why', '')}".rstrip())
    return 0 if ep.get("outcome") in ("reconnected", "flipped") else 1


def self_test(opts: Options) -> int:
    """Read-only: what a flip would do now. Writes nothing, not even a log line.
    ~/.claude.json disagreeing with cswap is a note, not a problem (Daemon.check_identity)."""
    gdir = guard_dir()
    cfg = load_config()
    problems: List[str] = []
    out: List[str] = []
    acct = cswap_accounts.active_account(cfg)
    ids = cswap_accounts.account_ids(cfg, acct) if acct else None
    cur = sig.claude_identity(opts.home / ".claude.json")
    agrees = bool(ids and cur[0] == ids[0])
    out.append(f"cswap active account: {acct or 'unreadable'}; ~/.claude.json account {sig.short(cur[0]) or '-'}"
               f" ({'agrees' if agrees else 'does NOT agree'})")
    if acct is None:
        problems.append("cswap's active account cannot be read")
    elif not agrees:
        out.append("note: the agent acts on cswap's account; ~/.claude.json is a cross-check (a Claude Code "
                   "process may have written an old copy back). It is a problem only when the CLIs log an account "
                   "change cswap did not make: the running agent says so in rc_status.json")
    s = sig.read_settings(opts.home / ".claude" / "settings.json")
    out.append(f"~/.claude/settings.json: {KEY} {s.key}, Claude Code's own format: {'yes' if s.style else 'no'}")
    if s.key != "true" or s.style is None:
        problems.append(f"settings.json: {KEY} {s.key}" + ("" if s.style else ", not in Claude Code's format"))
    consent = consent_given(gdir)
    out.append(f"consent ({gdir / CONSENT_FILE}): {'yes' if consent else 'no'}")
    blocker = sig.managed_settings_block(opts.managed_settings)
    if blocker:
        problems.append(blocker)
    logs = []
    for path in sig.window_logs(opts.vscode_logs, opts.log_max_age_days):
        w = sig.WindowLog(path)
        w.load()
        logs.append(w)
    sessions_dir = opts.home / ".claude" / "sessions"
    sessions = [x for x in sig.registry_sessions(sessions_dir) if x.kind in ("interactive", "")]
    mapped, unmapped = sig.session_index(sessions, logs)
    claimed = {x.pid for ss in mapped.values() for x in ss}
    for w in logs:
        pids = sig.orphan_pids(w, claimed) if w.label not in mapped else []
        if pids:
            text = orphan_text(w.label, pids, sig.registry_shape(sessions_dir))
            out.append(f"window {w.label}: {text}")
            problems.append(text)
    down = []
    for label, ss in sorted(mapped.items()):
        w = next(x for x in logs if x.label == label)
        state, detail, _ = sig.window_state(w.events, live=len(ss))
        needed, _ = sig.down_bridges(w.events, live=len(ss))
        opt = [o for o in (sig.project_opt_out(x.cwd) for x in ss) if o]
        out.append(f"window {label}: Remote Control {state}{(' — ' + detail) if detail else ''}; sessions "
                   + ", ".join(f"{x.name or x.pid} ({x.status})" for x in ss)
                   + (f"; stopped by an account change: {needed}" if needed else ""))
        if state != "up":
            down.append(label)
        problems += [f"project setting turns Remote Control off: {o}" for o in opt]
    for x in unmapped:
        out.append(f"session {x.name or x.pid} ({x.cwd}): no window log found")
    if not mapped:
        out.append("no live VS Code session")
    if problems:
        verdict = "not be written: " + "; ".join(problems)
    elif not consent:
        verdict = "not be written: no consent file (install_rc_agents.py --allow-settings-edit)"
    else:
        verdict = (f"turn Remote Control on in {', '.join(down)} (and in every other disconnected or error channel)"
                   if down else "change nothing visible: no window is down (every channel is connected)")
    out.append(f"a flip now would {verdict}")
    print("\n".join(out))
    if problems:
        print("self-test: problems: " + "; ".join(problems))
        return 1
    print("self-test: ok")
    return 0


# --------------------------------------------------------------------------

def _minutes_list(text: str) -> Tuple[float, ...]:
    try:
        values = tuple(float(x) for x in text.split(",") if x.strip())
    except ValueError:
        raise argparse.ArgumentTypeError(f"not a comma list of minutes: {text!r}")
    if any(v <= 0 for v in values):
        raise argparse.ArgumentTypeError("every delay must be above 0")
    return values


def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Bring Remote Control back after every cswap account switch "
                                            "(VS Code sessions, by a settings flip).")
    p.add_argument("--home", default=str(Path.home()), help="the home dir whose ~/.claude and ~/.claude.json to use")
    p.add_argument("--vscode-logs", default=None, help="VS Code's logs dir (default ~/Library/Application "
                                                       "Support/Code/logs)")
    p.add_argument("--managed-settings", default=MANAGED_SETTINGS)
    p.add_argument("--poll", type=float, default=2.0, help="seconds between reads of cswap and the window logs")
    p.add_argument("--tick", type=float, default=30.0, help="seconds between status checks and healthcheck pings")
    p.add_argument("--settle-seconds", type=float, default=35.0)
    p.add_argument("--failed-wait", type=float, default=15.0)
    p.add_argument("--flip-gap", type=float, default=3.0,
                   help="seconds between removing and re-adding the key (doubled on the second attempt)")
    p.add_argument("--verify-delay", type=float, default=2.0)
    p.add_argument("--confirm-seconds", type=float, default=45.0)
    p.add_argument("--retry-gap", type=float, default=30.0)
    p.add_argument("--max-attempts", type=int, default=2)
    p.add_argument("--max-episodes-per-hour", type=int, default=12)
    p.add_argument("--confirm-account-seconds", type=float, default=10.0)
    p.add_argument("--down-minutes", type=float, default=5.0)
    p.add_argument("--reminder-hours", type=float, default=24.0)
    p.add_argument("--idle-ignore-hours", type=float, default=24.0)
    p.add_argument("--cswap-alert-minutes", type=float, default=5.0)
    p.add_argument("--stale-seconds", type=float, default=180.0)
    p.add_argument("--log-max-age-days", type=float, default=14.0)
    p.add_argument("--recovery-minutes", type=_minutes_list, default=(5.0, 15.0, 60.0),
                   help="after a reconnect failed on something a later flip can fix (the network): one more flip "
                        "after each of these delays (comma list; default 5,15,60), without waiting for a switch")
    p.add_argument("--recovery-per-day", type=int, default=3, help="at most this many such retries a day per window")
    p.add_argument("--healthcheck-url", default="")
    p.add_argument("--no-notify", action="store_true", help="no macOS notifications (log only)")
    p.add_argument("--notify-success", action="store_true", help="a notification after every reconnect")
    p.add_argument("--dry-run", action="store_true", help="never write settings.json")
    p.add_argument("--no-catch-up", action="store_true",
                   help="do not act on windows found down at start or missed switches")
    p.add_argument("--flip-once", action="store_true", help="one flip now, then exit")
    p.add_argument("--reason", default="manual", help="why (with --flip-once)")
    p.add_argument("--self-test", action="store_true", help="read-only: what a flip would do now")
    p.add_argument("--ping-healthcheck", metavar="URL", default="",
                   help="one success ping to URL with this python, then exit 0 (answered) / 1")
    p.add_argument("--guard-dir", default="", help="a guard dir other than ~/.claude/usage-guard (--flip-once "
                                                   "and --self-test refuse one merely inherited from the shell)")
    p.add_argument("--cswap-dir", default="", help="a cswap dir other than the configured one (likewise)")
    return p.parse_args(argv)


def options(a: argparse.Namespace) -> Options:
    home = Path(a.home).expanduser()
    logs = Path(a.vscode_logs).expanduser() if a.vscode_logs else home / "Library" / "Application Support" / "Code" / "logs"
    return Options(home=home, vscode_logs=logs, managed_settings=Path(a.managed_settings), poll=a.poll, tick=a.tick,
                   settle=a.settle_seconds, failed_wait=a.failed_wait, flip_gap=a.flip_gap,
                   verify_delay=a.verify_delay, confirm=a.confirm_seconds, retry_gap=a.retry_gap,
                   max_attempts=a.max_attempts, max_per_hour=a.max_episodes_per_hour,
                   confirm_account=a.confirm_account_seconds, down_minutes=a.down_minutes,
                   reminder_hours=a.reminder_hours, idle_ignore_hours=a.idle_ignore_hours,
                   cswap_alert_minutes=a.cswap_alert_minutes, stale_seconds=a.stale_seconds,
                   log_max_age_days=a.log_max_age_days, healthcheck_url=a.healthcheck_url,
                   notify=not a.no_notify, notify_success=a.notify_success, dry_run=a.dry_run,
                   catch_up=not a.no_catch_up, recovery_minutes=tuple(a.recovery_minutes),
                   recovery_per_day=a.recovery_per_day)


def main(argv: Optional[List[str]] = None) -> int:
    a = parse_args(argv)
    if a.ping_healthcheck:
        return ping_healthcheck(a.ping_healthcheck)
    if a.flip_once or a.self_test:
        # The modes a person runs by hand: a dir a test or drill left in the shell would give
        # them its consent, cswap view and log while they act on --home (the agent itself is
        # run by launchd, whose plist names a non-default dir in its environment).
        refused = inherited_dirs(a.guard_dir, a.cswap_dir, "--flip-once would take its consent, cswap view and "
                                 "log from it and flip --home; --self-test would report on it")
        if refused:
            print("rc_reconnect: refusing: " + "; ".join(refused), file=sys.stderr)
            return 2
    name_dirs(a.guard_dir, a.cswap_dir)
    opts = options(a)
    if a.self_test:
        return self_test(opts)
    if a.flip_once:
        budget = opts.flip_gap * 3 + opts.verify_delay * 4 + (opts.confirm + opts.retry_gap) * opts.max_attempts + 30
        return flip_once(opts, a.reason, budget)
    gdir = guard_dir()
    lock = acquire_lock(gdir / LOCK_FILE)
    if lock is None:
        print(f"rc_reconnect: another instance holds {gdir / LOCK_FILE}; not starting a second one", file=sys.stderr)
        return 2
    reporter = Reporter(notify=opts.notify, log_path=gdir / LOG_FILE)
    daemon = Daemon(opts, reporter)

    def stop(signum, frame):
        daemon.stopping = True
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    return daemon.run()


if __name__ == "__main__":
    sys.exit(main())
