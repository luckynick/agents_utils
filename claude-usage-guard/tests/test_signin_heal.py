"""The dead Claude sign-in: the probe says which kind of failure it saw, repairs a dead
sign-in by itself (the switcher to the other account and back, then one more probe) and
leaves a flag for the reconnect agent only when that did not help or may not run.

The record (2026-12-10 12:50 to 20:57: "OAuth session expired and could not be
refreshed", 16 half-hourly probes failed, nothing told the owner; a cswap round trip
brought it back, no password).

Everything runs the real usage_probe.py as a subprocess against a scratch guard dir and a
scratch cswap dir. The only fakes are at the subprocess boundary: the `claude` CLI (what
it prints for a dead sign-in, a network failure or a reading) and the `cswap` CLI (it
records argv and rewrites sequence.json, as in never_idle_lab). No test ever reaches the
real cswap or the real claude: both binaries are named in every config.
"""
from __future__ import annotations

import fcntl
import json
import subprocess
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from never_idle_lab import PACKAGE, cswap_calls, env_for, make_fake_cswap, run, write_config  # noqa: E402
from rc_lab import Healthcheck, RcLab, wait_until  # noqa: E402
from test_guard import cswap_row, write_cswap  # noqa: E402

sys.path.insert(0, str(PACKAGE))
import usage_probe  # noqa: E402

PROBE = PACKAGE / "usage_probe.py"

FAKE_TOKEN = "sk-ant-oat01-" + "Q" * 64
SIGNIN_TEXT = ('Failed to authenticate. API Error: 401 {"type":"error","error":{"type":"authentication_error",'
               '"message":"OAuth session expired and could not be refreshed. Please run /login"}} ' + FAKE_TOKEN)

# A fake `claude`: <dir>/mode says what it does - "signin" (the CLI's output for a dead
# sign-in, exit 1), "other" (a network error, exit 1), "overload_401ms" (a 529 overload
# whose result event says "duration_ms": 401, exit 1), "ok" (a reading), or
# "heal_after_round_trip" (a dead sign-in until the fake cswap has been asked to switch
# twice). <dir>/delay, when present, is slept first.
FAKE_CLAUDE_SRC = '''#!/usr/bin/env python3
import json, pathlib, sys, time
HERE = pathlib.Path(__file__).resolve().parent
with open(HERE / "claude_calls.jsonl", "a") as f:
    f.write(json.dumps({"argv": sys.argv[1:], "t": time.time()}) + "\\n")
delay = HERE / "delay"
if delay.exists():
    time.sleep(float(delay.read_text()))
mode = (HERE / "mode").read_text().strip()
calls = pathlib.Path(%(cswap_calls)r)
if mode == "heal_after_round_trip":
    mode = "ok" if calls.exists() and len(calls.read_text().splitlines()) >= 2 else "signin"
if mode == "signin":
    print(json.dumps({"type": "system", "subtype": "init"}))
    print(json.dumps({"type": "result", "subtype": "success", "is_error": True, "result": %(signin)r}))
    sys.exit(1)
if mode == "other":
    print("Error: connect ETIMEDOUT 160.79.104.10:443", file=sys.stderr)
    sys.exit(1)
if mode == "overload_401ms":
    print(json.dumps({"type": "system", "subtype": "init"}))
    print(json.dumps({"type": "result", "subtype": "success", "is_error": True, "duration_ms": 401,
                      "duration_api_ms": 380, "num_turns": 1, "result": "API Error: 529 Overloaded"}))
    sys.exit(1)
print(json.dumps({"type": "rate_limit_event", "rate_limit_info": {"status": "allowed", "unifiedWindows": {
    "five_hour": {"utilization": 0.1, "resetsAt": 9999999999},
    "seven_day": {"utilization": 0.2, "resetsAt": 9999999999}}}}))
print(json.dumps({"type": "result", "subtype": "success"}))
'''


