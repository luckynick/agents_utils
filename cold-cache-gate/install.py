#!/usr/bin/env python3
"""Put the cold-cache gate into Claude Code's settings, or take it out.

    python3 install.py             add the hook (or point an older entry at this copy of gate.py)
    python3 install.py --remove    take the hook out
    python3 install.py --check     say whether it is in, change nothing

It edits one file, ~/.claude/settings.json (or the one --settings names), and only its own entry in
hooks.PreToolUse. Before a change it keeps a copy of the file in the gate's folder. Standard library only.
"""
import argparse, json, os, re, shutil, sys, time

GATE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "gate.py")
HOME = os.path.expanduser(os.environ.get("COLD_CACHE_GATE_DIR") or "~/.claude/cold-cache-gate")
OURS = re.compile(r"cold-cache-gate.*gate\.py")


def entry():
    return {"matcher": "Bash", "hooks": [{"type": "command", "command": f'python3 "{GATE}"', "timeout": 5}]}


def is_ours(block):
    return any(OURS.search(h.get("command") or "") for h in block.get("hooks") or [] if isinstance(h, dict))


def change(settings, remove):
    """The new settings and one line on what changed; None for the line when nothing did."""
    blocks = settings.setdefault("hooks", {}).setdefault("PreToolUse", [])
    mine = [i for i, b in enumerate(blocks) if isinstance(b, dict) and is_ours(b)]
    if remove:
        for i in reversed(mine):
            del blocks[i]
        if not blocks:
            del settings["hooks"]["PreToolUse"]
        if not settings["hooks"]:
            del settings["hooks"]
        return settings, f"took out {len(mine)} entry" if mine else None
    if mine and blocks[mine[0]] == entry() and len(mine) == 1:
        return settings, None
    if mine:
        blocks[mine[0]] = entry()
        for i in reversed(mine[1:]):
            del blocks[i]
        return settings, "pointed the entry at this copy of gate.py"
    blocks.append(entry())
    return settings, "added the entry"


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--remove", action="store_true")
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--settings", default="~/.claude/settings.json")
    args = ap.parse_args(argv)
    path = os.path.expanduser(args.settings)
    text = open(path).read() if os.path.exists(path) else ""
    settings = json.loads(text) if text.strip() else {}
    if args.check:
        blocks = (settings.get("hooks") or {}).get("PreToolUse") or []
        here = [b for b in blocks if isinstance(b, dict) and b == entry()]
        other = [b for b in blocks if isinstance(b, dict) and is_ours(b) and b != entry()]
        print("in, and it runs this copy" if here and not other else
              "in, but it runs another copy or other options" if other else "not in")
        return 0 if here and not other else 1
    settings, what = change(settings, args.remove)
    if what is None:
        print("nothing to change")
        return 0
    if text:
        os.makedirs(HOME, exist_ok=True)
        keep = os.path.join(HOME, "settings.before-" + time.strftime("%Y-%m-%d-%H%M%S") + ".json")
        shutil.copyfile(path, keep)
        os.chmod(keep, 0o600)
        print("copy of the settings as they were:", keep)
    step = re.search(r"^( +|\t)\S", text, re.M)
    out = json.dumps(settings, indent=step.group(1) if step and step.group(1) == "\t" else len(step.group(1)) if step else 2,
                     ensure_ascii=False) + ("\n" if not text or text.endswith("\n") else "")
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = path + ".cold-cache-gate.tmp"
    with open(tmp, "w") as fh:
        fh.write(out)
    os.replace(tmp, path)
    print(f"{what} in {path}. It applies to sessions started from now on.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
