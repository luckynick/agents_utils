#!/usr/bin/env python3
"""claude-usage-guard installer.

Idempotently wires the guard into a Claude Code settings.json:
  * sets `statusLine` to statusline.py (an existing statusline command is
    preserved via `chain_statusline` in the guard config, so its output
    still shows),
  * appends a PreToolUse hook entry running gate.py (existing hooks are
    left untouched),
  * seeds ~/.claude/usage-guard/config.json with the chosen threshold.

Usage:
  python3 install.py                       # install into ~/.claude/settings.json
  python3 install.py --threshold 0.85
  python3 install.py --settings /path/to/.claude/settings.json
  python3 install.py --uninstall

A timestamped backup of settings.json is written next to it before any
change.
"""
from __future__ import annotations

import argparse
import json
import shutil
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from guard_common import CONFIG_FILE, DEFAULT_CONFIG, guard_dir  # noqa: E402

HERE = Path(__file__).resolve().parent
STATUSLINE_CMD = f'python3 "{HERE / "statusline.py"}"'
GATE_CMD = f'python3 "{HERE / "gate.py"}"'


def _load_json(path: Path) -> dict:
    if not path.exists():
        return {}
    data = json.loads(path.read_text())
    if not isinstance(data, dict):
        raise SystemExit(f"{path} is not a JSON object")
    return data


def _backup(path: Path) -> None:
    if path.exists():
        stamp = time.strftime("%Y%m%d_%H%M%S")
        shutil.copy2(path, path.with_name(f"{path.name}.bak.{stamp}"))


def _gate_entries(hooks_list: list) -> list:
    return [
        e
        for e in hooks_list
        if isinstance(e, dict)
        and any(
            h.get("command", "") == GATE_CMD
            or ("gate.py" in h.get("command", "") and "claude-usage-guard" in h.get("command", ""))
            for h in e.get("hooks", [])
            if isinstance(h, dict)
        )
    ]


def install(settings_path: Path, threshold: float) -> None:
    settings = _load_json(settings_path)

    # --- statusLine ---------------------------------------------------
    chain = None
    existing = settings.get("statusLine")
    if isinstance(existing, dict):
        cmd = existing.get("command", "")
        if cmd and "statusline.py" not in cmd:
            chain = cmd
            print(f"preserving existing statusline via chain: {cmd}")
    settings["statusLine"] = {"type": "command", "command": STATUSLINE_CMD}

    # --- PreToolUse hook ----------------------------------------------
    hooks = settings.setdefault("hooks", {})
    pre = hooks.setdefault("PreToolUse", [])
    if not _gate_entries(pre):
        pre.append(
            {
                "matcher": "*",
                "hooks": [{"type": "command", "command": GATE_CMD, "timeout": 10}],
            }
        )

    # --- guard config --------------------------------------------------
    d = guard_dir()
    d.mkdir(parents=True, exist_ok=True)
    cfg_path = d / CONFIG_FILE
    cfg = dict(DEFAULT_CONFIG)
    if cfg_path.exists():
        try:
            on_disk = json.loads(cfg_path.read_text())
            if isinstance(on_disk, dict):
                cfg.update(on_disk)
        except ValueError:
            print(f"warning: {cfg_path} is invalid JSON, rewriting defaults")
    cfg["threshold"] = threshold
    if chain:
        cfg["chain_statusline"] = chain
    # Hooks run with a minimal environment; pin the absolute claude path
    # so the auto-resume watcher can spawn it. Never override a custom one.
    if cfg.get("claude_bin") == "claude":
        found = shutil.which("claude")
        if found:
            cfg["claude_bin"] = found
    cfg_path.write_text(json.dumps(cfg, indent=2) + "\n")

    _backup(settings_path)
    settings_path.parent.mkdir(parents=True, exist_ok=True)
    settings_path.write_text(json.dumps(settings, indent=2) + "\n")
    print(f"installed: statusLine + PreToolUse gate in {settings_path}")
    print(f"guard config: {cfg_path} (threshold {threshold:.0%})")


def uninstall(settings_path: Path) -> None:
    settings = _load_json(settings_path)
    changed = False

    sl = settings.get("statusLine")
    if isinstance(sl, dict) and "statusline.py" in sl.get("command", ""):
        # Restore a chained statusline if one was preserved.
        try:
            cfg = json.loads((guard_dir() / CONFIG_FILE).read_text())
            chain = cfg.get("chain_statusline")
        except (OSError, ValueError):
            chain = None
        if chain:
            settings["statusLine"] = {"type": "command", "command": chain}
        else:
            settings.pop("statusLine")
        changed = True

    pre = settings.get("hooks", {}).get("PreToolUse", [])
    kept = [e for e in pre if e not in _gate_entries(pre)]
    if len(kept) != len(pre):
        settings["hooks"]["PreToolUse"] = kept
        changed = True

    if changed:
        _backup(settings_path)
        settings_path.write_text(json.dumps(settings, indent=2) + "\n")
        print(f"uninstalled from {settings_path}")
    else:
        print("nothing to uninstall")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument(
        "--settings",
        type=Path,
        default=Path("~/.claude/settings.json").expanduser(),
        help="settings.json to modify (default: ~/.claude/settings.json)",
    )
    ap.add_argument(
        "--threshold",
        type=float,
        default=0.90,
        help="pause threshold as a fraction (default 0.90)",
    )
    ap.add_argument("--uninstall", action="store_true")
    args = ap.parse_args()

    if not 0.5 <= args.threshold <= 1.0:
        raise SystemExit("--threshold must be between 0.5 and 1.0")

    if args.uninstall:
        uninstall(args.settings)
    else:
        install(args.settings, args.threshold)
    return 0


if __name__ == "__main__":
    sys.exit(main())
