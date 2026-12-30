#!/usr/bin/env python3
"""claude-usage-guard: install the Remote Control agents under launchd.

  python3 install_rc_agents.py --install --healthcheck-url URL [--allow-settings-edit] [--with-terminal]
  python3 install_rc_agents.py --install --no-healthcheck [--allow-settings-edit] [--with-terminal]
  python3 install_rc_agents.py --check
  python3 install_rc_agents.py --uninstall
  python3 install_rc_agents.py --consent | --revoke-consent
  add --dry-run to --install to print the plists (and a consent already in
  force) and write/load nothing (refused with every other mode: those would
  act for real).

Agents (~/Library/LaunchAgents, Aqua agents of the logged-in user, so
notifications work), each RunAtLoad + KeepAlive with ThrottleInterval 30
(launchd restarts a crashed agent within 30 s), output in the guard dir:

  com.claude-usage-guard.rc-reconnect  rc_reconnect.py [--healthcheck-url URL]
      the VS Code reconnect daemon (switch detection, the settings flip, the
      proof, the status file, alerts, the healthcheck ping);
  com.claude-usage-guard.rc-watcher    rc_watcher.py --socket-name claude --quiet-when-no-panes
      --heartbeat-file <guard>/rc_watcher.heartbeat   (only with --with-terminal)
      the terminal watcher, for Claude sessions run in tmux on the `claude`
      socket (tmux -L claude ...); rc_reconnect alerts when its heartbeat stops.

The outside alert channel must be chosen: --healthcheck-url (a healthchecks.io
ping URL: it pages by e-mail/Telegram on /fail and when pings stop, so a dead
agent cannot stay silent) or --no-healthcheck (macOS notifications only). The
URL is pinged once at install with the agent's own python (`rc_reconnect.py
--ping-healthcheck`): a URL that does not answer is refused, and the first
ping takes the check out of healthchecks.io's "new" state (a check that was
never pinged never pages).

The agents use the default guard dir (~/.claude/usage-guard) and cswap dir.
A CLAUDE_USAGE_GUARD_DIR or CLAUDE_USAGE_GUARD_CSWAP_DIR set in the
installer's shell (a test or drill left it) is refused in every mode unless
named again with --guard-dir / --cswap-dir: --install would write it into
the plist (the agent would watch that dir for ever), and --consent,
--revoke-consent and --check would act on it instead of the agent's dir.

--allow-settings-edit records the owner's consent (<guard>/rc_reconnect.consent):
the only thing that lets rc_reconnect write ~/.claude/settings.json (one key).
Without it the agent watches, reports and alerts, and writes nothing there.
The consent survives --uninstall (said there, and by every later --install);
--revoke-consent withdraws it.
This installer never reads or writes ~/.claude/settings.json itself.

--check: each agent loaded and running (launchctl print), rc_reconnect's
heartbeat and status file fresh (< 3 min), the outside check answering
(last success < 3 min), and what the status says: consent, the settings key,
each VS Code window's Remote Control, windows to close or log in again,
sessions it does not watch (terminal sessions), the last episode, open
problems; then rc_reconnect.py's read-only self-test (what a flip would do
now). Exit 0 all well, 1 otherwise.
"""
from __future__ import annotations

import argparse
import json
import os
import plistlib
import subprocess
import sys
import time
from pathlib import Path
from typing import List, Tuple

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from guard_common import GUARD_DIR_ENV, guard_dir  # noqa: E402
from cswap_accounts import CSWAP_DIR_ENV  # noqa: E402
import rc_reconnect  # noqa: E402

