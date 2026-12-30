# claude-usage-guard

Pause a Claude Code agent loop before it burns through your usage limit.

When any rate-limit window (the 5-hour session window or the weekly
window shown by `/usage`) reaches a configurable threshold — default
**90%** — the guard denies further tool calls with a clear wind-down
message. The agent writes a short handoff summary and stops instead of
running your account into the hard limit mid-task. Once the window
resets, the guard lifts automatically.

Works in both the CLI and the VSCode extension (they share the same
settings, hooks, and statusline contract). Python 3 stdlib only, no
dependencies.

It also brings Remote Control back after every `cswap` account switch:
see [Remote Control after an account switch](#remote-control-after-an-account-switch).

## How it works

Interactive Claude Code does not expose usage-limit utilization to
hooks: the hook stdin payloads and the session transcript contain no
rate-limit data, and nothing under `~/.claude/` persists the API's
`anthropic-ratelimit-unified-*` headers. The **only** place the numbers
appear is the JSON piped to a custom **statusline** command
(`rate_limits.<window>.used_percentage` / `resets_at`, Claude Code
≥ 2.1.80, Pro/Max accounts). So the guard is two small scripts:

1. **`statusline.py`** — registered as the `statusLine` command. Every
   refresh it persists the `rate_limits` payload to
   `~/.claude/usage-guard/state.json` (atomic write) and renders a
   status line: `Fable 5 | ctx 25% | 5h 43% 7d 63%`. An existing
   statusline command can be chained (its output is shown first).
2. **`gate.py`** — registered as a **PreToolUse** hook. Reads the state
   file; if any monitored window is at/over the threshold and hasn't
   reset yet, it emits `permissionDecision: "deny"` with a reason that
   tells the agent to wind down and when the guard lifts. Denying every
   tool call is what "pause" means here: the model cannot act, knows
   why, and knows until when.

Why PreToolUse and not a Stop hook: blocking in a Stop hook *prevents
stopping* — it forces the agent to continue working. That is the
opposite of pausing.

## Auto-resume

Pausing alone leaves the session idle after the window resets — nothing
pokes it back to life, and having the agent poll its own denial in a
loop burns tokens for nothing. So the gate also starts an auto-resume
watcher:

3. **`resume_watcher.py`** — when the gate pauses a session it records
   the session (`session_id`, `cwd`, `permission_mode` from the hook
   payload) in `paused_sessions.json` and spawns this tiny detached
   process (plain Python, zero tokens). The watcher sleeps until the
   window has passed — the recorded `resets_at` plus a small buffer, or
   a fresh statusline snapshot showing usage back under threshold,
   whichever comes first — then resumes each recorded session:

   ```
   claude --resume <session_id> -p "<resume_prompt>"
   ```

   run in the session's original cwd with its original permission mode.
   The deny message tells the agent this, so it writes a handoff
   summary and stops cleanly instead of polling. Total token cost of a
   pause/resume cycle: one wind-down turn + one resume turn.

   Details: single-instance (pidfile); logs to
   `~/.claude/usage-guard/watcher.log`; a manual `pause` file means
   "paused until further notice" so the watcher exits WITHOUT resuming;
   `--resume` continues the conversation headlessly under a new session
   id (the original UI window is untouched — check the watcher log for
   the resumed run's output). Set `auto_resume: false` to disable and
   fall back to plain wait-until-reset behavior.

## Fallback capture: the headless probe

Some Claude Code surfaces (notably the **VSCode extension**) never
execute a custom statusLine command, so statusline.py alone can't feed
the guard there. `usage_probe.py` is the fallback: it runs a minimal
headless CLI call (`claude -p "ok" --model haiku --output-format
stream-json --verbose`) and converts the `rate_limit_event` lines the
CLI emits (`rate_limit_info.unifiedWindows.<window>.utilization`, a
0-1 fraction, plus `resetsAt`; older CLIs used a flat
`rate_limit_info.utilization`, still accepted) into the same
`state.json`. Because usage limits are
account-wide and the state file is global, one probe feeds every
session's gate on the machine — including sessions started before the
guard was installed (hooks re-read the script and state on every tool
call, so no restart is needed for the *gate*; only capture needed a
source).

```bash
python3 usage_probe.py                      # probe once (costs one small haiku call)
python3 usage_probe.py --install-launchd    # macOS: probe every 30 min (RunAtLoad)
python3 usage_probe.py --install-launchd 900
python3 usage_probe.py --uninstall-launchd
```

On Linux, cron works the same way:
`*/30 * * * * python3 /path/to/usage_probe.py`. Probe output/errors go
to `~/.claude/usage-guard/probe.log`. Note the CLI may emit
`rate_limit_event` only for windows in warning territory; a probe that
sees no events exits 1 and leaves the existing snapshot untouched.

### A dead sign-in: repair first, an alert only when that fails

On 2026-12-10 the Mac's Claude sign-in died ("OAuth session expired and
could not be refreshed"): every run stopped for eight hours, the probe failed
16 times, nobody was told. cswap moving to the other account and back brought
it back, no password. The probe now does that by itself.

- **Kind.** A failed probe's line in `probe.log` names `kind=signin` when the
  CLI's own output says the sign-in is dead (`SIGNIN_MARKERS` in
  `usage_probe.py`: "OAuth session expired", "Failed to authenticate", "could
  not be refreshed", "claude auth login", "/login", "authentication_error", a
  401 in an error context such as "API Error: 401" or "401 Unauthorized", never
  a bare number), else `kind=other`; then `error:` and at most 160 characters of the
  error, tokens, keys and e-mails masked. An `other` failure changes nothing.
- **Repair** (`kind=signin`, only when the probe runs as a command: launchd,
  the gate's detached probe; never the sentinel's in-process `probe()`):
  `cswap switch <other>`, then `cswap switch <the one that was active>`, 60 s
  each (`guard_switch.cswap_switch`), then one more probe. Only with two or
  more cswap accounts, `signin_heal` not `"off"` in `config.json` (default
  `"on"`), and no guard switch under way (`switch.pending` fresh, or
  `switch.lock` held; the repair holds `switch.lock` itself while it runs).
  **At most one attempt in 2 h and three in 24 h**, counted in
  `signin_heal.json` (written before the first switch, so a kill or a restart
  cannot reset it); an unreadable `signin_heal.json` counts as the limit
  reached (no repair until it is fixed or removed by hand).
  `signin_heal.lock`: two probes at once make one repair.
- **Alert.** When the repair did not help or may not run, and two probes in a
  row failed as `signin` (`signin_streak.json` counts them), the probe writes
  `signin_dead.json` (since when, the kind, the attempts, why). The reconnect
  agent (`rc_reconnect.py`, every tick) turns it into ONE alert, a macOS
  notification and a healthchecks.io `/fail` ("the Claude sign-in on this Mac
  has not worked since …; N automatic repair(s) were tried …; nothing can run
  until someone runs /login in Claude Code at the Mac"). The first probe that
  works removes the flag and the streak; the agent then logs "the Claude
  sign-in on this Mac works again" and the check turns green.

Reading it: `grep signin-heal ~/.claude/usage-guard/probe.log`.

| line | meaning |
|---|---|
| `healed: account 1 -> 2 -> 1; the probe after it works` | repaired; nothing to do |
| `NOT healed: account 1 -> 2 -> 1 …; the probe after it still fails, kind=…` | the round trip did not help; the flag follows |
| `SWITCH BACK FAILED: account 2 is now active, not account 1 (…)` | the second switch failed: work runs on account 2; `cswap switch 1` if 1 is wanted |
| `no repair: <why>` | the limit, one account, the key off, a guard switch under way, or an unreadable `signin_heal.json` |
| `another probe is handling the dead sign-in right now` | a second probe at the same time; it does nothing more |
| `the sign-in is dead since … signin_dead.json written` | the alert is on its way: run `/login` at the Mac |
| `the sign-in works again; signin_dead.json removed` | over |

Each attempt is also one `signin-heal 1 -> 2 -> 1 result=…` line in `cswap.log`.

## Workflows (multi-agent runs)

A `Workflow` tool call fans out many subagents from one session. Every
subagent's tool call passes through the same PreToolUse gate, but the
hook payload carries no agent id — only `session_id`, `transcript_path`,
`cwd`, `tool_name`, `tool_input`. Worse, on Claude Code 2.1.278 a subagent's
call carries the *parent's* `transcript_path`, so no field says who is
calling. What the guard can know is whether the session has anything in
flight: it scans `<session dir>/subagents/workflows/*/journal.jsonl` for
live workflow runs and `<session dir>/subagents/agent-*.jsonl` for
recently active Agent-tool subagents (`<session dir>` is the transcript
path minus `.jsonl`). The pause protocol keys off that; a subagent's own
transcript path (`…/subagents/[workflows/<run id>/]agent-<id>.jsonl`) is
still recognised for CLI versions that send it. Three behaviours follow;
all fall back to the ordinary pause if anything about the detection
fails.

**1. Launch headroom.** Starting a workflow while a window is already
close to the threshold guarantees an interrupted run. When `Workflow` is
called without `resumeFromRunId` and any monitored window is within
`workflow_min_headroom` (default 0.10, i.e. launches refused from 80%
with the default threshold) of the threshold, the *launch* is refused
with the numbers and the options (run it without a workflow, wait for
the reset, resume an existing run, lower the headroom). Nothing else is
blocked and no pause is recorded. Resuming an existing run is always
allowed below the threshold because completed agents are served from
cache. The floor is one phase's worth of room, not a whole run's: since
the boundary pause (below) lets a paused fan-out finish its in-flight
agents and blocks only new ones, what a launch has to afford is the
phase that is running when the line is reached.

**1b. Spend gate (2026-12-21).** Where every other rule lets
a `Workflow` launch or resume through, `spend_check.py` asks one more
thing: has your spend gate passed this exact script? The spend gate is
a program that judges a workflow script before its launch (config key
`spend_gate_script`, run as `python3 <it> check SCRIPT ARGS`). Its PASS
writes a stamp (the sha256 of the script file) to the stamp file
(`spend_stamps_file`); the hook hashes the call's
`script` text, or the file at `scriptPath`, and looks for that hash. Key
`spend_gate` in `config.json`: `"off"`, `"warn"` (the default: allowed,
one line in `spend_gate.log`) or `"enforce"` (refused, with the exact
command to run). It runs last, so a refusal of another rule keeps its own
message, and before the one-run claim, so a refused launch holds no claim.

**2. Subagent pause protocol.** While the session has subagents or
workflow runs in flight, the pause message addresses both roles ("if you
are a subagent … / if you are the parent session …"). The subagent part:
stop, do not fabricate, and — if the task requires a structured result —
call `StructuredOutput` once with placeholder values of the right type
(strings `PAUSED_BY_USAGE_GUARD`, numbers 0, booleans false, empty arrays
and objects, plus `"status": "paused"` where extra fields are allowed).
`StructuredOutput` stays allowed for the whole session while subagents
are in flight (`subagent_allow_tools`; the main loop never calls it), so
the orchestrating script receives a recognisable placeholder instead of
nothing — with two exceptions described under *Boundary pause* below: an
agent the gate has identified as started after the pause line (it must
fail, not hand back a placeholder), and the hard ceiling (everything is
denied). A workflow script can then stop cleanly:

```js
const paused = r => JSON.stringify(r ?? '').includes('PAUSED_BY_USAGE_GUARD')
const r = await agent(prompt, {schema})
if (!r || paused(r)) throw new Error('paused by usage guard — resume later with resumeFromRunId')
```

**3. Live numbers while a run is in flight.** A fan-out can move a
window by tens of points between two scheduled probes (one run went
from 39% to 107% inside a 30-minute probe interval and the pause fired
too late). When a workflow is in flight and the snapshot is older than
`workflow_probe_stale_seconds` (default 300), the gate spawns one
background probe — one cheap API call, rate-limited by a stamp file —
so the pause is decided on fresh numbers.

**Burst protection (the 2026-09-20 lesson, twice).** A threshold on the
*current* reading cannot stop a fan-out: six parallel agents took the
5-hour window from 72% past the hard limit in about fifteen minutes,
faster than any probe cadence, and twelve agents died at the API limit
while the gate still judged on a 72% snapshot. So while a workflow is in
flight the gate (a) pauses at `workflow_threshold` (0.85) instead of
`threshold`, (b) pauses on the **projected** reading — current usage plus
the burn rate observed over the last `burn_rate_lookback_seconds` of
snapshots (`state_history.jsonl`, written by every snapshot writer) times
`workflow_pause_lead_seconds` (480) — and (c) probes every
`workflow_probe_stale_seconds` (120). Pausing early is cheap (placeholders,
resume from cache); pausing late loses the phase. The burn rate is measured
only across snapshots of the same limit window, so a reset never yields a
stale or negative rate. Gate-spawned probes log to `probe.log` tagged
`[gate]`, so a silent probe failure is visible.

**Boundary pause (finish what is running, start nothing new).** Reaching
the pause line used to stop every agent at once, so a phase that was
seconds from done was thrown away, resumed from a placeholder, and paid
for twice. The payload has no agent id, but it has a `tool_use_id`, and
that id exists in exactly one transcript: the calling agent's
(`…/subagents/workflows/<run id>/agent-<id>.jsonl` for workflow agents,
`…/subagents/agent-<id>.jsonl` for plain `Agent`-tool subagents). So
while subagents are in flight the gate **attributes** each call by
searching the tail (`attribution_tail_bytes`) of the in-flight agent
transcripts for the id, retrying a couple of times
(`attribution_retries` × `attribution_retry_sleep`) in case the block is
written a moment after the hook fires, and finally checking the parent
transcript. The first moment the pause line is reached with agents in
flight is persisted as a **pause episode** (`pause_episode.json`:
`started_at`, `window`, `resets_at`); it expires when the window resets
or drops back below the line. Then, while the line is reached but every
window is still below `hard_ceiling` (default 0.97):

- a call from an agent that **started before the episode** is *allowed* —
  the agent finishes and its result is cached, so the resume does not
  redo it;
- a call from an agent that **started after the episode** is *denied* with
  a message saying it is a new agent started after the pause line, must
  stop, must **not** call `StructuredOutput` (denied for it too) and must
  end its turn — so it is recorded as failed and simply re-runs on
  resume, instead of leaving a cached placeholder that has to be edited
  out of the script;
- a call the gate cannot attribute, or the parent session's own call,
  keeps the plain protocol above (both roles addressed, `StructuredOutput`
  allowed).

At or above `hard_ceiling` everything except `allow_tools` is denied,
`StructuredOutput` included. The probe keeps refreshing the snapshot
during a boundary pause (the in-flight agents keep burning, and the
ceiling can only bind on fresh numbers). `boundary_pause: false` restores
the all-at-once pause.

Attribution is attempted on every call while subagents are in flight,
not only while paused, and every attempt is logged to `attribution.log`
(bounded at 512 KB), one line per call:

```
2026-09-21T10:12:03 Bash toolu_01Aaaa… hit workflow agent-a0000000000000001.jsonl 1758392419.741 attempts=1 decision=allow
2026-09-21T10:12:05 Read toolu_01Xy… miss - - - attempts=3 decision=deny
```

`hit`/`miss`, the kind (`workflow`, `plain`, `parent`), the agent
transcript's basename, the agent's `started_at` (its transcript's first
entry), how many attempts the hit took, and what the gate did (`allow`,
`allow-inflight`, `deny-new-agent`, `allow-structured-output`, `deny`,
`deny-hard`, `deny-headroom`, `allow-standby` — see *Two accounts* below). Whether the tool_use block is already on
disk when PreToolUse fires is not guaranteed by Claude Code, so this log
is the check: a run with mostly `hit … attempts=1` lines means the
boundary pause works as designed; `miss` lines on subagent calls (or hits
only at `attempts=2+`) mean the block lands late and the retries need
tuning — a miss is always safe, it just falls back to the plain protocol.

**4. Resume points at the interrupted runs.** The parent session's
wind-down message names each in-flight run (id, agents completed, saved
script path) and says to continue with
`Workflow({scriptPath, resumeFromRunId})` after a small edit to each
paused agent's prompt (so its cached placeholder is discarded) — never a
fresh launch. The runs are stored under `workflows` in
`paused_sessions.json`; repeated denials from one session (its own calls
and its subagents') merge into a single entry.

The auto-resume watcher does **not** fork-resume such a session by
default (`auto_resume_with_workflows: "skip"`): `resumeFromRunId` only
works from the session that started the run, so a headless fork could
only relaunch the whole workflow from scratch — and would then run in
parallel with the original session the moment someone returns to it
(observed once: the fork started editing the same files). The session
simply continues, from cache, when it is next used. Set it to `"fork"`
to resume anyway; the addendum above is then part of the resume prompt.

The watcher also never forks a session that **scheduled its own
wake-up**: when the gate lets a `ScheduleWakeup` (or `CronCreate`) call
through for a session that is in `paused_sessions.json`, it marks that
entry `self_scheduled: true` (with `self_scheduled_at` and
`self_scheduled_tool`), and the watcher skips it with a log line saying
so — otherwise the fork and the wake-up would run the same session twice.

**The alarm sleeper.** In the VS Code extension neither `ScheduleWakeup`
nor session cron jobs fire, so a paused session has no way to wake itself
at the reset — except that a *background Bash command ending* does
re-invoke the session. With `alarm_allow` (default true) the gate lets a
paused session run exactly one shape of command and nothing else:

```
# usage-guard-alarm
python3 -c "import time; time.sleep(590); print('alarm')"
```

(marker line, a sleep of at most five hours — one session window; a
background command is not killed by the Bash tool's timeout, measured
with a 15-minute sleep — and an optional fixed print; any other text,
chaining or import fails the match and is denied). It costs no tokens
while sleeping; when it ends the session gets a turn, re-checks the
window and resumes its work, so one alarm sleeping until the reset plus a
minute is enough. Letting it through also marks the session
`self_scheduled`, so the auto-resume watcher does not fork it.
When nothing else will wake a paused parent — the watcher skips it because
workflow runs are in flight, or `auto_resume` is off — its pause message says
so and hands it the exact alarm command, sleeping until 90 s after the last
over-window resets (capped at five hours, with a note to re-arm). Before
2026-09-25 that message promised an automatic resume the watcher would never
perform, and a session with two workflows in flight sat idle for 12 hours. Set
`alarm_allow: false` to switch it off. Added at the owner's request on
2026-09-21 after two resets went unused.

**Which runs count as in flight.** A run's authoritative status is the
`status` field of `<session dir>/workflows/<run id>.json` (`completed`,
`killed`, `failed`, `running`); the journal has no finish marker. A run
whose record says completed/killed/failed is not treated as live,
however fresh its journal looks (one run kept lowering its parent's
pause line to 85% for two hours after it had completed) — with one
exception: a resume with `resumeFromRunId` keeps the run id and does NOT
rewrite the record, so a terminal record only counts while it is at
least as fresh as the run's last transcript write (2 s tolerance);
transcripts written after the record mean the run came back to life. A
run whose record says `running`, or that has no record, is judged by the
journal heuristic: no finish marker and files touched within
`workflow_live_window_seconds`.

Set `debug_payload: true` to append every hook payload's metadata
(never `tool_input`) to `hook_payloads.jsonl` — the quickest way to see
what transcript paths a given Claude Code version sends.

## Two accounts (cswap)

The owner runs two Claude accounts with `cswap auto` (claude-swap): every
60 s it reads each account's usage and, when the **active** account's
binding window reaches `autoswitch.threshold` (90), switches to the account
with the most headroom — one that sits below the threshold and beats the
active account by `autoswitch.hysteresisPct` (10). So "over the limit" is a
property of the active account, not of the owner's capacity. On 2026-09-24
the guard paused a session at 23:13 because account 2 was near its limit;
cswap switched to account 1, which had plenty of room, at 23:17, the guard
never noticed, and the session sat idle for 15 hours.

**What the guard reads** (read-only; `cswap_accounts.py`), under
`cswap_dir` (or the `CLAUDE_USAGE_GUARD_CSWAP_DIR` env var):

| file | fields used |
|---|---|
| `cache/usage.json` (`schemaVersion` 2) | per account: `lastGood.five_hour` / `seven_day` / `scoped[]` (`pct`, `resets_at`), `fetchedAt`, `lastError`, `backoffUntil`, `authDeadStrikes` |
| `sequence.json` | `activeAccountNumber`, `sequence` (rotation), `accounts.<n>.disabled` (`cswap disable`) |
| `autoswitch_state.json` | `lastSwitchAt`, `quarantine` |
| `settings.json` | `autoswitch.threshold`, `.hysteresisPct`, `.model` (absent = 90 / 10 / none, cswap's defaults) |

Credentials and configs are never opened. Probe snapshots are stamped with
the account that was active when the probe ran (`cswap_account` in
`state.json`), and a probe does not merge windows left by another account.

**Decision rules**

1. **Standby.** The active account's reading is over the pause line
   (normal or projected) but below `hard_ceiling`, cswap's readings of the
   active account and of the candidate are at most `cswap_max_age_seconds`
   old, and some **other** account — in cswap's rotation, not disabled, not
   quarantined, no `lastError` / live `backoffUntil` / dead credentials — has
   every window cswap decides on (5h, 7d, plus each per-model window named in
   `autoswitch.model`) below cswap's `threshold − hysteresis` (80): the call is
   **allowed** (cswap switches within its interval). Logged as
   `allow-standby` in `cswap.log` (with both accounts' readings) and in
   `attribution.log`; any pause episode is cleared; a probe refresh is spawned
   through the usual rate-limited path (workflow or not, once the snapshot
   is older than `workflow_probe_stale_seconds`).
2. **Hard ceiling unchanged.** At/above `hard_ceiling` everything is denied
   as before, even with a standby; the message then says cswap is about to
   switch, and the alarm for a parent nothing else wakes sleeps ~3.5 minutes,
   not until the reset.
3. **Snapshot from the previous account.** When cswap's `lastSwitchAt` is
   newer than `state.json`'s `captured_at`, or the snapshot is stamped with an
   account that is no longer active, the pause is judged on cswap's fresh
   reading of the account active now, and a probe is spawned whatever the
   snapshot's age.
4. **No cswap** — `cswap_aware: false`, files missing, unparsable, of another
   schema, or readings older than `cswap_max_age_seconds` — means exactly the
   one-account behaviour.
5. **All accounts full.** The pause stands; the message names every
   account's over windows and when the **first** account frees (per account
   the latest reset among its over windows; the earliest of those), and the
   alarm sleeps until then + 90 s (capped at five hours as before).
6. **Workflow launch headroom.** A launch that would be refused for lack of
   headroom is allowed while a standby exists (logged `allow-standby-launch`).
7. **Resume watcher.** `window_still_over` applies rules 1 and 3: a paused
   session is resumed as soon as the gate would let it work (standby exists or
   cswap has switched to an account under the line), not at the old account's
   reset.

Per-model limits: cswap folds a per-model weekly window (e.g. Fable) into
its switch decision **only** when `autoswitch.model` names it; unset, a
Fable-exhausted account whose 5h/7d windows have room is never switched away
from. `cswap config set autoswitch.model Fable` (or `all`) changes that; the
guard follows the same setting when judging a standby.

## Never idle: sentinel, room per scope, guard-driven switch, batches

**Why.** On 2026-10-11 three idles cost 3 h 45 min, 70 min and 7 h 13 min
with an account that had room (run record
of that day: forensics, design, critic,
build): nothing woke the parent after its agents died on a limit; the one
turn it got ran on the exhausted **active** account and died; the guard
paused on a Fable-scope 100% and on a weekly 88% seven hours before its
reset while cswap would not switch; fan-outs of 6-7 Fable agents emptied a
five-hour window before one phase finished; finished results were refused at
the hard ceiling.

**Switch.** `"never_idle": true` in `config.json`
(`install_never_idle.py --install`). Off (the code default), the gate keeps
the rules above, plus two unconditional fixes: at the hard ceiling a
finished `StructuredOutput` of an agent that was already running - or of a
call the gate cannot attribute - is **kept** (only an agent identified as
started after the pause is refused); and the pause text promises an
auto-resume fork only when the watcher will really fork the session (never
for a session that self-scheduled, had workflows, or uses a sentinel - one
rule, `sentinels.watcher_skip_reason`, for the gate and the watcher). With
never_idle on, a paused session that can arm a sentinel is never registered
for the watcher at all: its pause text hands it the `--paused` arm (the
sentinel judges per model scope; the watcher's predicate cannot see a scoped
allowance and forked a session paused on its Fable allowance straight into
the same wall - verification round 2).

### The chain, with never_idle on

1. **The sentinel** (`run_sentinel.py`): a zero-token background process the
   session starts BEFORE a `Workflow` call - the gate refuses the call
   without one and hands over the exact arm call:
   one Bash call with `run_in_background: true`, the description
   `usage-guard sentinel: when it completes, Read its output file and do what it says`,
   and the command
   `# usage-guard-sentinel` + newline +
   `python3 <package>/run_sentinel.py --session <id> --session-dir <dir> [--resume <run id>]... [--launch <workflow script>]... [--paused]`.
   The gate checks every part (own session id and dir, the package's script,
   background, the description, that each `--resume` run exists, that each
   `--launch` names an existing `.js` file, called by
   the parent, nothing appended, paths free of spaces and shell characters -
   `$(...)/..` would still resolve to the right path) and allows it in any
   state, paused included. A session whose dir or package path cannot be
   written in that shape is told so, with the owner's way out
   (`"sentinel_required_for": []`), instead of an arm call it can never make.
   A background command's exit is the only thing that reliably gives an idle
   session a turn, and the session then sees only
   `Background command "<description>" completed` - so the description tells
   it to Read the output file, which is the sentinel's report.
   With `sentinel_backstop` on (the default) a `Workflow` call also needs the
   session's **backstop** - the same shape with `--backstop` (rule 7); one
   refusal hands over both arm calls.
2. **When it exits.** Only when (a) there is something to do:
   - a run of the session ended `failed` / `killed`, or vanished: no record
     and its host gone - the Claude Code process it ran in has exited, or the
     machine booted after its last write - at once (owner, 2026-10-28; never
     while that process lives); for a run with no recorded host, no record,
     nothing written for `sentinel_stale_run_seconds` (2 h) AND a limit event
     in it (an agent died on a usage limit) or a pause episode that explains
     its silence (one of a window that binds the run's unfinished work, started
     by its last write - not, say, a Fable-weekly episode for an Opus run). A
     run that only went quiet - an agent inside one long tool call writes
     nothing until the call returns - is still running: the sentinel watches
     it, and the gate refuses its resume (a second copy of the same run)
     naming its last write and open tool call, until that window has passed;
   - a run `completed` and the parent's own turn on its Workflow notification
     died (an API-error entry) or never came (no entry within
     `sentinel_completed_grace_seconds`, 300) - judged from the transcript's
     entries, never its file time: a dead turn writes too;
   - the session's own last turn died on a usage limit;
   - the gate refused the session's parent for room or one-run
     (`sentinels/<id>.denied.json`) - and the gate has not let a call of the
     parent through since (`cleared_at`: it works again; the refused turn's
     own reply makes no call, so it still counts as stuck);
   - it was armed with `--paused` / `--resume` - a `--paused` arm ends once the
     gate lets a call of the parent through after it (`sentinels/<id>.paused.json`
     `cleared_at`: the owner continued, the pause is over);
   - it was armed with `--launch <workflow script>`: a NEW workflow queued for
     the first room (e.g. the next reset). The session's own work does not end
     it (2026-11-01: a `--paused` arm made for this was cleared by the session's
     next call and nothing woke it at the 23:00 reset); a run of the session
     started after the arm does. Judged like a fresh `Workflow` call (the
     parent's model and every model the script pins); the report names the
     script and the `Workflow` call. `room.py` shows each sentinel's
     `waiting for:` - `nothing` means it will wake nobody.

   A run that runs again (resumed meanwhile) drops every reason tied to its
   earlier end, and a working turn cancels a dead-turn reason. (b) No run of
   the session is still in flight (its end is the event), and the session is
   quiet: its transcript unwritten for `sentinel_quiet_seconds` (90) - a
   session that is writing is awake, e.g. the very turn that armed the
   sentinel with `--resume` and is about to resume the run. Only the wake-up
   waits for a quiet session: when the room is on another account, the
   sentinel asks for that switch at once, writing session or not, so a
   resume from the turn that is writing finds the account already switched
   (2026-11-30: the parent, mid-turn since before a reset, resumed a run on
   the account still at its research cap and was refused). What the arm
   itself carries (`--resume`, `--launch`, `--paused`) is judged only
   `sentinel_arm_hold_seconds` (120) after the arm, and a `Workflow` call of
   the session the gate just allowed (its claim, rule 5) counts as a run in
   flight. (c) The
   **active** account has room for at least ONE reason, each judged on its
   own: a run on the parent's model plus the run's **unfinished work** (the
   models of the agents a resume runs again - from their transcripts' `model`
   attachment, which names the model even of an agent that died before its
   first turn - not every model its script pins; a run with nothing
   unfinished adds no model, and its next step is judged by its own model
   at its first tool call), anything else on the
   parent's model - `scopes.verdict()`, the one predicate the gate decides
   every call with, in the same switching mode. One run that cannot resume no
   longer holds back another that can (2026-10-11 07:11: wf39's Opus build
   waited 2 h 41 min for Fable room). Room only elsewhere: it asks for a
   switch (again after `guard_switch_retry_seconds` while it has not landed)
   and waits until it lands plus `sentinel_pickup_seconds`. With guard
   switching off or held after a fight, cswap's own standby counts as room
   below the hard ceiling, exactly as the gate then lets the work run while
   cswap switches. No room anywhere: it keeps polling (heartbeat on), so the
   first reset of any account wakes it. (d) One probe confirms the room, and
   no run of the session started meanwhile. The probe is not a single point
   of failure: a probe whose CLI call worked (exit 0) but carried no
   rate-limit event the parser knows (a CLI output change) wakes the session
   at once on the room the other readings show; probes that fail otherwise
   (timeout, an error exit) wake it once `sentinel_probe_fail_exit_count` (3)
   have failed in a row over `sentinel_probe_fail_exit_seconds` (600) while
   cswap's reading of the active account is fresh and shows room. The room is
   judged on the NEWER of the guard's snapshot and cswap's fresh reading of
   the active account (rule 3: a probe that cannot be read freezes the
   snapshot). Such a report's first line says so, names the reading the room
   was judged on, and ends "this turn may die - the backstop wakes you again";
   a blind probe is kept in `probe_blind.json` (cleared by the next readable
   probe) and reported by `idle_check.py`.

   The report says what ended and why - from the transcripts' `apiError` /
   `rate_limit_info`, never the CLI's headline ("monthly spend limit" was a
   five-hour window or the weekly Fable allowance; no money cap) - what can go
   now and what waits (and why), the room per account per scope, and the
   exact NEXT calls: arm the next sentinel with `--resume` for every run still
   to resume (the one resumed now runs, its end is the next event; the
   sentinel waits for the others), the backstop if none is live,
   `room.py --batch`, and
   `Workflow({scriptPath, resumeFromRunId, args: {batch}})` for each run that
   can go now - one at a time, the owner's order decides which. It exits 3
   (orphaned) when the session's process is gone; a second arm hands its
   request to the live sentinel; an arm replaces a sentinel whose heartbeat
   is stale or whose session process is gone (VS Code reload, crashed CLI:
   its exit would wake nobody, and the gate does not count it as live) -
   SIGTERM, only if that pid really runs `run_sentinel.py`.
3. **Room per model scope and per window age** (`scopes.py`). A window binds
   a model only when it applies: `seven_day_fable` (cswap's scoped reading,
   for every account, the active one included) binds Fable work only. A
   weekly window that resets within `weekly_near_reset_hours` (12) is not
   scarce: no pause line, no launch floor, only the hard ceiling (its points
   expire anyway). A scarce weekly window keeps a **reserve** for the owner:
   autonomous work - a workflow in flight, or a Workflow launch - stops at
   `weekly_reserve` (75%), and its switch targets must sit below 72%; the
   parent's own work with no run in flight keeps the pause line (2026-10-14:
   "I don't want limits to burn almost entirely").
   **The research cap** (`autonomous_cap`, owner 2026-10-29: "always maximize
   windows usage for research work, while leaving 5% for other day to day chats
   (must be highly reliable cap)", on both accounts, "the switch between
   accounts should progress smoothly up until exhaustion") replaces the reserve
   and the launch floor for autonomous work when it is set (live: 95%, with
   `threshold` and `hard_ceiling` 1.0, so the owner's own chats run to the real
   limit). Autonomous work stops for good on any window of the active account
   at the cap less `autonomous_cap_margin_points` (94%), on the projected
   reading, near a weekly reset or not; it switches at the workflow line (93%)
   when another account has room. A new workflow agent's FIRST tool call is its
   admission (`gate._admission`): it starts when the active account keeps room
   under the cap for it and its run's agents in flight before it, at
   `batch_agent_*` points each (`scopes.room_for`; on an account with a bigger
   plan, those points over its `account_plan_scale`, and the full cost when the
   window's account is unknown) - else the guard switches to
   an account where they all fit - else it is refused and its run frozen from
   just before its start (it re-runs on resume). A launch or resume needs room
   for one agent on some account, a switch target room for the agents it takes
   over, and `room.py --batch` is what fits under the cap; the sentinel wakes on
   the same predicate, so no wake meets a refusal.

   **A cap per account** (`account_autonomous_cap`, since 2026-12-05: one
   account may work further than the others):
   `{"2": 0.97}` judges every window of account 2 - stop, admission, launch,
   switch target, `room.py --batch` - against 97% less the margin (96%), while
   other accounts keep `autonomous_cap` (`scopes.cap_pct(cfg, account)`).
   It never turns the cap on or off; an unlisted account, a window whose
   account is unknown, or a value that is not a number above 0 and at most 1
   gets the global cap. The messages name the cap that was applied.

   **A run stop per account** (`account_workflow_threshold`, since
   2026-12-06): the workflow
   line - where a session with a run in flight pauses, new agents are refused
   and the guard looks for another account - is `workflow_threshold` (93%)
   for every account not listed, and the listed share for one that is
   (`{"2": 0.97}`: account 2 pauses at 97%). Every judgement takes the stop of the
   account it judges: the window's own account, a switch target's, the active
   account's on the pause path (`scopes.line_pct(cfg, in_flight, account)`,
   `account_stops.run_stop`). Work whose account is unknown (no cswap view, a
   snapshot of a superseded account, windows of two accounts) takes the LOWEST
   of `workflow_threshold` and every valid listed value, so not knowing the
   account never loosens anything. A value that is not a number above 0 and at
   most 1 (a bool, a string, NaN, 0, above 1) is ignored (one validator,
   `account_stops.account_share`, for this key and `account_autonomous_cap`).
   The stop never rises above `threshold`, and the research cap still stops
   autonomous work where it is lower: with the cap at 97 (96% after the margin)
   and the stop at 97, that account's run stops at 96%. `room.py` prints each
   account's stop and cap.

   Both helpers live in `account_stops.py`, a module that imports nothing of
   this folder, so `guard_common.py` and `scopes.py` each run beside an older
   or newer copy of the other while an install replaces the files one by one
   (new files are copied first). A caller hands the account only to a function
   that takes it (`account_stops.takes_account`): beside an older callee it
   judges as that callee always did.

   Whose call it is: the CLI
   tags a subagent's call with `agent_id`, the parent's with none, and writes
   the parent's tool_use to its transcript only after the hook, so a call no
   agent transcript holds that names no agent is the parent's
   (`scopes.is_parent_call`; 2026-10-14 the Opus parent was refused three
   times as "model unknown" over a spent Fable weekly). Unknown model (a call
   naming an agent no transcript holds) = every scope binds. The active account's five-hour and weekly windows come from
   the newer of the guard's snapshot (the probe, its only feed here, writes it
   only on success) and cswap's fresh reading of that account - a probe that
   cannot be read used to freeze the snapshot for up to a day, and a launch
   passed at a real 99 %. The parent's model is its latest real turn or `model`
   attachment (a `/model` change counts before the next turn), read further
   back than the 256 KB tail when a stretch of tool output hides it. A death
   on a model's weekly allowance (`model_requires_usage_credits`) is recorded
   ONCE (by transcript and time, `scope_deaths_noted.json`) on the account
   that made the call: the latest `credential_org` before it however far back
   (the CLI writes one per agent start and account switch, often 1 MB back),
   else the account active at the death's time (the last guard switch's and
   the daemon's last switch's from/to) - never the account active when it is
   noted, which after the sentinel's switch was the account with room. It
   counts that allowance as used up on
   that account until a cswap reading fetched after the death, or its reset
   (`scope_deaths.json`): with `cswap auto` down, an older reading of 60% no
   longer wakes the session into the wall its run just died on; a second
   death within the hour holds it for an hour whatever the readings say (a
   reading that disagreed with the API once is not trusted twice). Without a
   death, a stale scoped reading is used as the last one known (and the texts
   say it is stale).
4. **The guard switches** (`guard_switch.py`). Over the line (or the launch
   floor) with another account that has room for **every model in use** -
   the caller's, the parent's, each in-flight agent's, because a switch moves
   all of them - the gate spawns the switch helper (`cswap switch N --json`,
   detached; the hook has 10 s) and allows the call. A target must sit below
   every bar the switch lifts (five_hour < 80, scarce weekly < 85 and below
   the pause line − 3, near-reset weekly < hard − 10), on a fresh reading,
   and below the **running** cswap daemon's threshold on its model set, or
   the daemon would switch straight back. At the line, not at the batch
   boundary: in-flight agents survive the switch (a cold cache) instead of
   dying at the hard ceiling, and credential pickup takes 40 s - 6 min, too
   long to switch late. One switch per `guard_switch_cooldown_seconds`; a
   failed `cswap switch` is retried no sooner than `guard_switch_retry_seconds`
   (`failed_at` in `switch_state.json`), not on every call; if
   the active account goes back while the target still had room, the daemon
   runs other settings than assumed: `switch_fight.json`, guard switching
   held for `guard_switch_fight_hold_seconds` (cswap's own rule applies),
   and every decision says so. Only the sentinel, choosing where a resume
   goes, may also switch to an account whose scarce weekly windows sit below
   the workflow line (rule 5's band) when none clears the bars - the switch
   lands before the session wakes; the gate never switches there with work
   in flight.
5. **Bursts.** One workflow run at a time, machine-wide (every session that
   armed a sentinel; in flight = its journals and transcripts, never the
   registry's word): a run counts while it writes, and also while it may still
   be running - no end record and (an agent inside a long tool call writes
   nothing until it returns) decided by the process the run lives in, not by a
   clock (owner, 2026-10-28): the gate records each run's host - the Claude
   Code process that made the `Workflow` call, with its start time
   (`run_hosts.json`) - and a run with no end that last wrote before the
   machine booted, or whose host is gone (or whose pid now belongs to another
   process), is dead at once; one whose host is alive may still be running
   however quiet it is; only a run with no recorded host falls back to
   `sentinel_stale_run_seconds`; in this session or any other, unless
   the registry shows that session's process gone; a refusal names the run,
   its session, the sentinel pid and when the block lifts by itself. A `Workflow` call the gate allowed is
   **claimed** under a lock (`workflow_claims.json`) and counts as in flight
   until a run of its session shows activity after it, its tool result says
   it failed to launch, or `workflow_claim_seconds` (120) pass - so two
   `Workflow` calls in one message cannot both start. At most
   `max_agents_in_flight` (4) agents of the session's runs, ranked by start
   time and, for agents started in the same millisecond (a phase starts at
   once), by launch order (the journal's); an agent beyond it is refused on
   its calls (no StructuredOutput; it re-runs on resume). Resumes pass the
   launch floor like launches (a refusal leaves the denial marker, so the
   sentinel wakes the session when the resume can pass) - except that a
   scarce WEEKLY window between the floor and the workflow line still lets a
   `Workflow` call through when no account has more room
   (`weekly_launch_to_line`, `allow-weekly-to-line`): one batch (a weekly
   window moves ~3.5 points per agent); the line still binds every call. The
   five-hour floor stays (an agent takes ~25 five-hour points). A run the gate
   lets through with a batch - the band's one batch (`room.py --batch`), or
   the call's own `args.batch`, the smaller - runs at most that many agents at
   once until it ends (`run_batches.json`; its agents beyond it are refused
   like those beyond the cap), so "one batch" is a rule, not a habit. These checks -
   the run freeze, the batch cap, the sentinel, one run at a time - bind in
   EVERY state, over the line with a switch target and at the boundary pause
   included.
6. **A limit pauses a phase, never thins it.** After a limit event in a run -
   one of its agents died on `usage_limit_reached` /
   `model_requires_usage_credits`, or the gate refused one of its agents
   (boundary, batch, hard ceiling) - every agent of that run that starts
   later is refused until the run has ended and been resumed
   (`run_freeze.json`; the run's incarnation starts when it resumes after
   its record, or when the gate let through the resume that launched it,
   `run_hosts.json`, whichever is later: a host that dies mid-run writes no
   record, and its agents - no journal result - must not count in flight or
   freeze the next resume, 2026-10-29). A script that retries a dead Fable agent on the session model
   (the "(session model)" pattern) cannot thin the phase any more. Pause
   episodes are kept per window: an Opus call below its own line no longer
   ends the episode a Fable allowance at its line started (which let a Fable
   agent started after that line pass as already running).
7. **The backstop** (`run_sentinel.py --backstop`, `<id>.backstop.json`). A
   sentinel's exit is spent once: when the turn it gives dies (the session had
   not picked up the switched account yet - 40 s to 6 min seen - or an API
   error) or never comes, nothing re-arms. The backstop is a second
   zero-token process, armed once, that outlives the sentinel's wake-ups:
   when the sentinel woke the session (or crashed) and the session has had no
   usable turn since - the turn died, or none came within
   `backstop_grace_seconds` (300) - it waits until `backstop_settle_seconds`
   (360) after that wake-up and for room, probes, and wakes the session once
   more, pointing it at the sentinel's report. A re-armed sentinel or a usable
   turn settles it; it then stays armed.

### What the parent runs

```bash
python3 claude-usage-guard/room.py                 # accounts, room per scope, cswap mode, sentinels, last switch
python3 claude-usage-guard/room.py --batch         # first line: agents per batch -> args.batch (--stages N for a pipeline); never 0, so not a go by itself:
                                                   # a last line "NO ROOM on the active account ..." means a launch or resume now is refused (and says what to wait for)
python3 claude-usage-guard/room.py --explain <run id> --session-dir <dir>   # why a run ended, from its transcripts
python3 claude-usage-guard/room.py --sentinels [--clear-dead]   # sentinels and backstops
python3 claude-usage-guard/room.py --lint <workflow.js>   # flags soft( and "(session model)"
```

Before the first `Workflow` call of a session: arm the sentinel and the
backstop (two background Bash calls, the shapes the gate's refusal hands
over). After a wake-up: Read the output file and follow its NEXT steps - arm
the sentinel again (with `--resume` for every run still to resume), resume
ONE run. The backstop stays armed; re-arm it only after it has woken the
session (its own report says so).

Workflow scripts: fan out in batches of `args.batch`; when an agent returns
nothing or a `PAUSED_BY_USAGE_GUARD` placeholder, throw (the run fails fast
and resumes from cache); never re-run a failed agent on another model.

### The cswap daemon: compat and target

The guard switches only onto an account the running `cswap auto` will not
leave, and the daemon reads `settings.json` once, at start. With
`autoswitch.model = Fable` and threshold 90 (**compat**), an account whose
Fable allowance is used up stays no target even for Opus work - the deny
texts name the room and the owner action. `install_never_idle.py
--apply-cswap` records the running daemon's settings in
`<guard dir>/cswap_daemon.json` (the guard keeps using them) and sets
threshold to the hard ceiling, at most 99 (cswap's range; the daemon becomes
the at-limit backstop, and under the research cap it never moves research
off an account the guard chose) and unsets `autoswitch.model`; after the owner restarts `cswap auto`,
`--daemon-restarted` confirms it from `ps` and drops the file (**target**).

### Files (guard dir)

`sentinels/<id>.json` (registry; never deleted - the watcher never forks a
session that ever armed one), `sentinels/<id>.backstop.json`,
`sentinels/<id>.denied.json`, `sentinels/<id>.paused.json`, `sentinels/<id>.requests.jsonl`,
`sentinels/<id>.report.txt`, `sentinels/<id>.backstop-report.txt`,
`sentinel.log`, `never_idle.log` (every non-plain never-idle decision),
`switch_state.json`, `switch.pending`, `switch.lock`, `switch.log`,
`switch_fight.json`, `run_freeze.json`, `scope_deaths.json`,
`scope_deaths_noted.json` (each recorded death once, with its account),
`run_batches.json` (a run's batch), `workflow_claims.json` (+ `.lock`),
`probe_blind.json` (a blind probe, until a readable one), `pause_episode.json` (one episode per
window under `windows`; its top-level fields are the earliest, the shape
the plain path reads), `cswap_daemon.json`, `idle_check_state.json`. `attribution.log` keeps 20 000 lines / 8 MB with
never_idle on (was 1 500 / 512 KB; the night's lines were gone by noon).

### Configuration (never-idle keys; defaults in `never_idle.py`)

| key | default | meaning |
|---|---|---|
| `never_idle` | `false` | the switch for everything in this section |
| `sentinel_required_for` | `["Workflow"]` | tools that need a live sentinel of the calling session |
| `sentinel_stale_seconds` / `sentinel_poll_seconds` | `180` / `30` | heartbeat age that counts as dead / the sentinel's poll |
| `sentinel_pickup_seconds` | `90` | after a switch lands, wait this long before the probe |
| `sentinel_probe_backoff_seconds` | `300` | a probe that did not confirm room is not repeated sooner |
| `sentinel_probe_fail_exit_count` / `sentinel_probe_fail_exit_seconds` | `3` / `600` | probes failing in a row this many times over this long wake the session anyway when cswap's reading is fresh and the newer reading shows room (a blind probe - exit 0, no reading - wakes at once) |
| `sentinel_stale_run_seconds` | `7200` | only for a run whose host process is unknown (no `run_hosts.json` row): quiet this long with a limit event in it (or a pause episode of a window its work draws on), it has ended; before that, or with no such event, it may still be running: watched, its resume refused, and no other run starts or resumes in any session (unless that session's process is gone). A run that last wrote before the machine booted, or whose recorded host is gone, is dead at once; one whose host lives is running however quiet |
| `sentinel_completed_grace_seconds` | `300` | how long a completed run waits for the parent's own turn on the Workflow notification to write before it counts as unseen |
| `sentinel_arm_grace_seconds` | `1.5` | the gate waits this long for a just-armed sentinel |
| `sentinel_quiet_seconds` | `90` | a session whose transcript was written this recently is awake: no wake-up yet (a switch to the account with room is still asked for at once) |
| `sentinel_arm_hold_seconds` | `120` | what the arm itself carries (`--resume`, `--paused`) is judged only this long after the arm: the turn that armed it acts on it first |
| `sentinel_backstop` / `backstop_grace_seconds` / `backstop_settle_seconds` | `true` / `300` / `360` | a Workflow call needs the backstop too; a wake-up with no turn at all counts as failed after the grace; the second wake-up comes no sooner than the settle after the first |
| `sentinel_require_background`, `sentinel_require_description`, `sentinel_description` | `true`, `true`, the text above | the arm call's fixed parts; if a real arm carrying them is refused, the refusal lists the keys the hook saw - set the two `require` keys false |
| `one_run_at_a_time` | `true` | no Workflow call while any run is in flight or may still be running |
| `max_runs_at_a_time` | `1` | with `one_run_at_a_time` on: how many runs may be in flight machine-wide, still one per session. `1` is one run at a time. With `2`, a second chat starts its run next to the first one's; the third waits. The runs share the windows: an agent's admission keeps room for the agents in flight in every session, and each run keeps its own `max_agents_in_flight` |
| `workflow_claim_seconds` | `120` | an allowed Workflow call counts as a run in flight until its run writes, its launch fails, or this passes |
| `max_agents_in_flight` | `4` | agents per session at once (`0` = no cap) |
| `freeze_run_on_limit` | `true` | the run freeze of rule 6 |
| `weekly_near_reset_hours` | `12` | a weekly window this close to its reset is not scarce |
| `weekly_reserve` | `0.75` | autonomous work (a workflow in flight, or a Workflow launch) stops at this share of a scarce weekly window, and a switch target for it must sit 3 points below; the parent's own work with no run in flight keeps the pause line (`0` = off) |
| `weekly_launch_to_line` | `true` | a scarce weekly between the launch floor and the workflow line is room for one batch when no account has more (`false`: the floor binds every scarce window) |
| `autonomous_cap` / `autonomous_cap_margin_points` | `0` / `1.0` | the research cap of rule 3: autonomous work stops for good on any window at the cap less the margin, and starts an agent only where it fits (`0` = off; live 0.95) |
| `account_autonomous_cap` | `{}` | research cap share per cswap account (`{"2": 0.97}`: account 2 stops at 96%); unlisted, unknown or not a number above 0 and at most 1 = `autonomous_cap`; never turns the cap on or off |
| `standby_five_hour_max` / `standby_weekly_max` / `standby_nonscarce_margin` | `80` / `85` / `10` | switch-target bars |
| `guard_switch` | `true` | the guard switches itself (`false` = cswap's own switch, the rule above) |
| `guard_switch_cooldown_seconds` / `_fight_seconds` / `_fight_hold_seconds` | `180` / `300` / `1800` | switch rate, reversal watch, hold after a fight |
| `guard_switch_retry_seconds` | `60` | after a failed `cswap switch`, the next switch is asked for no sooner (the gate's and the sentinel's requests alike) |
| `cswap_bin` | `~/.local/bin/cswap` (absolute) | the CLI the helper runs |
| `batch_agent_five_hour_points` / `batch_agent_weekly_points` | `25` / `3.5` | per-agent cost behind `room.py --batch` and the research cap's admission |
| `account_plan_scale` | `{}` | plan size per cswap account (`{"2": 2.0}`: one agent costs half the points on account 2's windows); unlisted, unknown or not a positive number = 1 |
| `accounts_without_five_hour` | `[]` | cswap accounts whose plan has no five-hour limit (`["2"]`: one plan has none since 2026-11-30). Their reading is complete with the weekly window alone, so they can be a switch target and their weekly reset counts for "room returns"; any other account's reading without `five_hour` stays incomplete (fail closed). Without it such an account showed "no room" at 0% used and no work ever moved to it |

### Install, check, swap, roll back

```bash
python3 claude-usage-guard/install_never_idle.py --install     # never_idle on, sentinels/ (--dry-run to preview)
python3 claude-usage-guard/install_never_idle.py --check       # modules compile under /usr/bin/python3, gate has the path, config, cswap mode
python3 claude-usage-guard/install_never_idle.py --swap        # scratch working copies -> package (base-checked, compiled, gate last)
python3 claude-usage-guard/install_never_idle.py --rollback    # the backups back (gate first); new versions return to scratch
python3 claude-usage-guard/install_never_idle.py --apply-cswap # then the owner restarts cswap auto; then --daemon-restarted
python3 claude-usage-guard/install_never_idle.py --with-check  # writes the idle-check launchd agent (not loaded)
```

`idle_check.py` (every 5 min under launchd, optional) notifies when the chain
still breaks: a dead sentinel while a run is in flight, a dead sentinel after
which a run of its session ended or the session's turn died on a limit with
no working turn since, a wait for room longer than 6 h, a wake-up after which
the session had no working turn (an API-error entry is a dead turn, not
activity), a probe the parser cannot read (a CLI output change, seen within
24 h).

### Tests and the drill

`tests/test_never_idle_*.py` (the lab: `tests/never_idle_lab.py`) run the
real entrypoints against scratch guard/cswap dirs with fake `cswap`,
`claude`, `ps`/`pgrep` and `osascript` executables - the only boundaries
faked; `tests/test_never_idle_r1_*.py` (lab: `tests/never_idle_r1_lab.py`)
hold the fixes of verification round 1, `tests/test_never_idle_r2_*.py`
(lab: `tests/never_idle_r2_lab.py`) those of round 2 (fix round 3: the
bounded probe, quiet runs, deaths recorded once on the calling account, the
plain session's `--paused` arm, a run's batch, the failed-switch retry),
`tests/test_never_idle_r3_*.py` those of round 3 (fix round 4: the newer
reading of the active account decides, one run at a time sees a quiet run
of any session, only a relevant episode ends a quiet run, the `--paused`
want ends when the session works again, the outside check reports a blind
probe).
`never_idle_drill.py --scratch DIR`
runs twelve end-to-end scenarios (the trap, a switch and its cooldown, a
daemon fight, the sentinel and backstop requirement and one run at a time,
the batch cap, results at the hard ceiling, a wake with a switch where the
drill acts as the parent and follows the report, all accounts exhausted
until the first reset, the messages, every module under the hook's python,
2026-10-11 07:11 with two runs, a dead wake-up turn caught by the
backstop); `--real-check` adds a
read-only check on the real cswap files and a copied real run (one real
probe; it cannot switch: `guard_switch` off and a fake `cswap`).

## Remote Control after an account switch

**The problem.** Remote Control is the link that lets you drive a Claude
Code session from your phone or claude.ai. When `cswap auto` switches the
signed-in account, every running session drops that link
(`State change: failed — signed-in claude.ai account or organization
changed on this machine — run /remote-control ...`), and nothing in Claude
Code starts it again. The fix below makes it come back by itself, on
whichever account is active after the switch (a session that was persisted
on the other account is reattached when that account is active again; on
the other account you get a fresh session for that stretch).

### What runs

| what | for | how it brings Remote Control back | started by |
|---|---|---|---|
| `rc_reconnect.py` | Claude Code in **VS Code** (what you use) | a settings flip the extension itself reacts to | launchd agent `com.claude-usage-guard.rc-reconnect` (always) |
| `rc_watcher.py` | Claude Code in a **terminal inside tmux** (`tmux -L claude`) | types `/remote-control`, only on proof the session is disconnected | launchd agent `com.claude-usage-guard.rc-watcher` (only with `--with-terminal`) |

**How `rc_reconnect.py` does it.** The VS Code extension watches
`~/.claude/settings.json`; when `remoteControlAtStartup` goes from absent to
`true` it turns Remote Control on for every Claude tab whose Remote Control
is disconnected or in error — the same code as your click on the toggle. So,
about 35 s after every switch (a running session may keep the old login for
~30 s), the agent removes that one key, waits 3 s (the extension reads the
file 200 ms after its watcher delivers the change, ~0.8 s after a write on
10-10; the second try waits 6 s), and puts it back as `true` at the same
place. Nothing is typed, no session is restarted, nothing else in the file
changes. Each window's CLI logs when it saw the file change; the agent logs
that delay as evidence the write arrived.

- **Switch detection:** cswap's `sequence.json` (`activeAccountNumber`, read
  every 2 s), counted at once when `~/.claude.json` shows the same account,
  and after 10 s when it does not (cswap writes `~/.claude.json` first and
  `sequence.json` last, so a changed `sequence.json` is a finished switch; on
  this Mac a window's own long-lived Claude Code wrote the old `oauthAccount`
  back ~2 s after the switch of 10-12 23:36 — the one write-back that
  persisted of the 16 switches `claude-swap.log` shows since 10-03, each of
  the others found the file on cswap's account at the next switch — and the
  file then disagreed for hours, so `~/.claude.json` is a cross-check: a
  disagreement is a log note, shown by `--check` and `--self-test`, never a
  reason to stop acting). It is a problem (alert, `/fail`) only when the CLIs
  log an account change that cswap did not make, within 10 s
  (`--confirm-account-seconds`) of `~/.claude.json` moving to an account
  cswap does not show (a cswap switch cut short between its two writes, a
  `/login` into the other account by hand): the window is re-armed on the
  account the login moved to, and the problem stays until cswap records a
  switch (`cswap switch`, cswap auto or the guard; a switch to the account
  cswap already shows counts, it restamps `sequence.json`) — not merely
  until the two files agree, since a window's CLI writing its old account
  back makes them agree within seconds while the login stays moved. The
  agent must see the file on the other account at one of its 2 s polls; a
  login change whose file move is written back before that is not told. An
  account-change stop long after the file
  moved (an old copy written back hours ago) is re-armed under cswap's
  account, with no alarm. Whatever `~/.claude.json` shows, a window that was
  up on the old account is expected to log a stop at a switch (the CLIs
  follow the login, not that file). A switch is dated by cswap's own `lastUpdated` stamp (when at
  most 60 s old), not by the poll that saw it (a tab that reloads right at the
  switch connects on the new account and owes nothing); the 35 s settle still
  runs from the agent's own sight of the switch, so a stale stamp can never
  make the flip run before the stops are logged. A window whose own log shows its Remote
  Control stopped by an account change nobody handled (the agent started
  late, the Mac slept through a switch) is re-armed too. A newer switch
  replaces a running one; the windows the replaced switch had to stop are
  still expected to log a stop (a switch and back inside the 35 s settle with
  reworded stop lines is caught, not reported `up`).
- **What a switch re-arms:** every Remote Control session the switch stopped;
  a window that was already down for another reason (the network dropped it
  before the switch; not a broken `/login`, not your toggle-off), since the
  flip turns error channels on too; a window that was up before the switch
  but logged no stop the agent can read (a Claude Code update reworded its
  lines: one alert, re-armed anyway); and a live VS Code session whose window
  log cannot be found (flipped for, never proven: it stays a problem).
- **Which window holds which session:** the session registry
  (`~/.claude/sessions/<pid>.json`; an entry whose `startedAt` is more than
  5 min before its pid's process started is a dead session's leftover, the
  pid reused, and is skipped) against each window's log: the session id of a
  resumed session, the CLI's pid in its temp-file names (`Writing to temp
  file: ….tmp.<pid>.<12 hex characters>`, only lines written since the
  session started), the working directory in a spawn line, or a session of
  the same folder already found. Extension 2.1.292+ blank the session id in
  the webview's messages, and a busy window rotates its launch lines out
  within a day; its CLI keeps writing temp files, so the agent, `--self-test`
  and the drill find it after a restart too.
- **A window no registered session maps to:** a window log written by a live
  Claude Code process (its temp-file pid, started before it wrote there) that
  no registered VS Code session maps to means the registry changed under the
  agent (a Claude Code update renamed the `entrypoint` or `kind`, or moved
  the registry). The window is watched, re-armed and proven from its log like
  any other, and is a problem (alert, `/fail`, `--check` and `--self-test`
  fail) until it maps again or closes. A window whose CLI is gone (closed)
  is nothing.
- **Where the log says nothing (extension 2.1.347 and later):** since the
  update of 2026-12-15 the CLI writes none of its `State change` and
  `[remote-bridge]` lines to the window log, and for two days every switch ended
  "nothing-to-do" with Remote Control down everywhere. There the agent reads each
  session's own file: `bridgeSessionId` in `~/.claude/sessions/<pid>.json` names
  the live bridge and is null while Remote Control is off. A bridge that goes is
  your toggle-off (the log still has that click, at most 30 s before), stopped by
  the switch (the login moved since it came up), or lost; one that comes is the
  reconnect the proof below counts (shown as `session file`). A window whose log
  still has the lines is read from the log alone. The drill reads both the same way.
- **Proof, from the window's log** (`~/Library/Application Support/Code/logs/<launch>/window<N>/exthost/Anthropic.claude-code/Claude VSCode.log`):
  after the account change's failure line, one `State change: connected`
  per stopped session, each within 60 s after its own reattach decision line
  (`... restored_owner_match` = the same conversation, on the account that
  owns it; `Reattach was vetoed on owner identity` = a fresh session on the
  other account; or one of the CLI's other reattach decisions), and nothing
  stopped it again 45 s later. A tab whose Remote Control never connected
  (no record to decide on) logs no decision on its first connect: `Created
  session`, ready, connected counts as its reconnect too. After a switch
  stopped a bridge the CLI always logs a decision, so a reconnect without one
  there means the decision line's wording changed: told once per extension
  version, Remote Control counted as back. A bare `connected` with no decision
  and no `Created session` / `Reattaching to session` before it is not a
  reconnect (a connected bridge refreshes its transport every few hours and
  logs exactly that). Times come from the CLI's own UTC stamp, order from the
  file, never from the line's local-time prefix. The transcript's owning
  account is only a label (a bridge on the other account writes no
  transcript row). Not proven: one more flip 30 s later, then an alert.
- **Bounded retries:** a window whose two flips failed on something a later
  flip can fix (the network, claude.ai; not `/login`, not your toggle-off)
  gets one more flip after 5, 15 and 60 min (`--recovery-minutes`), at most 3
  a day per window (`--recovery-per-day`), and at once when the healthcheck
  answers again after failing (the agent's own sign that the network is
  back), without waiting for the next switch. The alert says when the next
  retry is; the next switch drops them (it re-arms everything anyway).
- **Safety:** it writes only with your consent (below); only when the file is
  exactly what Claude Code writes (`json.dumps(indent=2)` gives it back byte
  for byte); never when you turned the setting **off** (respected, told once)
  or when a project's `.claude/settings[.local].json` turns Remote Control off
  (the flip would turn it OFF there; for a window no registered session maps
  to, the projects its own spawn lines name count); at most 12 flips an hour. A journal
  (`rc_flip.inprogress`, with the original bytes) is written before the
  first write: if the agent dies between its two writes, the key is put back
  on its next start. If the key goes missing for any other reason (another
  Claude Code process wrote an old copy back), it is put back, without an
  alert — unless that happens 3 times within an hour (then something keeps
  removing it: alerted, and a problem until an hour passes without it). Only
  while your consent stands: withdrawn, even inside a running reconnect, the
  key is never written again (a missing key is then reported, not put back).
  A switch blocked by something you can fix (`settings.json` not valid JSON,
  missing or not in Claude Code's format, or not writable: a read-only
  `~/.claude`, a full disk; a project's opt-out; a managed-settings block) is
  remembered: once the agent finds the cause gone, it re-arms what that
  switch left down (episode trigger `repaired`; nothing down, nothing
  written). The memory is spent when that re-arm writes its flip or ends
  otherwise than blocked; one blocked again (the write still fails, or the
  hourly budget is used up) keeps it, and the next try waits a growing
  backoff (30 s, 60 s, 90 s … at most 10 min), so a cause that comes straight
  back costs a log line pair per backoff step, not per tick. Your own "off"
  is not re-armed that way (after turning the setting back on, `--flip-once`
  or the toggle; the next switch re-arms either way).
  Never: keystrokes, credentials, calling cswap, killing anything.
- **Windows it treats differently:** a window whose last failure is `/login`
  and that no switch has stopped since (a broken login no flip can repair:
  close it or run `/login` there) is never a reason to flip and never
  alerted on. A window the switch *did* stop, whose flip then failed on
  `/login`, is down: alerted once, and the outside check fails until you run
  `/login` there. A window whose sessions have been idle for over 24 h still
  gets the flip (you may come back to it from the phone) but is never
  alerted on or counted. A window whose Remote Control you switched off with
  its toggle shows as `off` and is no reason to flip either (a flip made for
  another window does turn it back on: your consent covers that). A window
  closed while its reconnect was awaited is dropped from the episode, not
  alerted. `--check` lists all of them. A window holding several Claude tabs
  is judged by its bridges, since its log does not say which tab a line
  belongs to: every bridge the switch stopped (told apart by its session id)
  is owed one reconnect, at most one per tab still open; a tab you clicked
  back on yourself does not hide another tab still down; once every stopped
  bridge is back the window is up, whatever another tab logs after that.

### Install (once)

```bash
cd agents_utils/claude-usage-guard
python3 install_rc_agents.py --install --healthcheck-url https://hc-ping.com/<uuid> --allow-settings-edit
python3 install_rc_agents.py --check          # exit 0 = all well
```

- `--healthcheck-url`: a healthchecks.io check (period ~5 min, grace ~10 min).
  The agent pings it every 30 s, and pings `<url>/fail` with the problem in
  the body while something is wrong. healthchecks.io then pages you by
  e-mail/Telegram — and also when the pings stop (the agent or the Mac is
  dead). This is the channel that reaches you; the VS Code extension does not
  show the CLI status line. The installer pings the URL once with the agent's
  own python and refuses a URL that does not answer (that first ping is also
  what makes healthchecks.io start watching: a check never pinged never
  pages). If the pings later fail 3 times in a row (a wrong URL, no route),
  the agent says so on the Mac, since that channel cannot page about itself.
  `--no-healthcheck` instead: local notifications only (the installer makes
  you choose).
- `--allow-settings-edit`: **your one decision.** It records
  `rc_reconnect.consent` (the sentence you agree to is in the file): the agent
  may remove and re-add `remoteControlAtStartup` in
  `~/.claude/settings.json`; every disconnected or error VS Code channel then
  gets Remote Control turned on after a switch, including ones you switched
  off by hand; the same flip also runs for the bounded retries after a failed
  reconnect, when `--flip-once` or the drill asks for one, and once when you
  give consent, for a window a switch left down while there was none (episode
  trigger `consent`; nothing down, nothing written). Without it the agent
  only watches, reports and alerts.
  Withdraw: `python3 install_rc_agents.py --revoke-consent`. The consent
  survives `--uninstall` (which says so); a later `--install` without
  `--allow-settings-edit` prints "consent in force since …", so it is not
  taken for an observe-only install.
- `--with-terminal`: also the terminal watcher (below).
- `--dry-run` (with `--install` only; refused with every other mode, which
  would act for real) prints the plists (and "consent in force since …" when
  a consent is already there); `--uninstall` unloads and removes them.
- The agents run `/Library/Developer/CommandLineTools/usr/bin/python3` (3.9),
  `RunAtLoad` + `KeepAlive` (launchd restarts a crashed agent within 30 s;
  an internal error is alerted once and pinged as a failure at most every
  30 s instead of crashing, and ends a running reconnect only when it comes
  from that reconnect's own step).
- The first macOS notification may need "Script Editor" allowed under System
  Settings → Notifications.
- The agents use `~/.claude/usage-guard` and cswap's configured dir. A
  `CLAUDE_USAGE_GUARD_DIR` / `CLAUDE_USAGE_GUARD_CSWAP_DIR` left in the shell
  (tests and drills set them) is refused by every mode (`--install`,
  `--consent`, `--revoke-consent`, `--check`, `--uninstall`): they would act
  on that dir, not the agent's. Name it again with `--guard-dir` /
  `--cswap-dir` if it is really meant (`--install` then writes it into the plist).
  `--dry-run` shows the plist, environment included. The same refusal (exit
  2, naming the variable) holds for `rc_reconnect.py --flip-once` and
  `--self-test` and for every `rc_drill.py` mode, which take the same flags;
  the agent itself reads the dir launchd's plist names.

### How to check

- `python3 install_rc_agents.py --check` — agents loaded and running,
  heartbeat and status fresh, the outside check answering (its last success
  under 3 min ago), consent, the key, every VS Code window's Remote Control
  (`up` / `down` / `connecting` / `off` / `ignored` / `unknown`), windows to
  close or log in again, sessions it does not watch (a VS Code session whose
  window log is not found; terminal sessions), the last episode, open
  problems, then the self-test below.
- `python3 rc_reconnect.py --self-test` — read-only: what a flip would do
  right now (writes nothing, not even a log line).
- `python3 rc_reconnect.py --flip-once --reason manual` — one flip now (asks
  the running agent; prints what came back). A request older than 5 min (its
  asker gave up; the agent was down), or dated in the future, is dropped, not
  flipped.
- Files in `~/.claude/usage-guard/`: `rc_reconnect.log` (every decision;
  `ALERT` lines), `rc_status.json` (machine-readable: active account, the
  key, windows, the last episode, problems), `rc_reconnect.heartbeat`,
  `rc_reconnect_state.json` (handled failures, the hourly budget, open
  alerts), `rc_settings_backup.json` (the last pre-flip copy of
  settings.json, mode 600), `rc_reconnect.out.log` (launchd's stdout/stderr).
  Ids are cut to 8 characters; no e-mail and no prompt text is ever written.

### What you see when it cannot restore Remote Control

One alert per problem — a healthchecks.io page (`/fail` with the text) and
a macOS notification — when it first appears, again only if its reason
changes, a reminder at most once a day, and one line when it is fixed
("Remote Control back in <window>"):

| alert | what to do |
|---|---|
| `Remote Control did not come back on account N in <window> after 2 flip(s): <why> (retrying one flip at HH:MM:SS …)` | nothing if it says it retries (the agent flips again by itself; "Remote Control back in" follows); otherwise click the Remote Control toggle in that Claude tab; if `<why>` names `/login`, run `/login` in that tab (the outside check stays failed until you do); if it says the log format may have changed, the extension or CLI was updated: run the drill |
| `Remote Control came back in <window> …, but the CLI logged no reattach decision line this agent can read …` (Mac, once per extension version; not a failure) | Claude Code was updated: run `rc_drill.py --skip-tests --mode flip` and have `rc_signals.py` taught the new line |
| `the VS Code window log <window> is written by a live Claude Code process (pid …) that no registered VS Code session maps to (session registry: …)` (5 min) | Claude Code was updated and its session registry changed: the window is still re-armed from its log; have `rc_signals.py` / `rc_reconnect.py` taught the new registry |
| `Remote Control down in <window> (<session>): <detail>` (down 5 min, no switch involved; the next switch re-arms it too) | as above |
| `the switch to account N stopped nothing this agent can read in <window> (extension …): either the CLI's log lines may have changed (…), or Remote Control survived the switch on the other account's login (…)` (Mac, once per window and version; the outside check fails only if the window then stays unknown) | two readings. If the Claude app on account N does not list that window, Remote Control kept the other account's login: click its Remote Control toggle off and on. Otherwise Claude Code was updated: run `rc_drill.py --skip-tests --mode flip`, and have `rc_signals.py` taught the new lines. The window was re-armed anyway; the flip turns on only a channel that is down, so for the first reading it changes nothing, and the episode ends "did not come back … its log cannot be read" (no automatic retry) |
| `Remote Control state unknown in <window> (<session>): no Remote Control line this agent can read since …` (5 min; stays until a line it can read or the next switch) | as above: the toggle, off and on, settles it either way |
| `Remote Control state unknown in <window> (<session>): its session file shows Remote Control off and nothing says since when or why …` (5 min) | it was off already when the agent started: click the toggle in that tab, or leave it, the next switch turns it on |
| `cannot find the VS Code window log of session <name> (<dir>): its Remote Control is not watched` (5 min) | reload that VS Code window (it then logs afresh); if it stays, the extension's log layout changed |
| `the outside alert channel does not answer: 3 pings to healthchecks.io … failed in a row` (Mac only) | check the ping URL and the network: until it answers nothing reaches your phone |
| `something keeps removing remoteControlAtStartup from ~/.claude/settings.json: put back N times in the last hour` | find the writer (a settings sync, a tool writing an old copy back) |
| `remoteControlAtStartup is turned off in ~/.claude/settings.json (the owner's choice)` (told once, never a failing healthcheck) | nothing, or turn "Enable Remote Control for all sessions" back on in `/config` |
| `remoteControlAtStartup is missing from ~/.claude/settings.json and there is no consent to put it back` | `install_rc_agents.py --consent`, or turn the setting on in `/config` |
| `... settings.json is not valid JSON` / `not in Claude Code's own format` | fix the file (Claude Code rewrites it in its format on the next settings change); the agent never reformats it, not even to put the key back; once it is fixed the agent re-arms what the blocked switch left down (`repaired`) |
| `project <dir> turns Remote Control off (<file>)` | remove that setting or close that window (removed: re-armed as above) |
| `the signed-in account changed with no cswap switch at HH:MM:SS: the CLIs logged an account change to … while cswap says account N` | a cswap switch was cut short, or someone ran `/login` into the other account (the CLIs logged an account change as the file moved): `cswap status`, then `cswap switch <the account you want>` (the problem clears when cswap records that switch, not when the two files merely agree) |
| (log note, no alert) `note: cswap says account N but ~/.claude.json shows another account` | nothing: a Claude Code process wrote an old copy back; the agent acts on cswap's account |
| `cannot read cswap's active account for 5 min` | check `cswap auto` / `~/.claude-swap-backup/sequence.json` |
| `rc_reconnect hit an internal error: ...` | a bug: see `rc_reconnect.log` |
| the healthcheck goes **down** with no `/fail` | the agent or the Mac stopped: `install_rc_agents.py --check` |

Your phone: Remote Control sessions are per account. Keep both accounts in
the Claude app's account switcher and open the one that is active (cswap's
`sequence.json`, or `active_account` in `rc_status.json`).

### The live drill (`rc_drill.py`)

Proves the whole chain on this machine from files and logs, run by an agent,
not by you; report in `<guard dir>/rc_drill/`
(`drill_report.json`, `drill.md`). Exit 0 pass, 1 fail, 2 could not run.

```bash
python3 rc_drill.py --skip-tests                      # passive (default): waits for cswap auto's next switch
python3 rc_drill.py --skip-tests --mode flip          # one flip, no switch: does it reach the extension?
python3 rc_drill.py --skip-tests --live               # one real `cswap switch` and back (= --allow-switch)
python3 rc_drill.py --skip-tests --live --terminal    # plus a throwaway tmux terminal session
```

Preflight first (agent running, consent, the key, cswap's account readable
(whether `~/.claude.json` agrees is recorded, not required), the VS Code
windows found; with `--live`, `cswap switch <n> --json` offered by
`cswap --help`; one live drill at a time: a second exits 2, "another live
drill is running"). `--mode flip` passes when every window's CLI
logged seeing `settings.json` change (`write1_seen_by_every_cli`), every
window that was not up and that the agent re-arms (not `ignored`: a broken
`/login`, a window idle for a day) logged a new Remote Control line after
the flip (connected, or the extension's error), and no window that was up
logged a bridge line other than a transport refresh's bare `connected`; with
no such down window (all up, or only ignored ones down) and every other
check ok it ends "could not run: no channel the flip could turn on" (exit 2),
not a fail. `--live` switches only when it is safe: both
accounts below 80 % on readings at most 15 min old (the 5 h / 7 d windows
and the scoped windows cswap auto watches; the never-idle guard's own
per-model lines are not read, so the guard may still switch during the
hold), cswap auto's and the never-idle guard's last switch at least 300 s
ago, cswap's lock free, every session idle for 10 min (the
session that started the drill too: start it in the background and let that
session go idle), no webview request or toggle click for 10 min, and some
VS Code window with Remote Control up (else a switch proves nothing); it
announces both switch times by notification, always switches back (a failed
switch back is a loud alert; back means `sequence.json` and `~/.claude.json`
both on the original account), and checks `claude-swap.log` gained exactly
the drill's own two switch lines and that neither cswap auto nor the guard
switched meanwhile. A `cswap switch` call is the drill's own switch when
cswap answers `switched: true`, or when `sequence.json` moved to the target
or `claude-swap.log` gained a line during the call: claude-swap 0.26.0 takes
the current account from `~/.claude.json`, so a switch to the account that
file shows while the login is on another (a window's CLI wrote its old
account back) is a real, *reconciled* switch answered `switched: false`,
`already-active` (the never-idle guard's `run_switch` counts it the same
way). If someone else (the guard, cswap auto, you) switched back during the
hold, the drill's switch back finds the account already active with nothing
moved: it says so, skips the checks for that switch, and fails on the
stranger's switch line, with no "FAILED" alarm. A `cswap switch` cut short
between its `~/.claude.json` and `sequence.json` writes (half-switched)
counts as a switch made and is switched back (cswap reads the current account
from `~/.claude.json`, so that repairs it). Stopped by
SIGTERM, SIGHUP or SIGINT (a stopped background task, a closed terminal,
Ctrl-C), it switches back at once (a `cswap switch` under way is let finish:
it runs in its own session, so a stop sent to the drill's whole process
group does not reach it; later signals are ignored), notifies "stopped by …:
back on account N" (or "…: no switch had been made"), and
writes the report with verdict `killed` (exit 2; exit 1 when the switch back
failed). SIGKILL cannot be caught: after one, `cswap status`, and
`cswap switch <original>` by hand. A passive run
whose switch found no window up ends "could not run" (exit 2). The passive
run records `~/.claude.json` as evidence, not a check (a window's CLI can
write its old account back ~2 s after cswap's switch, before the drill's
poll looks; the drill's own switches are checked right after cswap returns),
and dates the switch by cswap's `lastUpdated` stamp, not by its poll. The
passive run's first switch *back* to the account a window's CLI wrote back
is the decisive observation for whether the CLI stops its bridge when only
the login moves (`bridges_stopped` false, or `windows_up` "no stop line",
there means it does not). The report's
timings (switch to stop, flip to connected, write 1 to each window's CLI
seeing the change) are the evidence for tuning the 35 s settle and the 3 s
flip gap. Run it again after every Claude Code / extension / cswap upgrade.

### Terminal sessions in tmux: `rc_watcher.py`

Sessions in a plain terminal are not reachable at all; sessions in **tmux**
are, through `rc_watcher.py`: it reads each Claude pane's screen and types
`/remote-control` only on fresh, positive proof that the session is
disconnected (typing it into a connected session is harmful: in the terminal
it opens a status panel; in VS Code it even disconnects). Run terminal
sessions on the watched tmux server, at least 100 columns wide, on the
classic renderer:

```bash
tmux -L claude new-session -A -s work -c "$PWD" -- claude --settings '{"tui":"classic"}'
```

and install the agent with `install_rc_agents.py --install ... --with-terminal`
(it runs `rc_watcher.py --socket-name claude --quiet-when-no-panes
--heartbeat-file ~/.claude/usage-guard/rc_watcher.heartbeat`;
`rc_reconnect.py` alerts when that heartbeat stops).

It types only when ALL of these hold:

1. **The pane is wide enough** — at least 100 columns. Claude Code shows its
   Remote Control status at the bottom of the screen as a small label (the
   "pill"), and hides it in narrow terminals. Narrower pane → alert ("too
   narrow"), no typing.
2. **The session uses the classic screen, not fullscreen** (tmux's
   "alternate screen"): nothing a fullscreen session shows reaches the
   scrollback and its bottom row has no pill. Fullscreen pane → alert, no
   typing.
3. **The bottom row says `/rc failed`.** This is the one required proof. The
   pill sits in the row(s) under the prompt box: `/rc active` while connected
   (after five times just `/rc`), `/rc connecting…` / `/rc reconnecting`, and
   `/rc failed` after a disconnect. No pill there, a connected pill anywhere,
   or a `/rc …` label elsewhere on screen that disagrees → alert, no typing.
4. **A new disconnect notice appeared after the switch** (`⏺ Remote Control
   disconnected — …` / `⏺ Remote Control stopped — …` at the start of a
   line), compared with the screen copy taken before the switch; indented or
   quoted copies never count, nor a notice followed by a newer
   `/remote-control`, session link or "connected" line.
5. **The keys can only reach this session** — not with tmux's
   synchronize-panes on, not in copy mode.
6. **The prompt box is found by its own frame, and is empty** — the two
   lowest full-width rule lines, the `>` row first, every draft row indented;
   any character in any colour, a line break or box-drawing character means
   you left something there: skip and alert (`--placeholder "…"` names a
   placeholder that may stand there).
7. **The session can take a command** — not busy (`esc to interrupt`), no
   question, menu or panel open; otherwise it waits, and alerts once after
   30 minutes.

Then it types `/remote-control`, reads the screen back, and presses Enter
only when one read shows the box holding exactly that, the pill still at
`/rc failed`, and the keys still reaching only this session; otherwise it
takes its characters back when they visibly end the box and says whether
they are gone. After Enter it waits up to 60 s for proof (the pill says
connected, or a new `claude.ai/code` / "Remote Control connected" line in the
conversation); a *new* disconnect line allows exactly one more attempt;
anything else is an alert, never a blind retry. A switch with no Claude pane
in tmux is an alert (a log line with `--quiet-when-no-panes`). If cswap's
state cannot be read at start it refuses to start (exit 2); unreadable for
15 polls → alert. `rc_watcher.py --once [--dry-run]` checks every pane now
(exit 0 fine, 1 alerted, 2 could not run).

| option | default | meaning |
|---|---|---|
| `--once` | off | check every Claude pane now, then exit |
| `--dry-run` | off | print what it would do; never types, no notifications |
| `--poll` | `20` | seconds between reads of cswap's active account |
| `--tick` | `1` | seconds between screen reads while a pane is being handled |
| `--min-width` | `100` | narrower panes are never typed into |
| `--placeholder` | none | exact text allowed in an "empty" prompt box (repeatable) |
| `--confirm-timeout` | `60` | seconds to wait for proof of success after typing |
| `--detect-timeout` | `180` | after a switch, seconds to wait for Claude Code's disconnect notice |
| `--wait-alert` | `1800` (`60` with `--once`) | a pane busy/unready this long: alert once and keep waiting; `--once` gives up |
| `--command-pattern` | `^(claude\|\d+\.\d+\.\d+)$` | which panes count as Claude Code (tmux shows the native install as its version) |
| `--busy-marker` | `esc to interrupt` | screen text meaning "busy" (repeatable) |
| `--history-lines` | `300` | scrollback lines read from each pane |
| `--socket-name` / `--socket-path` | default server | which tmux server to watch (`tmux -L` / `-S`) |
| `--quiet-when-no-panes` | off | a switch with no Claude pane is logged, not alerted |
| `--heartbeat-file` | none | rewritten at every poll (for the supervisor) |
| `--no-notify` | off | log alerts only |

Files: `rc_watcher.log` (bounded at 256 KB) and `rc_watcher.lock` (one typing
watcher at a time; a second exits 2).

### Tests

`tests/test_rc_signals.py` (the log, registry, settings and proof readers on
the real line formats of 2.1.282 and 2.1.292), `tests/test_rc_reconnect.py`
(the agent as a real process against `tests/rc_fake_vscode.py`, a fake
extension host that writes the real log formats and reacts to
`settings.json` and `~/.claude.json` the way extension 2.1.296 does:
switches, the flip, the proof, every refusal, crash safety, a racing writer,
alerts, the healthcheck against a local HTTP server, secrets; also a window
whose launch lines rotated out, a session no log names, a CLI whose stop
lines are reworded or unreadable, a bridge down before the switch, a dead
healthcheck URL, a writer that keeps removing the key),
`tests/test_rc_quiet_log.py` (the window of 2.1.347, whose log no longer names
Remote Control: switches, several tabs, your toggle-off, a lost bridge, a version
that has both signs),
`tests/test_install_rc_agents.py` (plists, a launchctl stub that keeps what
it loaded, the install-time ping, `--check`), `tests/test_rc_drill.py` (the
drill against a cswap stub that writes what a switch writes; the terminal
stage with a fake session in a private tmux server),
`tests/test_rc_round2.py` (verification round 2's findings as regressions:
the CLI's real temp-file suffixes, bounded retries, a tick error, a quick
switch back with reworded stop lines, a first connect with no decision line,
the switch dated by cswap, the flip drill's verdict, a registry that changed
or holds a reused pid, `--dry-run` outside `--install`, `--check` failing on
its self-test), `tests/test_rc_round3.py` (round 3's: the live drill
stopped by a signal, consent withdrawn inside a proof window or given after
a switch without it, a project opt-out in a window with no registry entry,
the installer in a shell with a leftover dir, the self-test on such a window,
the tick's rate under a persistent error, a stale flip request, the consent
sentence), `tests/test_rc_round4.py` (round 4's: a `~/.claude.json` that
keeps an old account after a switch, a stop sent to the drill's whole
process group between cswap's writes, a cswap cut short, a stopped drill's
notification, someone else's switch back during the hold, the guard's switch
cooldown, a second live drill, the consent after `--uninstall`, an account
change with no cswap switch, a signal during a slow cswap call, the consent
re-arm at the agent's next start, a future-dated flip request),
`tests/test_rc_round5.py` (round 5's: a stop long after `~/.claude.json` was
written back, a switch first seen after the write-back, a switch blocked on a
cause the owner then removes, `--flip-once` and the drill in a shell with a
leftover dir, the confirm grace, `autoswitch_untouched`, the dry-run install
and a consent in force), `tests/test_rc_round6.py` (round 6's: the live drill
against cswap's reconciling self-switch, a login change a write-back hides,
the agent's first poll, a standing opt-out, a flip that spends the
remembered block, `--self-test` and the cswap half of the inherited-dir
refusal, a put-back or flip that fails on the file system, the hourly budget
against a repair, a repair with nothing left down, the passive drill after
the write-back, the texts of a switch the CLI does not log; the lab's cswap
stub reconciles as claude-swap 0.26.0 does) and
`tests/test_rc_watcher.py` (real tmux and
`tests/rc_fake_claude.py`). They
need `tmux` and a C compiler (`cc`, for the launcher that makes a fake
session show up under a version-number name like the real install). No test
touches the real `~/.claude`, cswap dir or launchd: every process runs with
`HOME` and the guard and cswap dirs in the test's temp dir.

**Known limits** (what only the live drill can settle): a Claude Code update that
drops `bridgeSessionId` as well leaves the agent with neither sign: the window then
shows `unknown`, a problem after 5 min; the flip has been
read from the extension's code (2.1.282–2.1.296) and the watcher it uses is
proven on every switch, but the flip itself has not yet been exercised live;
a window with several Claude tabs is judged by its bridges (its log does not
say which tab a line belongs to, so another tab's failure after every
stopped bridge is back is not seen). A Claude Code update that rewords the
log lines is caught, not trusted: a window that was up before a switch and
logs no stop the agent can read is alerted once and re-armed anyway, and
shows `unknown` (a problem after 5 min) until a line it can read appears.
The same output has a second reading the log cannot tell apart: Remote
Control survived the switch, still on the other account's login (possibly
this Mac's switch back to the account a window's CLI wrote back, if that CLI
keys its stop on `~/.claude.json`, which then does not move: unknown until
the passive drill sees such a switch with the window up). Then the flip,
which turns on only a channel that is down, changes nothing: two flips, a
"did not come back … its log cannot be read" alert with no automatic retry,
`unknown`, and the 5 min page; the agent has no lever there (it never writes
`false`), and every one of those texts names the remedy, the window's
Remote Control toggle off and on; a
window whose CLI logs nothing readable at all since its tab launched (with
auto-connect on) is a problem too; a reworded reattach decision line is told
once per version (the reconnect still counts by its `Created session` /
`Reattaching to session` line); a reworded `connected` line makes the proof
fail, as an alert after two flips; until `rc_signals.py` follows. A switch
and back faster than the CLI notices (~2 s) leaves no stop line at all: the
window is then taken for reworded and gets one "may have changed" alert. A
`Created session` from a tab opened in a window with several tabs while
another tab's reconnect is awaited counts as that reconnect (the log does not
say which tab a line is from). A failure that has nothing to do with a switch
(e.g. `Remote Control server rejected the request (HTTP 404) — run
/remote-control to retry`, logged every 30 min for 29 h on 09-25/26) is
alerted after 5 min and re-armed at the next switch (the flip turns error
channels on too); a broken `/login` is not. Turning
Remote Control off leaves no line in the log (only the webview's toggle
request does), so a flip that wrongly turned a connected tab off could not
be seen; the extension skips connected tabs, and the agent never flips while
the key is anything but `true`. A `settings.json` that is a symlink keeps
its link (the file it points to is rewritten). Smaller ones, accepted: a
reconnect whose `connected` line comes more than 60 s after its decision line
is one false "did not come back" alert, cleared at the next tick; a Claude
Code write of `settings.json` landing in the tens of milliseconds between
the flip's read and its first write is lost (Claude Code writes that file
only on `/config` changes); `--check`, `--self-test` and the drill's
preflight read the key as absent during a flip's 3 s gap; a long-lived helper
CLI in a window with no Claude tab would be reported as an unregistered
window after 5 min. An account change cswap did not make is told apart from
an old copy written back only while the agent runs and only by time (the
CLIs log the former within seconds of the file moving); found at the agent's
start it is a note, and the window is re-armed as a catch-up; a login change
whose file move is written back before the agent's next poll (2 s) looks like
nothing and is not told; an account-change stop that happened to land within
10 s of a write-back would be read as a login change (one false alert,
cleared by the next cswap switch; no such stop has been seen: the one
write-back seen came ~2 s after a switch, while the switch's own stops were
still its episode's). A
`cswap switch` cut between its Keychain write and its `~/.claude.json` write
(milliseconds; cswap would have to be killed itself, since the drill runs it
in its own session) leaves both files on the original account while the
login is on the other: the drill sees "cswap did not switch" (could not run,
no switch back), the agent re-arms the stopped windows under cswap's number
with no alarm, and `cswap status` shows nothing wrong; repair with
`cswap switch <original> --force`. The agent itself honours
`CLAUDE_USAGE_GUARD_DIR` / `CLAUDE_USAGE_GUARD_CSWAP_DIR` (that is how
launchd's plist names a dir): run it only through launchd. Between the live
drill's hold and its switch back lie a few bytecodes in which a first stop
signal skips the switch back (microseconds per drill; `cswap status` then
shows it).

## Tools around the guard

`spend_audit.py` reads one session's transcripts and writes the size
table a spend gate can size steps by (`python3 spend_audit.py --help`).

Small tools that change one key of the live config in one step, each
with `show`: `guard_workflow_line.py` (the run stop, global and per
account), `guard_account_cap.py` (one account's research cap),
`guard_lane.py` (opens the one-run-at-a-time rule for one launch and
closes it). `guard_install_from_copy.py check|install` puts the files a
build changed in a copy of this folder into the live one, and refuses
when the live folder moved since the copy was made.

## Install

```bash
git clone https://github.com/luckynick/agents_utils.git
cd agents_utils/claude-usage-guard
python3 install.py                      # wires ~/.claude/settings.json
python3 install.py --threshold 0.85     # custom threshold
python3 install.py --settings path/to/.claude/settings.json  # project-level
python3 install.py --uninstall
```

The installer is idempotent, backs up `settings.json` first, appends to
existing `PreToolUse` hooks without touching them, and preserves an
existing statusline command via `chain_statusline`.

Note: Claude Code snapshots hook config at session start — sessions
already running when you install pick the guard up on their next
restart.

## Configuration

`~/.claude/usage-guard/config.json`:

| key | default | meaning |
|---|---|---|
| `threshold` | `0.90` | pause when any window ≥ this fraction |
| `windows` | `null` | windows to monitor (`null` = all reported, e.g. `["five_hour", "seven_day"]`) |
| `fail_mode` | `"open"` | `"closed"` blocks tools when no usage data exists at all |
| `allow_tools` | `["ScheduleWakeup"]` | tool names still allowed while paused; `ScheduleWakeup` by default so a self-pacing session can chain wakeups to its own resume (a denied tick would end the chain) |
| `max_state_age_seconds` | `86400` | ignore snapshots older than this |
| `chain_statusline` | `null` | existing statusline command to keep running |
| `auto_resume` | `true` | record paused sessions and resume them after the window resets |
| `resume_delay_seconds` | `30` | buffer after `resets_at` before resuming |
| `watcher_poll_seconds` | `30` | watcher re-check cadence while waiting |
| `claude_bin` | `claude` | binary used to resume (installer pins the absolute path) |
| `resume_extra_args` | `[]` | extra args for the resume command (e.g. `["--dangerously-skip-permissions"]`) |
| `resume_prompt` | *(see config)* | prompt injected into the resumed session |
| `probe_model` | `haiku` | model for the headless probe's minimal call |
| `workflow_min_headroom` | `0.10` | refuse to START a workflow when a window is within this fraction of the threshold (room for one phase, since a paused fan-out finishes its in-flight agents); `0` disables; resumes exempt |
| `subagent_allow_tools` | `["StructuredOutput"]` | tools a paused subagent may still call, to hand back a placeholder |
| `pause_sentinel` | `PAUSED_BY_USAGE_GUARD` | marker a paused subagent puts in its placeholder result |
| `workflow_live_window_seconds` | `1800` | a run counts as in flight if touched within this many seconds |
| `auto_resume_with_workflows` | `"skip"` | `"skip"`: never fork-resume a session that had workflow runs in flight (their resume is same-session only); `"fork"`: resume anyway |
| `workflow_probe_stale_seconds` | `120` | while a workflow is in flight, spawn one background probe when the snapshot is older than this; `0` disables |
| `workflow_threshold` | `0.85` | pause line while a workflow is in flight (the lower of this and `threshold`) |
| `account_workflow_threshold` | `{}` | that pause line per cswap account (`{"2": 0.97}`: work on account 2 with a run in flight pauses at 97%); an unlisted account, or a value that is not a number above 0 and at most 1, keeps `workflow_threshold`; work whose account is unknown takes the lowest of `workflow_threshold` and every listed value; never above `threshold`, and the research cap still binds where lower |
| `workflow_pause_lead_seconds` | `480` | look-ahead for the projected reading while a workflow is in flight |
| `spend_gate` | `"warn"` (when absent) | the spend gate (`spend_check.py`): a `Workflow` launch or resume the guard would let through must carry a script whose sha256 (the call's `script` text, else the file at `scriptPath`) matches a stamp your spend gate wrote on PASS; a launch by name has no stamp. `"off"`: not checked at all; `"warn"`: an unstamped launch is allowed and one line goes to `spend_gate.log`; `"enforce"`: it is refused with the exact check command, and an unreadable stamp file is a refusal too. Any other value refuses every launch until fixed |
| `spend_stamps_file` | `<guard dir>/spend_stamps.json` | where those stamps are written and read |
| `spend_gate_script` | unset | your spend gate's program; a refusal prints `python3 <it> check SCRIPT ARGS` |
| `burn_rate_lookback_seconds` | `900` | snapshots at most this old feed the burn-rate estimate |
| `hard_ceiling` | `0.97` | at/above this fraction everything but `allow_tools` is denied (`StructuredOutput` included); between the pause line and this, the boundary pause applies |
| `boundary_pause` | `true` | let agents that were running when the pause line was reached finish, deny agents started after it without a placeholder; `false` = pause everything at once |
| `attribution_tail_bytes` | `262144` | bytes read from the end of each in-flight agent transcript when looking for the call's `tool_use_id` |
| `attribution_retries` | `2` | extra searches when the id is not found yet (the block may be written just after the hook fires) |
| `attribution_retry_sleep` | `0.15` | seconds between those searches |
| `debug_payload` | `false` | append hook payload metadata (no `tool_input`) to `hook_payloads.jsonl` |
| `probe_prompt` | `reply with just: ok` | prompt for the probe call |
| `cswap_aware` | `true` | read cswap's state and apply the *Two accounts* rules; `false` = one account |
| `cswap_dir` | `~/.claude-swap-backup` | cswap's backup dir (env `CLAUDE_USAGE_GUARD_CSWAP_DIR` overrides) |
| `cswap_max_age_seconds` | `900` | cswap readings (`fetchedAt`) older than this are not trusted |

Files the guard keeps in `~/.claude/usage-guard/` besides `state.json` and
`config.json`: `paused_sessions.json` (resume registry), `pause_episode.json`
(when the current pause line was first reached with agents in flight),
`attribution.log` (who made each call while subagents were in flight),
`state_history.jsonl` (snapshots for the burn rate), `probe.log` /
`probe_spawns.log`, `watcher.log`, `cswap.log` (cswap-driven decisions),
`hook_payloads.jsonl` (with `debug_payload`).

Manual overrides (files in `~/.claude/usage-guard/`):

```bash
touch ~/.claude/usage-guard/pause   # force-pause now, regardless of usage
rm    ~/.claude/usage-guard/pause   # resume
touch ~/.claude/usage-guard/off     # disable the guard entirely
```

## Limitations

- `rate_limits` is only piped to the statusline for claude.ai
  subscription (Pro/Max) accounts, and only after the first API response
  of a session. Until a snapshot exists the guard fails **open** by
  default (set `fail_mode: "closed"` to invert that).
- The snapshot updates while some Claude Code session is active on the
  machine. Usage from other devices only shows up on the next statusline
  refresh here.
- A paused agent still spends small amounts of quota emitting the
  denied-call turns and its wind-down summary; the guard fires *at* the
  threshold precisely so that headroom exists.
- If you run the Claude CLI non-interactively (`--output-format
  stream-json`), you don't need this: utilization arrives as
  `rate_limit_event` lines in the stream and can be handled directly by
  the orchestrator.

## Tests

```bash
python3 -m pytest tests/ -q
```

Tests run the real scripts as subprocesses against a temp guard dir
(`CLAUDE_USAGE_GUARD_DIR`) and temp cswap fixtures
(`CLAUDE_USAGE_GUARD_CSWAP_DIR` = `<guard dir>/cswap`, absent unless a test
writes it — never the real cswap dir), asserting on stdout JSON, exit codes,
and files — no mocks.

## License

MIT
