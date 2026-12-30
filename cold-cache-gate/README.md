# cold-cache-gate

A hook for Claude Code that stops a subagent from losing its prompt cache in one long Bash call.

## The problem

A subagent or a workflow agent keeps its prompt cache for 5 minutes after its last request. When one Bash call blocks for longer than that (a test suite with a 10 minute timeout, `sleep 540`), the cache is gone by the time the call returns. The agent's next request sends its whole context again as a cache write, which costs 1.25 times the input price where a cache read costs 0.1. For an agent with 200,000 tokens of context that is one request at 12.5 times the usual price, and it happens again after every long call.

The main conversation is not affected in the same way: its cache lives an hour.

## What the gate does

Before a Bash call of an agent starts, the gate looks at its timeout. Above 270 seconds it refuses the call and tells the agent the two ways that keep the cache:

1. send the same call with a timeout of 270 seconds or less, if the command is sure to finish in that time;
2. start it with `run_in_background: true` and wait for it in steps of at most 240 seconds.

It never refuses:

- the main conversation;
- a call in the background;
- an agent with less than 40,000 tokens of context, where a cold start costs cents;
- a command that holds the words `cold-cache-ok`;
- anything while the file `off` exists in the gate's folder.

The gate can only add a refusal. On broken input or an error of its own it lets the call through.

## Install

```bash
git clone https://github.com/luckynick/agents_utils.git
python3 agents_utils/cold-cache-gate/install.py
```

This adds one entry to `hooks.PreToolUse` in `~/.claude/settings.json` and keeps a copy of the file as it was. Sessions started after that use the gate. It needs Python 3.9 or newer and nothing else.

```bash
python3 agents_utils/cold-cache-gate/install.py --check     # is it in?
python3 agents_utils/cold-cache-gate/install.py --remove    # take it out
```

The hook runs `gate.py` from the folder you cloned, so `git pull` is the update.

## Settings

Everything that is yours lives in `~/.claude/cold-cache-gate/` (or the folder `COLD_CACHE_GATE_DIR` names), not in the repository:

| File | What it is |
|---|---|
| `config.json` | optional: `{"limit_ms": 270000, "small_tokens": 40000}` |
| `off` | an empty file that switches the gate off: `touch ~/.claude/cold-cache-gate/off` |
| `gate.log` | one line for each refusal and each call let through with `cold-cache-ok` |

## Measure it on your machine

```bash
bash agents_utils/cold-cache-gate/report.sh              # the last 30 days
bash agents_utils/cold-cache-gate/report.sh 2026-12-01   # from a date
```

It reads the Claude Code transcripts in `~/.claude/projects` (token counts and times only, no text) and prints how often your agents started cold, what that cost at API prices, what they were doing right before, and what the gate refused. Run it before you install the gate and again a month later.

To see a refusal, ask an agent to run `sleep 1 # cold-cache-test` with a timeout of 600000: those words make the gate judge the agent as a large one.

## Limits

- It covers Bash calls of agents. It does not cover the main conversation, whose cache also goes cold after an hour without a request, and it does not cover an agent that simply waits for something else.
- The costs it reports are API prices. On a subscription the same tokens count toward your usage limits.
- The 5 minutes and the hour are what Claude Code's transcripts show today. If that changes, `report.sh` will show it.

## Tests

```bash
python3 -m pytest agents_utils/cold-cache-gate/tests
```