LABEL = "com.claude-usage-guard.rc-reconnect"
WATCHER_LABEL = "com.claude-usage-guard.rc-watcher"
LABELS = (LABEL, WATCHER_LABEL)
DEFAULT_PYTHON = "/Library/Developer/CommandLineTools/usr/bin/python3"   # the usage probe's python (3.9)
PATH_ENV = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"              # tmux, osascript
WATCHER_SOCKET = "claude"
WATCHER_HEARTBEAT = "rc_watcher.heartbeat"
STALE_SECONDS = 180
CONSENT_TEXT = (
    "I allow the rc-reconnect agent (claude-usage-guard/rc_reconnect.py) to remove and re-add the one key "
    "\"remoteControlAtStartup\" in ~/.claude/settings.json about 35 seconds after every cswap account switch, "
    "and to put it back as true whenever it goes missing, so that the Claude Code VS Code extension turns "
    "Remote Control on again.\n"
    "The same flip also runs: once more 5, 15 and 60 minutes after a failed reconnect (or as soon as the "
    "network answers again; at most 3 a day per window); when asked by rc_reconnect.py --flip-once or the "
    "drill (rc_drill.py); and once when this consent is given, for a window a switch left down while there "
    "was none. At most 12 of these an hour (each one flip, or two when the first did not bring it back).\n"
    "This turns Remote Control on for every disconnected or error VS Code channel after a switch, "
    "including ones you switched off by hand.\n"
    "Nothing else in the file is changed, and the file is rewritten only while it is in Claude Code's own format.\n"
    "To stop the agent from writing: python3 install_rc_agents.py --revoke-consent (or delete this file).\n")


