#!/usr/bin/env python3
"""claude-usage-guard: install the never-idle chain. Written for the parent session to run;
it never loads a launchd agent and never restarts cswap.

  --install [--dry-run]        set "never_idle": true in <guard dir>/config.json (every other
                               key untouched) and create <guard dir>/sentinels/
  --uninstall                  set "never_idle": false (the gate's behaviour of before 2026-10-12)
  --check [--python P] [--package DIR] [--settings PATH]
                               exit 0 when the chain is in place: every module compiles under
                               the hook's interpreter (default /usr/bin/python3 - a SyntaxError in
                               the live gate switches the guard off for every session), the
                               package's gate.py has the never-idle path, never_idle is on, the
                               sentinel registry exists; also reports the hook timeout and the
                               running cswap daemon's mode (with the owner's action in compat mode)
  --apply-cswap                record the RUNNING `cswap auto`'s settings in
                               <guard dir>/cswap_daemon.json (it read settings.json once, at start),
                               then run `cswap config set autoswitch.threshold <hard ceiling>` and
                               `cswap config unset autoswitch.model`; the owner then restarts
                               `cswap auto`
  --daemon-restarted           after that restart: exit 0 and drop cswap_daemon.json when ps shows a
                               daemon started after the change (the new settings are in effect)
  --swap [--package DIR] [--scratch DIR] [--python P]
                               move the scratch working copies (gate.py, resume_watcher.py,
                               tests/test_guard.py) into the package: each live file must still
                               equal the base it was copied from (scratch/BASE.json), each copy
                               must compile under the hook's interpreter; backups go to
                               <scratch>/backup/; each file is replaced atomically, gate.py last
  --rollback [--package DIR] [--scratch DIR]
                               put the backups back (gate.py first); the swapped-in versions
                               return to the scratch dir as working copies (fix, then --swap again)
  --with-check [--healthcheck-url URL] [--dry-run]
                               write the idle-check launchd agent (every 5 min; idle_check.py) to
                               ~/Library/LaunchAgents and print the launchctl command; not loaded

Python 3.9: the hook and the Bash tool run /usr/bin/python3 3.9.6.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import cswap_accounts  # noqa: E402
import never_idle  # noqa: E402
import scopes  # noqa: E402
from guard_common import CONFIG_FILE, DEFAULT_CONFIG, guard_dir, load_config  # noqa: E402

HOOK_PYTHON = "/usr/bin/python3"
DEFAULT_SCRATCH = HERE / "scratch"
SWAP_ORDER = ("resume_watcher.py", "tests/test_guard.py", "gate.py")    # the live hook last
# What the hook imports or spawns, and the never-idle chain: all must run on the hook's python.
CHECKED_MODULES = ("gate.py", "guard_common.py", "cswap_accounts.py", "usage_probe.py", "statusline.py",
                   "resume_watcher.py", "never_idle.py", "scopes.py", "sentinels.py", "transcripts.py",
                   "guard_switch.py", "run_sentinel.py", "room.py", "install_never_idle.py", "idle_check.py",
                   "never_idle_drill.py", "account_stops.py")
CHECK_LABEL = "com.claude-usage-guard.idle-check"
COMPILE = ("import sys\n"
           "bad = []\n"
           "for f in sys.argv[1:]:\n"
           "    try:\n"
           "        compile(open(f).read(), f, 'exec')\n"
           "    except SyntaxError as e:\n"
           "        bad.append('%s: %s' % (f, e))\n"
           "print('python %d.%d.%d' % sys.version_info[:3])\n"
           "print('\\n'.join(bad))\n"
           "sys.exit(1 if bad else 0)\n")


def _arg(argv: list, name: str, default=None):
    """The value after the LAST occurrence of `name`."""
    idx = [i for i, a in enumerate(argv) if a == name and i + 1 < len(argv)]
    return argv[idx[-1] + 1] if idx else default


def _write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".install-", suffix=".tmp")
    with os.fdopen(fd, "w") as f:
        json.dump(data, f, indent=2)
        f.write("\n")
    os.replace(tmp, path)


def _read_json(path: Path) -> dict:
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


# --- config ----------------------------------------------------------------------------------

def install(dry: bool) -> int:
    path = guard_dir() / CONFIG_FILE
    current = _read_json(path)
    merged = dict(current, never_idle=True)
    print(f"{path}: never_idle {current.get('never_idle')!r} -> True; other keys unchanged "
          f"({len(current)} keys)")
    print("never-idle settings in effect (never_idle.py defaults unless config.json sets them):")
    for key in sorted(never_idle.DEFAULTS):
        print(f"  {key} = {json.dumps(never_idle.setting(merged, key))}")
    if dry:
        print("dry run: nothing written")
        return 0
    _write_json(path, merged)
    (guard_dir() / "sentinels").mkdir(parents=True, exist_ok=True)
    print(f"written; {guard_dir() / 'sentinels'} exists")
    return 0


def uninstall() -> int:
    path = guard_dir() / CONFIG_FILE
    current = _read_json(path)
    _write_json(path, dict(current, never_idle=False))
    print(f"{path}: never_idle -> False (the gate's behaviour of before 2026-10-12)")
    return 0


# --- the cswap daemon ------------------------------------------------------------------------

def daemon_info() -> tuple:
    """(pid, start epoch) of the running `cswap auto`, from pgrep/ps; (None, None) if none."""
    try:
        out = subprocess.run(["pgrep", "-f", "cswap auto"], capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.TimeoutExpired):
        return None, None
    pids = [int(x) for x in out.split() if x.isdigit() and int(x) != os.getpid()]
    if not pids:
        return None, None
    pid = pids[0]
    try:
        lstart = subprocess.run(["ps", "-o", "lstart=", "-p", str(pid)], capture_output=True, text=True,
                                timeout=10).stdout.strip()
        started = time.mktime(time.strptime(lstart, "%a %b %d %H:%M:%S %Y"))
    except (OSError, subprocess.TimeoutExpired, ValueError):
        started = None
    return pid, started


def cswap_settings(cfg: dict) -> dict:
    d = cswap_accounts.cswap_dir(cfg)
    raw = _read_json(d / "settings.json") if d is not None else {}
    auto = raw.get("autoswitch") if isinstance(raw.get("autoswitch"), dict) else {}
    return {"threshold": cswap_accounts._clamp(auto.get("threshold"), cswap_accounts.CSWAP_DEFAULT_THRESHOLD,
                                               *cswap_accounts._THRESHOLD_RANGE),
            "hysteresis": cswap_accounts._clamp(auto.get("hysteresisPct"), cswap_accounts.CSWAP_DEFAULT_HYSTERESIS,
                                                *cswap_accounts._HYSTERESIS_RANGE),
            "models": list(cswap_accounts._model_names(auto.get("model")))}


def apply_cswap() -> int:
    cfg = load_config()
    before = cswap_settings(cfg)
    target = int(round(scopes.daemon_target_pct(cfg)))
    pid, started = daemon_info()
    if pid is not None:
        _write_json(guard_dir() / scopes.DAEMON_FILE, {
            "effective": before, "recorded_at": time.time(), "daemon_pid": pid, "daemon_started": started,
            "target": {"threshold": float(target), "models": []}})
        print(f"recorded the running cswap auto (pid {pid}) settings: threshold {before['threshold']:.0f}, "
              f"autoswitch.model {', '.join(before['models']) or 'unset'} - the guard keeps using them until the "
              "daemon is restarted")
    cswap = str(never_idle.setting(cfg, "cswap_bin"))
    for argv in (["config", "set", "autoswitch.threshold", str(target)], ["config", "unset", "autoswitch.model"]):
        proc = subprocess.run([cswap, *argv], capture_output=True, text=True, timeout=60)
        print(f"cswap {' '.join(argv)}: exit {proc.returncode}")
        if proc.returncode != 0:
            print((proc.stderr or proc.stdout).strip()[:500])
            return 1
    print("OWNER: restart `cswap auto` (quit the foreground daemon, start it again); then run\n"
          f"  python3 {HERE / 'install_never_idle.py'} --daemon-restarted")
    return 0


def daemon_restarted() -> int:
    path = guard_dir() / scopes.DAEMON_FILE
    snap = _read_json(path)
    if not snap:
        print("no recorded daemon view: the guard already uses cswap's settings.json")
        return 0
    pid, started = daemon_info()
    recorded = float(snap.get("recorded_at") or 0)
    if pid is None:
        print("no `cswap auto` is running: start it (it reads the new settings), then run this again")
        return 1
    if started is None or started <= recorded:
        when = time.strftime("%a %H:%M:%S", time.localtime(started)) if started else "unknown"
        print(f"`cswap auto` (pid {pid}) started {when}, before the settings change at "
              f"{time.strftime('%a %H:%M:%S', time.localtime(recorded))}: restart it, then run this again")
        return 1
    path.unlink()
    print(f"`cswap auto` (pid {pid}) restarted after the change: the new settings are in effect")
    return 0


# --- check -----------------------------------------------------------------------------------

def check(python: str, package: Path, settings_path: Path) -> int:
    problems, notes = [], []
    files = [str((package / m).resolve()) for m in CHECKED_MODULES if (package / m).exists()]
    proc = subprocess.run([python, "-c", COMPILE, *files], capture_output=True, text=True, timeout=120)
    version = (proc.stdout.splitlines() or ["python ?"])[0]
    if proc.returncode != 0:
        problems.append(f"modules that {python} ({version}) cannot compile:\n" + "\n".join(proc.stdout.splitlines()[1:]))
    else:
        notes.append(f"{len(files)} modules compile under {python} ({version})")
    gate = package / "gate.py"
    gate_text = gate.read_text() if gate.exists() else ""
    if "never_idle_decide" not in gate_text:
        problems.append(f"{gate}: has no never-idle path (swap the scratch copy in: --swap)")
    cfg = load_config()
    if not never_idle.enabled(cfg):
        problems.append(f"{guard_dir() / CONFIG_FILE}: never_idle is not true (run --install)")
    if not (guard_dir() / "sentinels").is_dir():
        problems.append(f"{guard_dir() / 'sentinels'} is missing (run --install)")
    settings = _read_json(settings_path)
    timeouts = [h.get("timeout") for group in (settings.get("hooks") or {}).get("PreToolUse") or []
                for h in group.get("hooks") or [] if "gate.py" in str(h.get("command"))]
    notes.append(f"PreToolUse gate hook timeout: {timeouts or 'not found in ' + str(settings_path)}")
    try:
        room = scopes.load_room(cfg)
    except Exception as exc:  # noqa: BLE001
        room = None
        notes.append(f"cswap state unreadable: {exc}")
    if room is not None:
        dm = room.daemon
        notes.append(f"cswap daemon: {dm['mode']} (threshold {dm['threshold']:.0f}%, autoswitch.model "
                     f"{', '.join(dm['models']) or 'unset'}; {dm['source']})")
        if dm["mode"] == "compat":
            notes.append("OWNER (optional, unlocks switching onto an account whose model allowance is used up): "
                         f"python3 {HERE / 'install_never_idle.py'} --apply-cswap, restart cswap auto, then "
                         "--daemon-restarted")
    for n in notes:
        print("ok      " + n)
    for p in problems:
        print("PROBLEM " + p)
    return 1 if problems else 0


# --- swap and rollback -------------------------------------------------------------------------

def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _replace_from(src: Path, dst: Path, move: bool) -> None:
    """dst atomically becomes src's content (rename when possible, else copy + rename in dst's dir)."""
    if move:
        try:
            os.replace(src, dst)
            return
        except OSError:
            pass
    fd, tmp = tempfile.mkstemp(dir=dst.parent, prefix=f".{dst.name}.", suffix=".new")
    os.close(fd)
    shutil.copy2(src, tmp)
    os.replace(tmp, dst)
    if move:
        src.unlink()


def swap(package: Path, scratch: Path, python: str) -> int:
    base = _read_json(scratch / "BASE.json")
    rels = [r for r in SWAP_ORDER if r in base]
    if not rels:
        print(f"PROBLEM {scratch / 'BASE.json'} names no working copy")
        return 1
    problems = []
    for rel in rels:
        live, copy = package / rel, scratch / rel
        if not copy.exists():
            problems.append(f"{copy} is missing (already swapped?)")
        elif not live.exists() or _sha(live) != base[rel]:
            problems.append(f"{live} is no longer the base the scratch copy of {rel} was made from: merge the live "
                            "changes into the scratch copy (and update BASE.json) first")
    if not problems:
        proc = subprocess.run([python, "-c", COMPILE, *[str(scratch / r) for r in rels]], capture_output=True,
                              text=True, timeout=120)
        if proc.returncode != 0:
            problems.append(f"{python} cannot compile the scratch copies:\n" + "\n".join(proc.stdout.splitlines()[1:]))
    if problems:
        for p in problems:
            print("PROBLEM " + p)
        print("nothing was swapped")
        return 1
    backup = scratch / "backup"
    for rel in rels:
        (backup / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(package / rel, backup / rel)
    for rel in rels:
        _replace_from(scratch / rel, package / rel, move=True)
        print(f"swapped {package / rel} (backup {backup / rel})")
    _write_json(scratch / "SWAPPED.json", {"at": time.time(), "package": str(package), "files": rels})
    return 0


def rollback(package: Path, scratch: Path) -> int:
    backup = scratch / "backup"
    rels = [r for r in reversed(SWAP_ORDER) if (backup / r).exists()]
    if not rels:
        print(f"PROBLEM no backups under {backup}")
        return 1
    for rel in rels:
        working = scratch / rel
        if not working.exists():
            # what went live becomes the working copy again, so a fixed version can be swapped later
            working.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(package / rel, working)
        _replace_from(backup / rel, package / rel, move=False)
        print(f"restored {package / rel} from {backup / rel}; the swapped-in version is back in {working}")
    return 0


# --- the outside check (launchd) ----------------------------------------------------------------

def with_check(url: str | None, dry: bool) -> int:
    plist_path = Path("~/Library/LaunchAgents").expanduser() / f"{CHECK_LABEL}.plist"
    args = [HOOK_PYTHON, str(HERE / "idle_check.py")] + (["--healthcheck-url", url] if url else [])
    plist = ('<?xml version="1.0" encoding="UTF-8"?>\n'
             '<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">\n'
             '<plist version="1.0">\n<dict>\n'
             f"    <key>Label</key><string>{CHECK_LABEL}</string>\n"
             "    <key>ProgramArguments</key>\n    <array>\n"
             + "".join(f"        <string>{a}</string>\n" for a in args)
             + "    </array>\n    <key>StartInterval</key><integer>300</integer>\n"
             f"    <key>StandardOutPath</key><string>{guard_dir() / 'idle_check.log'}</string>\n"
             f"    <key>StandardErrorPath</key><string>{guard_dir() / 'idle_check.log'}</string>\n"
             "</dict>\n</plist>\n")
    if dry:
        print(plist)
        return 0
    plist_path.parent.mkdir(parents=True, exist_ok=True)
    plist_path.write_text(plist)
    print(f"written {plist_path} (not loaded). To load: launchctl load {plist_path}")
    return 0


def main(argv: list) -> int:
    package = Path(_arg(argv, "--package", str(HERE)))
    scratch = Path(_arg(argv, "--scratch", str(DEFAULT_SCRATCH)))
    python = _arg(argv, "--python", HOOK_PYTHON)
    if "--install" in argv:
        return install("--dry-run" in argv)
    if "--uninstall" in argv:
        return uninstall()
    if "--apply-cswap" in argv:
        return apply_cswap()
    if "--daemon-restarted" in argv:
        return daemon_restarted()
    if "--check" in argv:
        return check(python, package, Path(_arg(argv, "--settings", "~/.claude/settings.json")).expanduser())
    if "--swap" in argv:
        return swap(package, scratch, python)
    if "--rollback" in argv:
        return rollback(package, scratch)
    if "--with-check" in argv:
        return with_check(_arg(argv, "--healthcheck-url"), "--dry-run" in argv)
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