class World:
    """A scratch guard dir with a fake claude and a fake cswap over two accounts (1 active)."""

    def __init__(self, tmp_path: Path, mode: str, accounts=("1", "2"), cfg: dict | None = None,
                 cswap_control: dict | None = None, guard: Path | None = None, cswap_dir: Path | None = None):
        self.guard = guard or tmp_path / "guard"
        self.guard.mkdir(parents=True, exist_ok=True)
        self.cswap_dir = cswap_dir or self.guard / "cswap"
        if cswap_dir is None:
            write_cswap(self.guard, accounts[0], {n: cswap_row(10.0, 20.0) for n in accounts})
        self.cswap_bin, self.cswap_log = make_fake_cswap(tmp_path, self.cswap_dir, cswap_control)
        self.claude_dir = tmp_path / "fake_claude"
        self.claude_dir.mkdir(exist_ok=True)
        self.claude_bin = self.claude_dir / "claude"
        self.claude_bin.write_text(FAKE_CLAUDE_SRC % {"cswap_calls": str(self.cswap_log), "signin": SIGNIN_TEXT})
        self.claude_bin.chmod(0o755)
        self.set_mode(mode)
        write_config(self.guard, {"claude_bin": str(self.claude_bin), "cswap_bin": str(self.cswap_bin),
                                  "auto_resume": False, **(cfg or {})})

    def set_mode(self, mode: str) -> None:
        (self.claude_dir / "mode").write_text(mode)

    def set_delay(self, seconds: float) -> None:
        (self.claude_dir / "delay").write_text(str(seconds))

    def probe(self, env: dict | None = None) -> subprocess.CompletedProcess:
        if env is None:
            return run(PROBE, "", self.guard, timeout=60)
        return subprocess.run([sys.executable, str(PROBE)], capture_output=True, text=True, env=env, timeout=60)

    def switches(self) -> list:
        return cswap_calls(self.cswap_log)

    def active(self) -> int:
        return json.loads((self.cswap_dir / "sequence.json").read_text())["activeAccountNumber"]

    def flag(self) -> dict | None:
        path = self.guard / "signin_dead.json"
        return json.loads(path.read_text()) if path.exists() else None

    def heal_state(self) -> dict:
        return json.loads((self.guard / "signin_heal.json").read_text())

    def write_attempts(self, *hours_ago: float) -> None:
        now = time.time()
        (self.guard / "signin_heal.json").write_text(json.dumps({"attempts": [
            {"at": now - h * 3600, "from": "1", "to": "2", "result": "not healed"} for h in hours_ago]}))


ROUND_TRIP = [["switch", "2", "--json"], ["switch", "1", "--json"]]


# --- (1) the kind of failure ---------------------------------------------------------

@pytest.mark.parametrize("text", [
    "Failed to authenticate. API Error: 401",
    "OAuth session expired and could not be refreshed",
    "the token could not be refreshed",
    "Run `claude auth login` to sign in",
    "Please run /login",
    '{"type":"error","error":{"type":"authentication_error"}}',
    "HTTP 401 Unauthorized",
    "401 Unauthorized",
    '{"error":{"status":401}}',
    '{"statusCode": 401}',
])
def test_the_texts_of_a_dead_sign_in_are_kind_signin(text):
    assert usage_probe.classify_failure(text) == "signin"


@pytest.mark.parametrize("text", [
    "Error: connect ETIMEDOUT 160.79.104.10:443",
    "getaddrinfo ENOTFOUND api.anthropic.com",
    "Command timed out after 180 seconds",
    "",
    '{"type":"result","subtype":"error","is_error":true}',
    "used 4012 tokens",
    '{"type":"result","is_error":true,"duration_ms":401,"result":"API Error: 529 Overloaded"}',
    '{"usage":{"input_tokens":401,"output_tokens":12}}',
    "took 401 ms",
])
def test_anything_else_is_kind_other(text):
    assert usage_probe.classify_failure(text) == "other"


def test_an_overload_error_whose_duration_is_401_ms_is_kind_other_and_makes_no_round_trip(tmp_path):
    """A number field that happens to be 401 is not a dead sign-in (check r1, item 1)."""
    w = World(tmp_path, "overload_401ms")

    first, second = w.probe(), w.probe()

    assert (first.returncode, second.returncode) == (1, 1)
    assert "kind=other" in first.stderr
    assert "kind=other" in second.stderr
    assert w.switches() == []
    assert w.flag() is None
    assert not (w.guard / "signin_heal.json").exists()