def launchctl(lc: str, *args: str) -> subprocess.CompletedProcess:
    try:
        return subprocess.run([lc, *args], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return subprocess.CompletedProcess([lc, *args], 99, "", str(exc))


def domain() -> str:
    return f"gui/{os.getuid()}"


def service_state(lc: str, label: str) -> Tuple[bool, bool]:
    """(loaded, running) as launchctl print shows it."""
    out = launchctl(lc, "print", f"{domain()}/{label}")
    return out.returncode == 0, out.returncode == 0 and "state = running" in out.stdout


def inherited_dirs(a: argparse.Namespace) -> List[str]:
    """Dir overrides in the installer's environment that differ from the defaults and
    were not named by a flag: they would end up in the plist."""
    return rc_reconnect.inherited_dirs(a.guard_dir, a.cswap_dir, "--install would make the agent watch it for "
                                       "ever; --consent, --revoke-consent and --check would act on it, not on "
                                       "the agent's")


def agent_env(a: argparse.Namespace) -> dict:
    """PATH, and a guard or cswap dir only when named with --guard-dir / --cswap-dir and
    not the default."""
    guard_default, cswap_default = rc_reconnect.default_dirs()
    env = {"PATH": PATH_ENV}
    for name, given, default in ((GUARD_DIR_ENV, a.guard_dir, guard_default),
                                 (CSWAP_DIR_ENV, a.cswap_dir, cswap_default)):
        if given and Path(given).expanduser() != default:
            env[name] = str(Path(given).expanduser())
    return env


def agent_plist(label: str, args: List[str], out_log: Path, env: dict) -> bytes:
    return plistlib.dumps({
        "Label": label, "ProgramArguments": args, "RunAtLoad": True, "KeepAlive": True, "ThrottleInterval": 30,
        "StandardOutPath": str(out_log), "StandardErrorPath": str(out_log), "EnvironmentVariables": env,
    }, sort_keys=False)


def agents(a: argparse.Namespace, gdir: Path) -> List[Tuple[str, bytes]]:
    env = agent_env(a)
    args = [a.python, str(HERE / "rc_reconnect.py")]
    if a.healthcheck_url:
        args += ["--healthcheck-url", a.healthcheck_url]
    out = [(LABEL, agent_plist(LABEL, args, gdir / "rc_reconnect.out.log", env))]
    if a.with_terminal:
        out.append((WATCHER_LABEL, agent_plist(WATCHER_LABEL, [
            a.python, str(HERE / "rc_watcher.py"), "--socket-name", WATCHER_SOCKET, "--quiet-when-no-panes",
            "--heartbeat-file", str(gdir / WATCHER_HEARTBEAT)], gdir / "rc_watcher.out.log", env)))
    return out


def ping_with_agent_python(a: argparse.Namespace) -> Tuple[bool, str]:
    """One success ping to the healthcheck URL, sent by the python the agent will run
    (its TLS stack included)."""
    try:
        out = subprocess.run([a.python, str(HERE / "rc_reconnect.py"), "--ping-healthcheck", a.healthcheck_url],
                             capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, f"the agent's python ({a.python}) could not run: {exc}"
    return out.returncode == 0, (out.stdout.strip() or out.stderr.strip())[-300:]


def write_consent(gdir: Path) -> Path:
    path = gdir / rc_reconnect.CONSENT_FILE
    stamp = time.strftime("%Y-%m-%d %H:%M:%S %Z")
    rc_reconnect.write_private(path, f"Consent given {stamp} (install_rc_agents.py).\n\n{CONSENT_TEXT}".encode())
    return path


def consent_in_force(gdir: Path) -> str:
    """A consent file from an earlier install (it survives --uninstall): said, so an install
    without --allow-settings-edit is not taken for observe-only."""
    path = gdir / rc_reconnect.CONSENT_FILE
    try:
        first = path.read_text(errors="replace").splitlines()[0]
    except (OSError, IndexError):
        first = ""
    since = first[len("Consent given "):].split(" (")[0] if first.startswith("Consent given ") else "an earlier install"
    return (f"consent in force since {since} ({path}): rc_reconnect re-arms Remote Control by writing "
            "~/.claude/settings.json (one key); --revoke-consent withdraws it")


def install(a: argparse.Namespace, inherited: List[str]) -> int:
    if not a.healthcheck_url and not a.no_healthcheck:
        print("install_rc_agents: choose the outside alert channel: --healthcheck-url <a healthchecks.io ping URL> "
              "(it pages by e-mail/Telegram when Remote Control stays down or the agent stops pinging) or "
              "--no-healthcheck (macOS notifications only)", file=sys.stderr)
        return 2
    if inherited:
        print("install_rc_agents: refusing: " + "; ".join(inherited), file=sys.stderr)
        return 2
    gdir = guard_dir()
    plist_dir = Path(a.plist_dir).expanduser()
    wanted = agents(a, gdir)
    if a.dry_run:
        for label, data in wanted:
            print(f"--- {plist_dir / (label + '.plist')}")
            print(data.decode())
        if (gdir / rc_reconnect.CONSENT_FILE).exists():
            print(consent_in_force(gdir))            # read-only: what the install would run under
        return 0
    if a.healthcheck_url:
        ok, said = ping_with_agent_python(a)
        if not ok:
            print(f"install_rc_agents: refusing: the healthcheck URL does not answer the agent's python: {said} "
                  "(check the URL; nothing was installed)", file=sys.stderr)
            return 2
        print(said)
    plist_dir.mkdir(parents=True, exist_ok=True)
    gdir.mkdir(parents=True, exist_ok=True)
    failed = 0
    for label, data in wanted:
        path = plist_dir / f"{label}.plist"
        loaded, _ = service_state(a.launchctl, label)
        if loaded and path.exists() and path.read_bytes() == data:
            print(f"{label}: unchanged and loaded")
            continue
        rc_reconnect.sig.write_atomic(path, data, 0o644)
        if loaded:
            launchctl(a.launchctl, "bootout", f"{domain()}/{label}")
        done = launchctl(a.launchctl, "bootstrap", domain(), str(path))
        if done.returncode != 0:
            failed += 1
            print(f"{label}: launchctl bootstrap failed: {(done.stderr or done.stdout).strip()}")
        else:
            print(f"{label}: loaded ({path})")
    if not a.with_terminal and (plist_dir / f"{WATCHER_LABEL}.plist").exists():
        remove_agent(a.launchctl, plist_dir, WATCHER_LABEL)
    rc_reconnect.write_private_json(gdir / rc_reconnect.AGENTS_FILE, {
        "installed_at": time.time(), "labels": [label for label, _ in wanted], "plist_dir": str(plist_dir),
        "python": a.python, "healthcheck": bool(a.healthcheck_url), "with_terminal": bool(a.with_terminal),
        "rc_watcher_heartbeat": str(gdir / WATCHER_HEARTBEAT) if a.with_terminal else None})
    if a.allow_settings_edit:
        print(f"consent recorded: {write_consent(gdir)}")
    elif not (gdir / rc_reconnect.CONSENT_FILE).exists():
        print("no consent: rc_reconnect watches and alerts but never writes ~/.claude/settings.json "
              "(add --allow-settings-edit to let it re-arm Remote Control)")
    else:
        print(consent_in_force(gdir))
    if not a.healthcheck_url:
        print("no outside alert channel: a dead agent or a Remote Control that stays down reaches the owner only "
              "as a macOS notification (add --healthcheck-url)")
    return 1 if failed else 0


def remove_agent(lc: str, plist_dir: Path, label: str) -> None:
    loaded, _ = service_state(lc, label)
    if loaded:
        launchctl(lc, "bootout", f"{domain()}/{label}")
    try:
        (plist_dir / f"{label}.plist").unlink()
    except FileNotFoundError:
        pass
    print(f"{label}: removed")


def uninstall(a: argparse.Namespace) -> int:
    plist_dir = Path(a.plist_dir).expanduser()
    for label in LABELS:
        if (plist_dir / f"{label}.plist").exists() or service_state(a.launchctl, label)[0]:
            remove_agent(a.launchctl, plist_dir, label)
    try:
        (guard_dir() / rc_reconnect.AGENTS_FILE).unlink()
    except FileNotFoundError:
        pass
    if (guard_dir() / rc_reconnect.CONSENT_FILE).exists():
        print(f"the consent stays ({guard_dir() / rc_reconnect.CONSENT_FILE}): a later --install re-arms with it; "
              "--revoke-consent withdraws it")
    return 0


def _age(path: Path, now: float):
    try:
        return now - path.stat().st_mtime
    except OSError:
        return None


def check(a: argparse.Namespace) -> int:
    gdir = guard_dir()
    now = time.time()
    meta = rc_reconnect.read_json(gdir / rc_reconnect.AGENTS_FILE) or {}
    labels = meta.get("labels") or [LABEL]
    problems: List[str] = []
    lines: List[str] = []
    for label in labels:
        loaded, running = service_state(a.launchctl, label)
        lines.append(f"{label}: {'running' if running else 'loaded, NOT running' if loaded else 'not loaded'}")
        if not running:
            problems.append(f"{label} {'is not running' if loaded else 'is not loaded'}")
    age = _age(gdir / rc_reconnect.HEARTBEAT_FILE, now)
    lines.append(f"rc_reconnect heartbeat: {'none' if age is None else f'{age:.0f} s old'}")
    if age is None or age > STALE_SECONDS:
        problems.append("rc_reconnect's heartbeat is " + ("missing" if age is None else f"{age / 60:.0f} min old"))
    beat = meta.get("rc_watcher_heartbeat")
    if beat:
        wage = _age(Path(beat), now)
        lines.append(f"rc_watcher heartbeat: {'none' if wage is None else f'{wage:.0f} s old'}")
        if wage is None or wage > STALE_SECONDS:
            problems.append("rc_watcher's heartbeat is " + ("missing" if wage is None else f"{wage / 60:.0f} min old"))
    status = rc_reconnect.read_json(gdir / rc_reconnect.STATUS_FILE)
    if not isinstance(status, dict):
        lines.append("rc_status.json: none")
        problems.append("rc_reconnect has written no status")
    else:
        sage = now - float(status.get("updated_at") or 0)
        hc = status.get("healthcheck") or {}
        lines.append(f"rc_status.json: {sage:.0f} s old; account {status.get('active_account')} "
                     f"({'~/.claude.json agrees' if status.get('confirmed') else '~/.claude.json shows another account: a note, not a gate'}); consent "
                     f"{'yes' if status.get('consent') else 'no'}; remoteControlAtStartup {status.get('settings_key')}; "
                     f"healthcheck {'on' if hc.get('configured') else 'off'}")
        if sage > STALE_SECONDS:
            problems.append(f"rc_status.json is {sage / 60:.0f} min old")
        if hc.get("configured"):
            ok_at = hc.get("last_ok_at")
            error = f" (last error: {hc.get('last_error')})" if hc.get("last_error") else ""
            lines.append("healthcheck: " + ("never answered" if not ok_at else f"last answered "
                                            f"{now - float(ok_at):.0f} s ago") + error)
            if not ok_at or now - float(ok_at) > STALE_SECONDS:
                problems.append("the outside check (healthchecks.io) is not answering: nothing reaches your phone")
        for w in status.get("windows") or []:
            names = ", ".join(s.get("name") or str(s.get("pid")) for s in w.get("sessions") or [])
            lines.append(f"  window {w.get('window')}: Remote Control {w.get('rc')}"
                         + (f" — {w.get('detail')}" if w.get("detail") else "") + f" ({names})")
        ignored = [w for w in status.get("windows") or [] if w.get("rc") == "ignored"]
        if ignored:
            lines.append("close or /login these windows (not re-armed, not alerted): "
                         + "; ".join(f"{w.get('window')}: {w.get('ignored')}" for w in ignored))
        for s in status.get("unmapped_sessions") or []:
            lines.append(f"  session {s.get('name') or s.get('pid')} ({s.get('cwd')}): no window log found — "
                         "not watched")
        for s in status.get("other_sessions") or []:
            lines.append(f"  session {s.get('name') or s.get('pid')} ({s.get('entrypoint') or '?'}): not watched "
                         "by rc_reconnect — a terminal session; inside tmux on the `claude` socket the terminal "
                         "watcher covers it (install with --with-terminal)")
        last = status.get("last_episode")
        if last:
            lines.append(f"last episode {last.get('id')}: account {last.get('account')} ({last.get('trigger')}): "
                         f"{last.get('outcome')}" + (f" — {last.get('reason')}" if last.get("reason") else ""))
        for p in status.get("problems") or []:
            problems.append(p)
    print("\n".join(lines))
    print("self-test (read-only: what a flip would do now):", flush=True)
    if rc_reconnect.self_test(rc_reconnect.options(rc_reconnect.parse_args([]))) != 0:
        problems.append("the self-test found problems (above)")
    if problems:
        print("check: problems: " + "; ".join(problems))
        return 1
    print("check: ok")
    return 0


def parse_args(argv=None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Install / check / remove the Remote Control launchd agents.")
    mode = p.add_mutually_exclusive_group(required=True)
    mode.add_argument("--install", action="store_true")
    mode.add_argument("--uninstall", action="store_true")
    mode.add_argument("--check", action="store_true")
    mode.add_argument("--consent", action="store_true", help="record the owner's consent only")
    mode.add_argument("--revoke-consent", action="store_true")
    p.add_argument("--healthcheck-url", default="", help="healthchecks.io ping URL (the outside alert channel)")
    p.add_argument("--no-healthcheck", action="store_true", help="no outside alert channel (notifications only)")
    p.add_argument("--allow-settings-edit", action="store_true",
                   help="the owner's consent to the remoteControlAtStartup flip in ~/.claude/settings.json")
    p.add_argument("--with-terminal", action="store_true", help="also the tmux terminal watcher (rc_watcher.py)")
    p.add_argument("--python", default=DEFAULT_PYTHON)
    p.add_argument("--plist-dir", default="~/Library/LaunchAgents")
    p.add_argument("--launchctl", default="/bin/launchctl")
    p.add_argument("--guard-dir", default="", help="a guard dir other than ~/.claude/usage-guard (written into "
                                                   "the plist); every mode then uses it")
    p.add_argument("--cswap-dir", default="", help="a cswap dir other than the configured one (written into "
                                                   "the plist)")
    p.add_argument("--dry-run", action="store_true", help="with --install only: print the plists, change nothing")
    a = p.parse_args(argv)
    if a.dry_run and not a.install:
        p.error("--dry-run works only with --install; with any other mode it would change things for real "
                "(the consent file, the agents), so it is refused")
    return a


def main(argv=None) -> int:
    a = parse_args(argv)
    inherited = inherited_dirs(a)
    if inherited and not a.install:
        # Every mode acts on the agent's dir: consent recorded or withdrawn, or checked,
        # in a dir a test or drill left in the shell would not be the agent's.
        print("install_rc_agents: refusing: " + "; ".join(inherited), file=sys.stderr)
        return 2
    rc_reconnect.name_dirs(a.guard_dir, a.cswap_dir)
    if a.install:
        return install(a, inherited)
    if a.uninstall:
        return uninstall(a)
    if a.check:
        return check(a)
    if a.consent:
        print(f"consent recorded: {write_consent(guard_dir())}\n\n{CONSENT_TEXT}")
        return 0
    try:
        (guard_dir() / rc_reconnect.CONSENT_FILE).unlink()
        print("consent withdrawn: rc_reconnect will no longer write ~/.claude/settings.json")
    except FileNotFoundError:
        print("no consent was recorded")
    return 0


if __name__ == "__main__":
    sys.exit(main())
