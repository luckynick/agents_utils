#!/usr/bin/env python3
"""Cold-cache gate: a PreToolUse hook for the Bash tool of Claude Code.

An agent (a subagent or a workflow agent) keeps its prompt cache for 5 minutes after its last request. A Bash call
that blocks longer makes the next request send the agent's whole context again at the price of a cache write. This
hook refuses such a call before it starts and tells the agent the two ways that keep the cache: a timeout of at
most 270 s, or a start in the background and waits of at most 240 s each.

It never refuses: the main conversation (its cache lives an hour), a call in the background, an agent with a small
context, a command that holds the words cold-cache-ok, anything at all while a file named "off" lies in the
gate's folder. A command that holds the words cold-cache-test is judged as if the agent were large: that is how
the gate is tried out. The gate can only add a refusal. On broken input or any error of its own it lets the call
through.

The gate's folder is ~/.claude/cold-cache-gate, or the one the variable COLD_CACHE_GATE_DIR names. It holds
config.json (optional), the switches "off" and "debug" (empty files), and gate.log. Nothing of it is in the
repository.
"""
import glob, json, os, sys, time

HOME = os.path.expanduser(os.environ.get("COLD_CACHE_GATE_DIR") or "~/.claude/cold-cache-gate")
DEFAULTS = {"limit_ms": 270000,      # the longest a call of an agent may block
            "small_tokens": 40000}   # an agent with less context than this is let through: a cold start costs cents


def settings():
    try:
        return {**DEFAULTS, **json.load(open(os.path.join(HOME, "config.json")))}
    except Exception:
        return dict(DEFAULTS)


def note(name, **fields):
    try:
        os.makedirs(HOME, exist_ok=True)
        with open(os.path.join(HOME, name), "a") as out:
            out.write(json.dumps({"at": time.strftime("%Y-%m-%dT%H:%M:%S"), **fields}) + "\n")
    except Exception:
        pass


def context_of(payload):
    """Tokens in the agent's last request, None if its transcript is not found, 0 if it has made no request yet."""
    path = payload.get("agent_transcript_path")
    if not (path and os.path.isfile(path)):
        base = (payload.get("transcript_path") or "")[:-len(".jsonl")]
        found = glob.glob(os.path.join(glob.escape(base), "subagents", "**", f"*{payload['agent_id']}*.jsonl"),
                          recursive=True) if base else []
        path = found[0] if found else None
    if not path:
        return None
    with open(path, "rb") as fh:
        fh.seek(0, 2)
        fh.seek(max(0, fh.tell() - 400000))
        tail = fh.read().split(b"\n")
    for raw in reversed(tail):
        if b'"cache_read_input_tokens"' in raw:
            try:
                use = json.loads(raw)["message"]["usage"]
            except Exception:
                continue
            return sum(use.get(k) or 0 for k in ("input_tokens", "cache_creation_input_tokens",
                                                  "cache_read_input_tokens"))
    return 0


def main():
    if os.path.exists(os.path.join(HOME, "off")):
        return
    payload = json.load(sys.stdin)
    if os.path.exists(os.path.join(HOME, "debug")):
        note("debug.log", keys=sorted(payload), agent_id=payload.get("agent_id"),
             agent_type=payload.get("agent_type"), tool=payload.get("tool_name"),
             input_keys=sorted(payload.get("tool_input") or {}), window=payload.get("context_window"),
             model=payload.get("model"))
    call = payload.get("tool_input") or {}
    if payload.get("tool_name") != "Bash" or not payload.get("agent_id") or call.get("run_in_background"):
        return
    conf = settings()
    try:
        usual = int(os.environ.get("BASH_DEFAULT_TIMEOUT_MS") or 120000)
    except ValueError:
        usual = 120000
    limit = call.get("timeout") or usual
    if not isinstance(limit, (int, float)) or limit <= conf["limit_ms"]:
        return
    seen = {"agent": payload.get("agent_id"), "type": payload.get("agent_type"), "timeout_s": round(limit / 1000),
            "session": payload.get("session_id"), "model": payload.get("model"), "starts_with": (call.get("command") or "").split()[:1]}
    if "cold-cache-ok" in (call.get("command") or ""):
        note("gate.log", did="let through, marked cold-cache-ok", **seen)
        return
    size = context_of(payload)
    if size is not None and size < conf["small_tokens"] and "cold-cache-test" not in call.get("command", ""):
        return
    note("gate.log", did="refused", context_tokens=size, **seen)
    cap = conf["limit_ms"]
    print(json.dumps({"hookSpecificOutput": {
        "hookEventName": "PreToolUse", "permissionDecision": "deny",
        "permissionDecisionReason":
            f"Refused by the cold-cache gate of this machine's owner. Nothing is wrong with the command itself. "
            f"An agent's prompt cache lives 5 minutes after its last request, and this call may block for "
            f"{round(limit / 1000)} s. A call that blocks for over 5 minutes makes your next request send your "
            f"whole context again at full price. Do one of two things. (1) If the command is sure to finish "
            f"within {cap // 1000} s, send the same call again with timeout {cap} or less. (2) If it may take "
            f"longer, start it with run_in_background: true, which has no time limit, and then wait for it in "
            f"front in steps of at most 240 s, for example `sleep 240; tail -n 5 <its output file>`, until it is "
            f"done. Do not end your turn to wait for the notification, and do not wait in one long call."}}))


if __name__ == "__main__":
    try:
        main()
    except Exception:
        pass