def test_the_log_line_names_the_kind_and_a_short_masked_error(tmp_path):
    w = World(tmp_path, "signin", cfg={"signin_heal": "off"})

    proc = w.probe()

    line = next(l for l in proc.stderr.splitlines() if "no rate_limit_event" in l)
    excerpt = line.split("error: ", 1)[1]
    assert proc.returncode == 1
    assert "kind=signin" in line
    assert "OAuth session expired" in excerpt
    assert len(excerpt) <= 160
    assert "Q" * 16 not in proc.stderr


@pytest.mark.parametrize("stderr", [
    f"401 for token {FAKE_TOKEN}",
    "Authorization: Bearer abcdefghijklmnop.QQQQQQQQQQQQQQQQQQ rejected",
    "OAuth refresh failed for owner@example.com with " + "Q" * 40,
])
def test_the_error_excerpt_masks_what_looks_like_a_token_a_key_or_an_e_mail(stderr):
    excerpt = usage_probe.error_excerpt("", stderr)

    assert "Q" * 16 not in excerpt
    assert "owner@example.com" not in excerpt
    assert "<masked>" in excerpt


def test_an_other_failure_never_repairs_and_never_flags(tmp_path):
    w = World(tmp_path, "other")

    first, second = w.probe(), w.probe()

    assert (first.returncode, second.returncode) == (1, 1)
    assert "kind=other" in second.stderr
    assert w.switches() == []
    assert w.flag() is None
    assert not (w.guard / "signin_heal.json").exists()
    assert "signin-heal" not in first.stderr + second.stderr


# --- (2) the repair ---------------------------------------------------------------

def test_a_dead_sign_in_is_healed_by_a_round_trip_and_one_more_probe(tmp_path):
    w = World(tmp_path, "heal_after_round_trip")

    proc = w.probe()

    assert proc.returncode == 0, proc.stderr
    assert w.switches() == ROUND_TRIP
    assert w.active() == 1
    assert "signin-heal: healed: account 1 -> 2 -> 1" in proc.stderr
    assert w.flag() is None
    assert [a["result"] for a in w.heal_state()["attempts"]] == ["healed"]
    assert json.loads((w.guard / "state.json").read_text())["windows"]["five_hour"]["used_percentage"] == 10.0


def test_a_repair_that_does_not_help_leaves_the_flag(tmp_path):
    w = World(tmp_path, "signin")

    proc = w.probe()

    assert proc.returncode == 1
    assert w.switches() == ROUND_TRIP
    assert "signin-heal: NOT healed: account 1 -> 2 -> 1" in proc.stderr
    assert w.flag()["kind"] == "signin"
    assert w.flag()["attempts"] == 1
    assert [a["result"] for a in w.heal_state()["attempts"]] == ["not healed"]


def test_a_probe_that_works_removes_the_flag(tmp_path):
    w = World(tmp_path, "signin")
    w.probe()
    w.set_mode("ok")

    proc = w.probe()

    assert proc.returncode == 0
    assert w.flag() is None
    assert "sign-in works again" in proc.stderr


def test_the_count_survives_a_restart_no_second_repair_within_two_hours(tmp_path):
    w = World(tmp_path, "signin")
    w.probe()

    proc = w.probe()                     # a new process: only the state file remembers

    assert w.switches() == ROUND_TRIP
    assert "no repair" in proc.stderr
    assert "2 h" in proc.stderr
    assert w.flag()["attempts"] == 1


def test_an_attempt_an_hour_ago_in_the_state_file_blocks_a_repair(tmp_path):
    w = World(tmp_path, "signin")
    w.write_attempts(1.0)

    proc = w.probe()

    assert w.switches() == []
    assert "less than 2 h ago" in proc.stderr


def test_an_attempt_three_hours_ago_allows_a_repair(tmp_path):
    w = World(tmp_path, "signin")
    w.write_attempts(3.0)

    w.probe()

    assert w.switches() == ROUND_TRIP
    assert len(w.heal_state()["attempts"]) == 2


def test_three_attempts_in_24_hours_block_a_fourth(tmp_path):
    w = World(tmp_path, "signin")
    w.write_attempts(23.0, 12.0, 3.0)

    proc = w.probe()

    assert w.switches() == []
    assert "3 repairs in the last 24 h" in proc.stderr


def test_attempts_older_than_24_hours_do_not_count(tmp_path):
    w = World(tmp_path, "signin")
    w.write_attempts(30.0, 26.0, 25.0, 3.0)

    w.probe()

    assert w.switches() == ROUND_TRIP


