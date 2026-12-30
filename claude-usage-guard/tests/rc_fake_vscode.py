#!/usr/bin/env python3
"""A stand-in for ONE VS Code window's Claude Code extension host, for the
rc_reconnect / rc_drill tests.

It writes the window's log ("<logs>/<launch>/window<N>/exthost/
Anthropic.claude-code/Claude VSCode.log") in the real formats, read from the
2.1.282-2.1.296 extension and its logs on 2026-10-10:

  extension lines   2026-10-10 18:42:51.584 [info] The signed-in account changed ...
  CLI lines         2026-10-10 18:42:52.610 [info] From claude: 2026-10-10T16:42:52.610Z [DEBUG] [remote-bridge] ...
  CLI continuation  2026-10-10T19:39:22.369Z [DEBUG] [bridge:repl] Reattaching to persisted bridge session ...

The local prefix is the time "where the Mac was" when the line was written;
--prefix-offset-hours shifts it (as a time-zone change does), the inner UTC
stamp of CLI lines never moves.

It models what the extension does (extension.js, 2.1.296):
- it watches <home>/.claude/settings.json (200 ms debounce). The first read
  only records remoteControlAtStartup ("unread" -> known). A removed key sets
  known to undefined and toggles nothing. A boolean that differs from known
  is applied to every channel: true turns Remote Control on for each channel
  whose state is disconnected or error, false turns it off for the others;
  an unparsable file is ignored. Every key change it sees is appended to
  <state>/flips.log ("removed" / "applied True|False"), whether or not it
  reacts (--ignore-flip models an extension that no longer reacts);
- it watches <home>/.claude.json: when oauthAccount.accountUuid changes it
  logs the account change and a config-probe spawn, and every connected
  channel's CLI logs "[remote-bridge] Signed-in account changed under <cse>
  (owner_changed) — stopping" and "State change: failed — signed-in
  claude.ai account or organization changed ...";
- turning a channel on logs, like the CLI: on the account that owns the
  channel's persisted bridge, "Reattaching to persisted bridge session ...
  (fresh-mint fallback, restored_owner_match)" then ready / connected (and a
  bridge-session row in the transcript); on any other account "Created
  session", ready, "Reattach was vetoed on owner identity ... not persisted",
  connected (no transcript row). Each turn-on is appended to
  <state>/toggles.log as "<channel> on".

Like the CLI, every registered session process writes its files through
temp files named after its pid ("Writing to temp file: <path>.tmp.<pid>.<12
random hex characters>", as 2.1.282-2.1.296 name them; once at start-up
here), and logs "Detected change to <settings.json>" when
that file changes. --no-launch-lines leaves out the launch and spawn lines of
start-up (a busy window's log rotates them out within a day);
--webview-session-state logs the webview's session-state message the way
2.1.292+ log it (every string blanked to "<string>"); --no-tmp-lines leaves
out the temp-file lines; --registry-cwd puts another working directory in the
session registry (a session no line of this log names); --new-stop-wording
words the CLI's stop lines in a way the reader does not know (a CLI update).

--quiet-bridge models the CLI of 2.1.347 (read from its log on 2026-12-17): none
of its "[bridge:sdk] State change: ...", "[remote-bridge] ..." and "Detected change
to <settings.json>" lines reach the window log any more (all DEBUG lines); what is
left is its WARN lines ("The
login changed since this bridge was enabled", "Reattach was vetoed on owner
identity"). Each session's registry file names its live bridge instead:
"bridgeSessionId" is "session_<id>" while Remote Control is on and null while it
is off (null ~2 s after an account switch). --registry-bridge writes that field
and keeps the log lines (a version that has both). The n-th channel is the n-th
registered session (give --registry-extra one less than the channels).

Failure models: --fail-with TEXT (the CLI fails, the extension logs "Remote
Control could not be turned on for channel ... : Error: TEXT"),
--fail-channel ID=TEXT (the same, for one channel only),
--layers-error TEXT ("Could not read channel X's settings layers ..."),
--rebind-old (after connecting, the bridge is stopped once more by the
account change, as a bridge built on the old login would be),
--drop-after-connect TEXT (a channel's first reconnect fails with TEXT
0.2 s after it connected), --no-decision-line (connected with no reattach
decision line), --failed-delay (the failed line lags owner_changed),
--race-writer DELAY (a Claude Code process that read settings.json while the
key was removed writes its copy back DELAY s later), --refresh-after-flip
DELAY (DELAY s after a flip to true, every connected channel's bridge does a
proactive transport refresh, as seen on 2026-10-12: "[remote-bridge]
Transport rebuilt (proactive refresh)" then a bare "State change: connected",
no reattach decision).

Control files in --state-dir: click-on-<channel> (the owner clicks the
toggle in the webview), click-off-<channel> (the owner turns Remote Control
off with it: a webview request, no CLI line), close-tab-<channel> (the owner
closes that Claude tab: the channel, one --registry-extra process and its
registry entry go away), drop-<channel> (the bridge fails: connection lost),
fail-<channel> (the bridge fails with the file's text), keep-login (a later
change of ~/.claude.json's account is another process writing an old copy
back, not a new login: no account change is logged), prompt (a webview
message carrying prompt text that must never be copied), permission-line (a
CLI debug line quoting a command that contains Remote Control words), exit.

--registry writes <home>/.claude/sessions/<pid>.json for this process, as a
VS Code session does; --registry-extra N registers N more live sessions (one
child process each, same working directory): a window with several Claude
tabs. It exits by itself after --max-seconds, and on SIGTERM.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import signal
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

KEY = "remoteControlAtStartup"
ACCOUNT_CHANGED_DETAIL = ("signed-in claude.ai account or organization changed on this machine — run "
                          "/remote-control to start a session for the current account, or /login to switch "
                          "back, then /remote-control")
BIN = "/Users/someone/.vscode/extensions/anthropic.claude-code-2.1.296-darwin-arm64/resources/native-binary/claude"
# Another tab's CLI process (--registry-extra): lives until the fake exits or its
# deadline passes; its argv carries the fake's state dir, so a leaked one is visible.
TAB_CHILD = ("import os, sys, time\n"
             "parent, end = os.getppid(), time.time() + float(sys.argv[1])\n"
             "while time.time() < end and os.getppid() == parent:\n"
             "    time.sleep(0.2)\n")


def _iso(t: float) -> str:
    return datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


class Log:
    def __init__(self, path: Path, offset_hours: float, rotate_bytes: int, quiet_bridge: bool = False):
        self.path = path
        self.quiet_bridge = quiet_bridge
        self.offset = offset_hours * 3600
        self.rotate_bytes = rotate_bytes
        path.parent.mkdir(parents=True, exist_ok=True)

    def _prefix(self, t: float) -> str:
        return datetime.fromtimestamp(t + self.offset).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]

    def _write(self, line: str) -> None:
        with open(self.path, "a", encoding="utf-8") as f:
            f.write(line + "\n")
        if self.rotate_bytes and self.path.stat().st_size >= self.rotate_bytes:
            self._rotate()

    def _rotate(self) -> None:
        stem = self.path.name[:-len(".log")]
        n = 1
        while (self.path.parent / f"{stem}.{n}.log").exists():
            n += 1
        for k in range(n - 1, 0, -1):
            os.replace(self.path.parent / f"{stem}.{k}.log", self.path.parent / f"{stem}.{k + 1}.log")
        os.replace(self.path, self.path.parent / f"{stem}.1.log")

    def ext(self, msg: str, level: str = "info") -> None:
        self._write(f"{self._prefix(time.time())} [{level}] {msg}")

    def cli(self, msg: str, level: str = "DEBUG", bare: bool = False) -> None:
        if self.quiet_bridge and level == "DEBUG" and msg.startswith(
                ("[bridge:", "[remote-bridge]", "Detected change to ")):
            return                    # 2.1.347 no longer writes these to the window log
        t = time.time()
        inner = f"{_iso(t)} [{level}] {msg}"
        self._write(inner if bare else f"{self._prefix(t)} [info] From claude: {inner}")


class Channel:
    def __init__(self, cid: str, status: str, owner: str, n: int):
        self.id = cid
        self.status = status          # connected | disconnected | error | connecting
        self.owner = owner            # account uuid owning the persisted bridge
        self.cse = f"cse_01Fake{n}{cid[:6]}Aa"
        self.live_id = self.cse       # the bridge it is connected on (a fresh one after a veto)
        self.rebound = False
        self.dropped = False


def _read_json(path: Path):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return None


def _sig(path: Path):
    try:
        st = path.stat()
    except OSError:
        return None
    return (st.st_ino, st.st_mtime_ns, st.st_size)


class Fake:
    def __init__(self, a: argparse.Namespace):
        self.a = a
        self.home = Path(a.home)
        self.settings = self.home / ".claude" / "settings.json"
        self.claude_json = self.home / ".claude.json"
        self.state = Path(a.state_dir)
        self.state.mkdir(parents=True, exist_ok=True)
        self.log = Log(Path(a.log), a.prefix_offset_hours, a.rotate_bytes, a.quiet_bridge)
        self.account = self.identity()[0]
        self.channels = []
        for n, spec in enumerate(a.channel):
            cid, status = spec.split(":")[:2]
            owner = spec.split(":")[2] if spec.count(":") >= 2 else (self.account or "")
            self.channels.append(Channel(cid, status, owner, n))
        self.known = "unread"
        self.settings_sig = _sig(self.settings)
        self.settings_due = time.time() + a.debounce      # the first read happens at start-up
        self.timers = []                                   # (due, fn)
        self.race_armed = a.race_writer > 0
        self.registry = None
        self.registry_files = []
        self.registered_pids = []
        self.children = []
        self.fail_channel = dict(spec.split("=", 1) for spec in a.fail_channel)
        self.seq = 40000
        self.keep_login = False

    # --- files ---------------------------------------------------------------
    def identity(self):
        oa = (_read_json(self.claude_json) or {}).get("oauthAccount") or {}
        return oa.get("accountUuid"), oa.get("organizationUuid")

    def note(self, name: str, text: str) -> None:
        with open(self.state / name, "a") as f:
            f.write(text + "\n")

    def write_registry(self) -> None:
        d = self.home / ".claude" / "sessions"
        d.mkdir(parents=True, exist_ok=True)
        now_ms = int(time.time() * 1000)
        since = now_ms - int(self.a.registry_idle_hours * 3600 * 1000)

        def register(pid: int, session_id: str, name: str) -> None:
            path = d / f"{pid}.json"
            self.registered_pids.append(pid)
            path.write_text(json.dumps({
                "pid": pid, "sessionId": session_id, "cwd": self.a.registry_cwd or self.a.cwd, "kind": "interactive",
                "entrypoint": "claude-vscode", "version": self.a.version, "name": name,
                "status": self.a.registry_status, "startedAt": now_ms, "updatedAt": since,
                "statusUpdatedAt": since, **({"bridgeSessionId": None} if self.names_bridge else {})}))
            self.registry_files.append(path)
        register(os.getpid(), self.a.session_id, "fake-session")
        self.registry = self.registry_files[0]
        for k in range(self.a.registry_extra):
            child = subprocess.Popen([sys.executable, "-c", TAB_CHILD, str(self.a.max_seconds), str(self.state)])
            self.children.append(child)
            register(child.pid, "%08x-0000-4000-8000-%012x" % (child.pid, k + 1), f"fake-tab-{k + 1}")

    @property
    def names_bridge(self) -> bool:
        return self.a.quiet_bridge or self.a.registry_bridge

    def sync_registry(self) -> None:
        """Each session's file names its live bridge, or null (2.1.347)."""
        if not self.names_bridge:
            return
        for ch, path in zip(self.channels, self.registry_files):
            value = "session_" + ch.live_id[len("cse_"):] if ch.status == "connected" else None
            doc = _read_json(path)
            if isinstance(doc, dict) and doc.get("bridgeSessionId") != value:
                tmp = path.with_suffix(".tmp")
                tmp.write_text(json.dumps(dict(doc, bridgeSessionId=value)))
                os.replace(tmp, path)

    def transcript_row(self, ch: Channel) -> None:
        if not self.a.session_id:
            return
        acc, org = self.identity()
        slug = re.sub(r"[^A-Za-z0-9]", "-", self.a.cwd)
        path = self.home / ".claude" / "projects" / slug / f"{self.a.session_id}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        self.seq += 1
        with open(path, "a") as f:
            f.write(json.dumps({"type": "bridge-session", "sessionId": self.a.session_id,
                                "bridgeSessionId": ch.cse, "lastSequenceNum": self.seq,
                                "ownerAccountUuid": acc, "ownerOrganizationUuid": org,
                                "noHistoryBackfill": False}) + "\n")

    # --- start-up --------------------------------------------------------------
    def start(self) -> None:
        if self.a.registry:
            self.write_registry()
        for n, ch in enumerate(self.channels if not self.a.no_launch_lines else []):
            self.log.ext(f"Launching Claude on channel: {ch.id}")
            resume = self.a.session_id if (n == 0 and self.a.session_id and self.a.spawn_resume) else "undefined"
            self.log.ext(f"Spawning Claude with SDK query function - cwd: {self.a.cwd}, permission mode: default, "
                         f"version: {self.a.version}, {BIN}, resume: {resume}")
        if self.a.webview_session_state:
            self.log.ext('Received message from webview: {"type":"request","requestId":"svvm52boi3a","request":'
                         '{"type":"update_session_state","sessionId":"<string>","state":"<string>",'
                         '"title":"<string>","idConfirmed":true}}')
        for n, pid in enumerate(self.registered_pids or [os.getpid()]):
            if not self.a.no_tmp_lines:
                suffix = "c" + secrets.token_hex(6)[1:]      # 12 hex characters, never all digits
                self.log.cli(f"Writing to temp file: {self.claude_json}.tmp.{pid}.{suffix}")
        for ch in self.channels:
            if ch.status == "connected":
                self.log.cli(f"[remote-bridge] Created session {ch.cse}")
                self.log.cli("[bridge:sdk] State change: ready")
                self.log.cli("[bridge:sdk] State change: connected")
                if ch.owner == self.account:
                    self.transcript_row(ch)
        if self.a.history_failed_account:
            for ch in self.channels:
                self.log.cli(f"[remote-bridge] Signed-in account changed under {ch.cse} (owner_changed) — stopping")
                self.log.cli(f"[bridge:sdk] State change: failed — {ACCOUNT_CHANGED_DETAIL}")
                ch.status = "disconnected"
        if self.a.history_failed_login:
            for ch in self.channels:
                self.log.cli("[bridge:sdk] State change: failed — /login")
                self.log.ext("Remote Control auto-enable failed: Error: /login", "error")
                ch.status = "error"

    # --- behaviour -------------------------------------------------------------
    def later(self, delay: float, fn) -> None:
        self.timers.append((time.time() + delay, fn))

    def run_timers(self) -> None:
        now = time.time()
        due = [t for t in self.timers if t[0] <= now]
        self.timers = [t for t in self.timers if t[0] > now]
        for _, fn in sorted(due, key=lambda t: t[0]):
            fn()

    def on_account_change(self) -> None:
        self.log.ext("The signed-in account changed outside this window (another account signed in); "
                     "refreshing every webview")
        self.log.ext("Loading config cache by launching Claude (no channel)...")
        self.log.ext(f"Spawning Claude with SDK query function - cwd: {self.a.cwd}, permission mode: default, "
                     f"version: {self.a.version}, {BIN}, resume: undefined")
        self.later(0.1, self.stop_bridges)

    def stop_bridges(self) -> None:
        for ch in self.channels:
            if ch.status != "connected":
                continue
            if self.a.quiet_bridge:
                self.log.cli("[bridge:sdk] The login changed since this bridge was enabled — its transcript record is "
                             "left as last written", level="WARN")
            if self.a.new_stop_wording:
                self.log.cli(f"[remote-bridge] Account changed under {ch.cse}; stopping the bridge")
            else:
                self.log.cli(f"[remote-bridge] Signed-in account changed under {ch.cse} (owner_changed) — stopping")
            self.later(self.a.failed_delay, lambda ch=ch: self.fail_line(ch))

    def fail_line(self, ch: Channel) -> None:
        if self.a.new_stop_wording:
            self.log.cli(f"[bridge:sdk] Bridge state -> failed: {ACCOUNT_CHANGED_DETAIL}")
        else:
            self.log.cli(f"[bridge:sdk] State change: failed — {ACCOUNT_CHANGED_DETAIL}")
        ch.status = "disconnected"

    def sync_settings(self) -> None:
        first = not (self.state / "ready").exists()
        if first:
            self.note("ready", "settings.json read once")
        doc = _read_json(self.settings)
        if not isinstance(doc, dict):
            return
        value = doc.get(KEY) if isinstance(doc.get(KEY), bool) else None
        if self.known == "unread":
            self.known = value
            return
        if value is None:
            if isinstance(self.known, bool):
                self.note("flips.log", "removed")
                if self.race_armed:
                    self.race_armed = False
                    snapshot = dict(doc)
                    self.later(self.a.race_writer, lambda: self.race_write(snapshot))
            self.known = None
            return
        if value == self.known:
            return
        self.known = value
        self.note("flips.log", f"applied {value}")
        if value and self.a.refresh_after_flip > 0:
            self.later(self.a.refresh_after_flip, self.refresh_connected)
        if not self.a.ignore_flip:
            self.apply(value)

    def refresh_connected(self) -> None:
        for ch in self.channels:
            if ch.status == "connected":
                self.log.cli("[remote-bridge] Transport rebuilt (proactive refresh)")
                self.log.cli("[bridge:sdk] State change: connected")

    def race_write(self, snapshot: dict) -> None:
        snapshot["raceWriterStamp"] = 1
        tmp = self.settings.with_name(f"settings.json.tmp.{os.getpid()}")
        tmp.write_text(json.dumps(snapshot, indent=2) + "\n")
        os.replace(tmp, self.settings)
        self.note("race.log", "wrote a copy read while the key was removed")

    def apply(self, value: bool) -> None:
        for ch in self.channels:
            if value and ch.status in ("disconnected", "error"):
                if self.a.layers_error:
                    self.log.ext(f"Could not read channel {ch.id}'s settings layers after the remoteControlAtStartup "
                                 f"setting changed: {self.a.layers_error}", "error")
                    continue
                self.note("toggles.log", f"{ch.id} on")
                ch.status = "connecting"
                self.later(self.a.connect_delay, lambda ch=ch: self.connect(ch, via_flip=True))
            elif not value and ch.status != "disconnected":
                self.note("toggles.log", f"{ch.id} off")
                ch.status = "disconnected"

    def connect(self, ch: Channel, via_flip: bool) -> None:
        fail = self.fail_channel.get(ch.id) or self.a.fail_with
        if fail:
            self.log.cli(f"[bridge:sdk] State change: failed — {fail}")
            if via_flip:
                self.log.ext(f"Remote Control could not be turned on for channel {ch.id} after the "
                             f"remoteControlAtStartup setting changed: Error: {fail}", "error")
            ch.status = "error"
            return
        account = self.identity()[0]
        if ch.owner == account:
            self.log.cli("[remote-bridge] Torn down (archive=skipped_owner_changed)", bare=True)
            if not self.a.no_decision_line:
                self.log.cli(f"[bridge:repl] Reattaching to persisted bridge session {ch.cse} at seq {self.seq} "
                             "(fresh-mint fallback, restored_owner_match)", bare=True)
            self.log.cli(f"[remote-bridge] Reattaching to session {ch.cse}")
            self.log.cli("[bridge:sdk] State change: ready")
            self.log.cli("[bridge:sdk] State change: connected")
            self.transcript_row(ch)
            ch.live_id = ch.cse
        else:
            ch.live_id = f"cse_01Fresh{secrets.token_hex(4)}"
            self.log.cli(f"[remote-bridge] Created session {ch.live_id}")
            self.log.cli("[bridge:sdk] State change: ready")
            if not self.a.no_decision_line:
                self.log.cli("[bridge:sdk] Reattach was vetoed on owner identity — the transcript record is left in "
                             "place; this bridge is not persisted", level="WARN")
            self.log.cli("[bridge:sdk] State change: connected")
        ch.status = "connected"
        if self.a.rebind_old and not ch.rebound:
            ch.rebound = True
            self.later(self.a.rebind_delay, self.stop_bridges)
        if self.a.drop_after_connect and not ch.dropped:
            ch.dropped = True
            self.later(0.2, lambda ch=ch: self.drop(ch, self.a.drop_after_connect))

    def drop(self, ch: Channel, text: str) -> None:
        """The bridge fails for a reason other than the account change."""
        self.log.cli(f"[bridge:sdk] State change: failed — {text}")
        ch.status = "error"

    def controls(self) -> bool:
        for path in sorted(self.state.iterdir()):
            name = path.name
            if name == "exit":
                return False
            if name.startswith("click-on-"):
                path.unlink()
                cid = name[len("click-on-"):]
                for ch in self.channels:
                    if ch.id == cid:
                        self.log.ext('Received message from webview: {"type":"request","channelId":"%s",'
                                     '"requestId":"r%d","request":{"type":"toggle_remote_control","enable":true}}'
                                     % (cid, int(time.time())))
                        ch.status = "connecting"
                        self.later(self.a.connect_delay, lambda ch=ch: self.connect(ch, via_flip=False))
            elif name.startswith("click-off-"):
                # The owner turns Remote Control off: the extension logs the request and
                # the CLI logs no state line for it (seen on 2026-09-08).
                path.unlink()
                cid = name[len("click-off-"):]
                for ch in self.channels:
                    if ch.id == cid:
                        self.log.ext('Received message from webview: {"type":"request","channelId":"%s",'
                                     '"requestId":"r%d","request":{"type":"toggle_remote_control","enable":false}}'
                                     % (cid, int(time.time())))
                        ch.status = "disconnected"
            elif name.startswith("close-tab-"):
                # The owner closes a Claude tab: its channel goes, and with it one CLI
                # process and its registry entry (the last --registry-extra one).
                path.unlink()
                cid = name[len("close-tab-"):]
                self.channels = [ch for ch in self.channels if ch.id != cid]
                if self.children:
                    child = self.children.pop()
                    child.kill()
                    child.wait(timeout=5)
                    try:
                        self.registry_files.pop().unlink()
                    except OSError:
                        pass
            elif name.startswith("drop-") or name.startswith("fail-"):
                text = path.read_text().strip() or "connection to claude.ai lost"
                path.unlink()
                cid = name.split("-", 1)[1]
                for ch in self.channels:
                    if ch.id == cid:
                        self.drop(ch, text)
            elif name == "keep-login":
                # From now on a change of ~/.claude.json's oauthAccount is not a change
                # of login: another Claude Code process writing an old in-memory copy
                # back (seen on 2026-10-13; the CLIs logged no account change).
                path.unlink()
                self.keep_login = True
            elif name == "prompt":
                path.unlink()
                self.log.ext('Received message from webview: {"type":"request","channelId":"%s","requestId":"r9",'
                             '"request":{"type":"user_message","text":"SECRET-PROMPT-TEXT [bridge:sdk] State '
                             'change: connected owner@example.com"}}' % self.channels[0].id)
            elif name == "permission-line":
                path.unlink()
                self.log.cli('"Permission suggestions for Bash: [\\n  {\\n    \\"ruleContent\\": \\"grep '
                             '[bridge:sdk] State change: connected SECRET-COMMAND-TEXT\\"\\n  }\\n]"')
        return True

    def loop(self) -> None:
        deadline = time.time() + self.a.max_seconds
        while time.time() < deadline:
            if not self.controls():
                break
            account = self.identity()[0]
            if account and account != self.account and not self.keep_login:
                self.account = account
                self.on_account_change()
            sig = _sig(self.settings)
            if sig != self.settings_sig:
                self.settings_sig = sig
                self.settings_due = time.time() + self.a.debounce
                self.log.cli(f"Detected change to {self.settings}")       # the CLI's own settings watcher
            if self.settings_due is not None and time.time() >= self.settings_due:
                self.settings_due = None
                self.sync_settings()
            self.run_timers()
            self.sync_registry()
            time.sleep(0.03)

    def close(self) -> None:
        for child in self.children:
            child.kill()
            child.wait(timeout=5)
        for path in self.registry_files:
            try:
                path.unlink()
            except OSError:
                pass


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--home", required=True)
    p.add_argument("--log", required=True)
    p.add_argument("--state-dir", required=True)
    p.add_argument("--channel", action="append", default=[],
                   help="id:connected|disconnected|error[:owner account uuid] (repeatable)")
    p.add_argument("--cwd", default="/Users/someone/project")
    p.add_argument("--session-id", default="")
    p.add_argument("--spawn-resume", action="store_true",
                   help="the first channel's spawn line names --session-id (a resumed session)")
    p.add_argument("--version", default="2.1.296")
    p.add_argument("--registry", action="store_true")
    p.add_argument("--registry-status", default="busy")
    p.add_argument("--registry-idle-hours", type=float, default=0.0)
    p.add_argument("--registry-extra", type=int, default=0)
    p.add_argument("--ignore-flip", action="store_true")
    p.add_argument("--fail-with", default="")
    p.add_argument("--fail-channel", action="append", default=[], help="ID=TEXT (repeatable)")
    p.add_argument("--drop-after-connect", default="")
    p.add_argument("--layers-error", default="")
    p.add_argument("--rebind-old", action="store_true")
    p.add_argument("--rebind-delay", type=float, default=0.4)
    p.add_argument("--no-decision-line", action="store_true")
    p.add_argument("--connect-delay", type=float, default=0.1)
    p.add_argument("--failed-delay", type=float, default=0.0)
    p.add_argument("--debounce", type=float, default=0.2)
    p.add_argument("--prefix-offset-hours", type=float, default=0.0)
    p.add_argument("--history-failed-account", action="store_true")
    p.add_argument("--history-failed-login", action="store_true")
    p.add_argument("--race-writer", type=float, default=0.0)
    p.add_argument("--refresh-after-flip", type=float, default=0.0)
    p.add_argument("--no-launch-lines", action="store_true")
    p.add_argument("--no-tmp-lines", action="store_true")
    p.add_argument("--webview-session-state", action="store_true")
    p.add_argument("--registry-cwd", default="")
    p.add_argument("--new-stop-wording", action="store_true")
    p.add_argument("--quiet-bridge", action="store_true")
    p.add_argument("--registry-bridge", action="store_true")
    p.add_argument("--rotate-bytes", type=int, default=0)
    p.add_argument("--max-seconds", type=float, default=90.0)
    a = p.parse_args()
    signal.signal(signal.SIGTERM, lambda signum, frame: sys.exit(0))   # run close() on the lab's SIGTERM
    fake = Fake(a)
    try:
        fake.start()
        fake.loop()
    finally:
        fake.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
