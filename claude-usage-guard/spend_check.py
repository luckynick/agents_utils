"""The spend gate inside the hook (2026-12-21).

A Workflow launch or resume that every other rule of the guard lets through must also carry a script your
spend gate has passed: a program that judges a workflow script before its launch (config.json key
"spend_gate_script" names it). The hook only prints that program's command, it never runs it. On PASS the program writes a stamp to the stamp file: an object keyed by script file name, each entry
holding the sha256 of the script's bytes. A launch matches when the sha256 of its script - the text the call carries (`script`),
or else the file at `scriptPath` - equals the sha256 of any entry. A launch by name (neither) has no stamp.

config.json key "spend_gate":
  "off"      nothing here runs: the guard decides as it did before this module;
  "warn"     (also when the key is absent) an unstamped launch is allowed and one line goes to
             <guard dir>/spend_gate.log;
  "enforce"  an unstamped launch is refused with the exact check command; an unreadable stamp file is a
             refusal with that reason, never a pass.
Any other value refuses every launch and names the three choices (a typo must not switch the rule off).
config.json key "spend_stamps_file": the stamp file (default <guard dir>/spend_stamps.json).
config.json key "spend_gate_script": the program, run as `python3 <it> check SCRIPT ARGS_JSON`.
"""
from __future__ import annotations

import hashlib
import json
import shlex
import time
from pathlib import Path

from guard_common import guard_dir

DEFAULT_STAMPS = "spend_stamps.json"  # in the guard dir
LOG_FILE = "spend_gate.log"
LOG_MAX_BYTES = 262144
LOG_KEEP_LINES = 2000
MODES = ("off", "warn", "enforce")


class Unreadable(Exception):
    """The stamp file or the script cannot be read: the plain reason is the message."""


def mode(cfg: dict) -> str:
    return cfg.get("spend_gate", "warn")


def _script_bytes(tool_input: dict, cwd) -> tuple:
    """(bytes, how the script was named) of the launch's script; (None, why) when it has none."""
    text = tool_input.get("script")
    if isinstance(text, str) and text:
        return text.encode("utf-8"), "the script text of the call"
    path = tool_input.get("scriptPath")
    if isinstance(path, str) and path:
        p = Path(path).expanduser()
        if not p.is_absolute() and isinstance(cwd, str) and cwd:
            p = Path(cwd) / p
        try:
            return p.read_bytes(), str(p)
        except OSError as exc:
            raise Unreadable(f"the script file {p} cannot be read ({exc.__class__.__name__}: {exc})") from exc
    return None, "the call carries no script (a launch by name): it has no stamp"


def _stamped_hashes(path: Path) -> set:
    """Every sha256 in the stamp file; an empty set when the file does not exist yet."""
    if not path.exists():
        return set()
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError) as exc:
        raise Unreadable(f"the stamp file {path} cannot be read ({exc.__class__.__name__}: {exc})") from exc
    if not isinstance(data, dict):
        raise Unreadable(f"the stamp file {path} cannot be read: it is not an object of stamps")
    out = set()
    for name, entry in data.items():
        if not isinstance(entry, dict) or not isinstance(entry.get("sha256"), str) or not entry["sha256"]:
            raise Unreadable(f"the stamp file {path} cannot be read: its entry {name!r} has no sha256")
        out.add(entry["sha256"])
    return out


def _log(line: str) -> None:
    """One line in <guard dir>/spend_gate.log. Bounded; never raises (a log never blocks the gate)."""
    try:
        d = guard_dir()
        d.mkdir(parents=True, exist_ok=True)
        path = d / LOG_FILE
        with open(path, "a") as f:
            f.write(time.strftime("%Y-%m-%dT%H:%M:%S") + " " + line.replace("\n", " ") + "\n")
        if path.stat().st_size > LOG_MAX_BYTES:
            path.write_text("\n".join(path.read_text().splitlines()[-LOG_KEEP_LINES:]) + "\n")
    except Exception:  # noqa: BLE001
        pass


def _command(tool_input: dict, named: str, cfg: dict) -> str:
    gate = cfg.get("spend_gate_script")
    if not (isinstance(gate, str) and gate):
        return ("your spend gate, as `python3 <it> check SCRIPT ARGS_JSON` (config.json key "
                "\"spend_gate_script\" does not name it yet)")
    script = tool_input.get("scriptPath") if isinstance(tool_input.get("scriptPath"), str) else None
    target = named if script else "SCRIPT"
    args = tool_input.get("args")
    args_json = json.dumps(args if isinstance(args, dict) else {})
    cmd = f"python3 {gate} check {shlex.quote(target) if script else target} {shlex.quote(args_json)}"
    if not script:
        cmd += (" (SCRIPT: the workflow script saved as a file; the stamp is the sha256 of its bytes, so launch "
                "that file by scriptPath, or carry its exact text)")
    return cmd


def refusal(tool_input: dict, cfg: dict, cwd=None, session_id=None) -> str | None:
    """None to let the Workflow call through, else the deny reason. Call it only where the guard would
    otherwise allow the call. In "warn" an unstamped launch writes one log line and returns None."""
    m = mode(cfg)
    if m == "off":
        return None
    if m not in MODES:
        return (f"usage-guard: config.json key \"spend_gate\" has the value {m!r}; it must be off, warn or "
                f"enforce (absent means warn). Workflow launches are refused until it is fixed in "
                f"{guard_dir() / 'config.json'}.")
    tool_input = tool_input if isinstance(tool_input, dict) else {}
    stamps = Path(str(cfg.get("spend_stamps_file") or guard_dir() / DEFAULT_STAMPS)).expanduser()
    resume = tool_input.get("resumeFromRunId")
    what = f"resume of {resume}" if isinstance(resume, str) and resume else "launch"
    named = ""
    try:
        data, named = _script_bytes(tool_input, cwd)
        if data is None:
            why = named
            digest = "-"
        else:
            digest = hashlib.sha256(data).hexdigest()
            if digest in _stamped_hashes(stamps):
                return None
            why = f"no matching stamp in {stamps} for {named} (sha256 {digest[:12]})"
    except Unreadable as exc:
        why, digest = str(exc), "-"
    _log(f"mode={m} decision={'allow-unstamped' if m == 'warn' else 'deny-unstamped'} {what} "
         f"session={session_id or '-'} sha256={digest[:12]} {why}")
    if m == "warn":
        return None
    return (f"usage-guard: spend gate (config spend_gate \"enforce\") - this Workflow {what} is "
            f"refused: {why}. Run the spend gate on the script first; on PASS it writes the stamp, then repeat "
            f"this call unchanged: {_command(tool_input, named, cfg)}. If it says REFUSED, fix the script as it says, "
            "run it again, and launch only after PASS. Do not edit the stamp file by hand.")