def test_two_probes_at_once_make_one_repair(tmp_path):
    w = World(tmp_path, "signin")
    w.set_delay(2.0)
    env = env_for(w.guard)
    procs = [subprocess.Popen([sys.executable, str(PROBE)], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              text=True, env=env) for _ in range(2)]

    outs = [p.communicate(timeout=60)[1] for p in procs]

    assert w.switches() == ROUND_TRIP
    assert len(w.heal_state()["attempts"]) == 1
    assert "another probe is handling the dead sign-in" in "".join(outs)


def test_an_unreadable_state_file_counts_as_the_limit_reached(tmp_path):
    w = World(tmp_path, "signin")
    (w.guard / "signin_heal.json").write_text("{not json")

    first = w.probe()
    flag_after_one = w.flag()
    w.probe()

    assert w.switches() == []
    assert "signin_heal.json cannot be read" in first.stderr
    assert flag_after_one is None
    assert "cannot be read" in w.flag()["why"]
    assert (w.guard / "signin_heal.json").read_text() == "{not json"


def test_one_account_means_no_repair_and_the_flag_after_two_probes(tmp_path):
    w = World(tmp_path, "signin", accounts=("1",))

    first = w.probe()
    flag_after_one = w.flag()
    w.probe()

    assert w.switches() == []
    assert "fewer than two accounts" in first.stderr
    assert flag_after_one is None
    assert w.flag()["attempts"] == 0


def test_the_key_off_means_no_repair_and_the_flag_after_two_probes(tmp_path):
    w = World(tmp_path, "signin", cfg={"signin_heal": "off"})

    first = w.probe()
    flag_after_one = w.flag()
    w.probe()

    assert w.switches() == []
    assert "signin_heal is off" in first.stderr
    assert flag_after_one is None
    assert "signin_heal is off" in w.flag()["why"]


def test_no_repair_while_a_guard_switch_holds_its_lock(tmp_path):
    w = World(tmp_path, "signin")
    with open(w.guard / "switch.lock", "a") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

        proc = w.probe()

    assert w.switches() == []
    assert "a guard switch is under way" in proc.stderr
    assert not (w.guard / "signin_heal.json").exists()


def test_a_failed_switch_back_says_loudly_which_account_is_active(tmp_path):
    w = World(tmp_path, "signin", cswap_control={"fail_to": "1"})

    proc = w.probe()

    assert w.switches() == ROUND_TRIP
    assert w.active() == 2
    assert "SWITCH BACK FAILED: account 2 is now active, not account 1" in proc.stderr
    assert w.heal_state()["attempts"][0]["active_after"] == "2"
    assert w.flag()["kind"] == "signin"


# --- (3) the alert ------------------------------------------------------------------

@pytest.fixture
def rc_lab(tmp_path):
    lab = RcLab(tmp_path)
    lab.set_usage(10.0, 20.0)
    yield lab
    lab.close()


@pytest.fixture
def hc():
    check = Healthcheck()
    yield check
    check.close()


def signin_alerts(lab) -> list:
    return [line for line in lab.alerts() if "sign-in" in line]


def test_a_repair_that_did_not_help_is_one_alert_then_cleared_by_a_good_probe(tmp_path, rc_lab, hc):
    w = World(tmp_path, "signin", guard=rc_lab.guard, cswap_dir=rc_lab.cswap)
    assert w.probe(rc_lab.env()).returncode == 1
    rc_lab.daemon("--healthcheck-url", hc.url)

    rc_lab.wait_log("sign-in", 15)
    wait_until(lambda: len(hc.fails()) >= 4, 15, "four /fail pings (several ticks)")
    alerts = signin_alerts(rc_lab)
    w.set_mode("ok")
    assert w.probe(rc_lab.env()).returncode == 0
    rc_lab.wait_log("sign-in on this Mac works again", 15)
    fails_then = len(hc.fails())
    wait_until(lambda: hc.hits[-1][1] == "/ping/check-1", 15, "a success ping after the flag is gone")

    assert len(alerts) == 1
    assert "1 automatic repair was tried" in alerts[0]
    assert "/login" in alerts[0]
    assert "sign-in" in hc.fails()[0][2]
    assert fails_then >= 4
    assert w.flag() is None
