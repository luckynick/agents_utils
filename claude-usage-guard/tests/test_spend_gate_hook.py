"""The spend gate inside the hook (config key "spend_gate": "off" | "warn" | "enforce"; absent = "warn").

A Workflow launch or resume the guard allows today must also carry a script the operator's spend gate
(the program config key "spend_gate_script" names) has stamped: the sha256 of the call's script text, or of
the file at its scriptPath, must equal the "sha256" of an entry in the stamp file (spend_stamps.json, an
object keyed by script file name, written by spend_gate.write_stamp). Without one: "warn" lets it through and
writes one line to <guard dir>/spend_gate.log; "enforce" refuses with the exact check command. "off" runs none
of it.

Each test feeds a real-shaped PreToolUse payload to the gate as a subprocess (never_idle_lab.decide) with a
scratch guard dir and a stamp file built in tmp_path, and checks the decision and the log the gate leaves.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from never_idle_lab import (  # noqa: F401 - reap is a fixture
    decide,
    payload,
    quiet_session,
    reap,
    session,
    write_run_record,
)
from test_never_idle_gate import live_sentinel, ni_guard

pytestmark = pytest.mark.usefixtures("reap")

GATE_SCRIPT = "/opt/tools/spend_gate.py"
SCRIPT_TEXT = "export const meta = {name: 'wf99'}\nconst SPEND = {refuters: 0}\n"


def sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def write_stamps(path: Path, *texts: str) -> Path:
    """A stamp file in spend_gate.write_stamp's shape: {script name: {at, sha256, args, first_step, ...}}."""
    path.write_text(json.dumps({f"wf{i}.js": {"at": "2026-12-21 21:30", "sha256": sha(t), "args": {"batch": 4},
                                               "first_step": "plan", "estimate": 1.75, "warnings": 0}
                                for i, t in enumerate(texts)}, indent=1) + "\n")
    return path


def guard_with(tmp_path: Path, mode: str | None, stamps: Path | None = None, **extra) -> Path:
    cfg = dict(extra)
    if mode is not None:
        cfg["spend_gate"] = mode
    cfg["spend_stamps_file"] = str(stamps if stamps is not None else tmp_path / "no_stamps_here.json")
    cfg.setdefault("spend_gate_script", GATE_SCRIPT)
    return ni_guard(tmp_path, cfg_extra=cfg)


def ready_session(tmp_path: Path, guard: Path) -> dict:
    """A quiet parent session with a live sentinel: every other rule lets a Workflow call through."""
    s = quiet_session(tmp_path)
    live_sentinel(guard, s)
    return s


def spend_log(guard: Path) -> list:
    p = guard / "spend_gate.log"
    return p.read_text().splitlines() if p.exists() else []


def script_file(tmp_path: Path, text: str = SCRIPT_TEXT) -> Path:
    p = tmp_path / "wf99_test.js"
    p.write_text(text)
    return p


# --- off: nothing of it runs --------------------------------------------------------------------

class TestOff:
    def test_an_unstamped_launch_is_allowed_and_nothing_is_logged(self, tmp_path):
        guard = guard_with(tmp_path, "off")
        s = ready_session(tmp_path, guard)
        assert decide(guard, payload(s, "Workflow", {"script": SCRIPT_TEXT})) is None
        assert spend_log(guard) == []

    def test_a_broken_stamp_file_is_not_even_read(self, tmp_path):
        broken = tmp_path / "stamps.json"
        broken.write_text("{not json")
        guard = guard_with(tmp_path, "off", broken)
        s = ready_session(tmp_path, guard)
        assert decide(guard, payload(s, "Workflow", {"script": SCRIPT_TEXT})) is None
        assert spend_log(guard) == []


# --- warn (also when the key is absent): allowed, one line in the log ------------------------------

class TestWarn:
    @pytest.mark.parametrize("mode", ["warn", None])
    def test_an_unstamped_launch_is_allowed_with_one_log_line(self, tmp_path, mode):
        guard = guard_with(tmp_path, mode, write_stamps(tmp_path / "stamps.json", "some other script"))
        s = ready_session(tmp_path, guard)
        assert decide(guard, payload(s, "Workflow", {"script": SCRIPT_TEXT})) is None
        lines = spend_log(guard)
        assert len(lines) == 1
        assert "warn" in lines[0] and "no matching stamp" in lines[0] and sha(SCRIPT_TEXT)[:12] in lines[0]

    def test_a_stamped_launch_writes_no_line(self, tmp_path):
        guard = guard_with(tmp_path, "warn", write_stamps(tmp_path / "stamps.json", SCRIPT_TEXT))
        s = ready_session(tmp_path, guard)
        assert decide(guard, payload(s, "Workflow", {"script": SCRIPT_TEXT})) is None
        assert spend_log(guard) == []

    def test_a_broken_stamp_file_is_allowed_and_the_line_says_why(self, tmp_path):
        broken = tmp_path / "stamps.json"
        broken.write_text("{not json")
        guard = guard_with(tmp_path, "warn", broken)
        s = ready_session(tmp_path, guard)
        assert decide(guard, payload(s, "Workflow", {"script": SCRIPT_TEXT})) is None
        lines = spend_log(guard)
        assert len(lines) == 1 and "cannot be read" in lines[0]

    def test_a_call_the_guard_refuses_anyway_writes_no_line(self, tmp_path):
        guard = guard_with(tmp_path, "warn")
        s = quiet_session(tmp_path)                       # no sentinel: the sentinel rule refuses first
        assert "sentinel" in decide(guard, payload(s, "Workflow", {"script": SCRIPT_TEXT}))
        assert spend_log(guard) == []


# --- enforce --------------------------------------------------------------------------------------

class TestEnforce:
    def test_a_matching_stamp_of_the_inline_script_lets_it_through(self, tmp_path):
        guard = guard_with(tmp_path, "enforce", write_stamps(tmp_path / "stamps.json", "other", SCRIPT_TEXT))
        s = ready_session(tmp_path, guard)
        assert decide(guard, payload(s, "Workflow", {"script": SCRIPT_TEXT})) is None
        assert spend_log(guard) == []

    def test_a_matching_stamp_of_the_script_file_lets_it_through(self, tmp_path):
        guard = guard_with(tmp_path, "enforce", write_stamps(tmp_path / "stamps.json", SCRIPT_TEXT))
        s = ready_session(tmp_path, guard)
        wf = script_file(tmp_path)
        assert decide(guard, payload(s, "Workflow", {"scriptPath": str(wf), "args": {"batch": 4}})) is None

    def test_no_stamp_is_refused_with_the_exact_check_command(self, tmp_path):
        guard = guard_with(tmp_path, "enforce", write_stamps(tmp_path / "stamps.json", "other"))
        s = ready_session(tmp_path, guard)
        wf = script_file(tmp_path)
        reason = decide(guard, payload(s, "Workflow", {"scriptPath": str(wf), "args": {"batch": 4}}))
        assert reason is not None
        assert f"python3 {GATE_SCRIPT} check {wf} " in reason
        assert '{"batch": 4}' in reason
        lines = spend_log(guard)
        assert len(lines) == 1 and "enforce" in lines[0]

    def test_a_script_edited_after_its_stamp_is_refused(self, tmp_path):
        guard = guard_with(tmp_path, "enforce", write_stamps(tmp_path / "stamps.json", SCRIPT_TEXT))
        s = ready_session(tmp_path, guard)
        wf = script_file(tmp_path, SCRIPT_TEXT + "// one more line\n")
        reason = decide(guard, payload(s, "Workflow", {"scriptPath": str(wf)}))
        assert reason is not None and f"check {wf}" in reason

    def test_a_missing_stamp_file_is_refused(self, tmp_path):
        guard = guard_with(tmp_path, "enforce")
        s = ready_session(tmp_path, guard)
        reason = decide(guard, payload(s, "Workflow", {"script": SCRIPT_TEXT}))
        assert reason is not None and GATE_SCRIPT in reason

    @pytest.mark.parametrize("content", ["{not json", "[1, 2]", '{"wf.js": {"at": "x"}}', '{"wf.js": "abc"}'])
    def test_an_unreadable_stamp_file_is_refused_with_that_reason(self, tmp_path, content):
        broken = tmp_path / "stamps.json"
        broken.write_text(content)
        guard = guard_with(tmp_path, "enforce", broken)
        s = ready_session(tmp_path, guard)
        reason = decide(guard, payload(s, "Workflow", {"script": SCRIPT_TEXT}))
        assert reason is not None and "cannot be read" in reason and str(broken) in reason

    def test_a_launch_by_name_has_no_stamp(self, tmp_path):
        guard = guard_with(tmp_path, "enforce", write_stamps(tmp_path / "stamps.json", SCRIPT_TEXT))
        s = ready_session(tmp_path, guard)
        reason = decide(guard, payload(s, "Workflow", {"name": "wf99"}))
        assert reason is not None and "no script" in reason

    def test_an_unreadable_script_file_is_refused(self, tmp_path):
        guard = guard_with(tmp_path, "enforce", write_stamps(tmp_path / "stamps.json", SCRIPT_TEXT))
        s = ready_session(tmp_path, guard)
        reason = decide(guard, payload(s, "Workflow", {"scriptPath": str(tmp_path / "gone.js")}))
        assert reason is not None and "gone.js" in reason and "cannot be read" in reason

    def test_a_relative_script_path_is_read_from_the_calls_folder(self, tmp_path):
        guard = guard_with(tmp_path, "enforce", write_stamps(tmp_path / "stamps.json", SCRIPT_TEXT))
        s = ready_session(tmp_path, guard)
        script_file(tmp_path)
        p = json.loads(payload(s, "Workflow", {"scriptPath": "wf99_test.js"}))
        p["cwd"] = str(tmp_path)
        assert decide(guard, json.dumps(p)) is None

    def test_a_refused_launch_holds_no_claim(self, tmp_path):
        """One run at a time claims a launch at its allow: a refused one must not block the stamped retry."""
        guard = guard_with(tmp_path, "enforce", write_stamps(tmp_path / "stamps.json", SCRIPT_TEXT))
        s = ready_session(tmp_path, guard)
        assert decide(guard, payload(s, "Workflow", {"script": "unstamped"})) is not None
        assert decide(guard, payload(s, "Workflow", {"script": SCRIPT_TEXT})) is None

    @staticmethod
    def _failed_run_session(tmp_path: Path, guard: Path) -> dict:
        """A session whose run failed (as TestResumeFloor in test_never_idle_gate.py builds it), sentinel live."""
        s = session(tmp_path, live=False)
        write_run_record(Path(s["session_dir"]), s["run_id"], "failed")
        live_sentinel(guard, s)
        return s

    @pytest.mark.parametrize("stamped,allowed", [(SCRIPT_TEXT, True), ("other", False)])
    def test_a_resume_needs_the_stamp_too(self, tmp_path, stamped, allowed):
        guard = guard_with(tmp_path, "enforce", write_stamps(tmp_path / "stamps.json", stamped))
        s = self._failed_run_session(tmp_path, guard)
        wf = script_file(tmp_path)
        reason = decide(guard, payload(s, "Workflow", {"scriptPath": str(wf), "resumeFromRunId": s["run_id"]}))
        if allowed:
            assert reason is None
        else:
            assert reason is not None and f"check {wf}" in reason

    def test_other_tools_are_untouched(self, tmp_path):
        guard = guard_with(tmp_path, "enforce")
        s = ready_session(tmp_path, guard)
        assert decide(guard, payload(s, "Bash", {"command": "ls"})) is None
        assert spend_log(guard) == []

    def test_an_earlier_refusal_keeps_its_own_reason(self, tmp_path):
        guard = guard_with(tmp_path, "enforce")
        s = quiet_session(tmp_path)                       # no sentinel
        reason = decide(guard, payload(s, "Workflow", {"script": SCRIPT_TEXT}))
        assert "sentinel" in reason and GATE_SCRIPT not in reason


class TestBadSetting:
    def test_an_unknown_value_refuses_launches_and_names_the_choices(self, tmp_path):
        guard = guard_with(tmp_path, "on", write_stamps(tmp_path / "stamps.json", SCRIPT_TEXT))
        s = ready_session(tmp_path, guard)
        reason = decide(guard, payload(s, "Workflow", {"script": SCRIPT_TEXT}))
        assert reason is not None and "'on'" in reason and "off, warn or enforce" in reason


# --- the guard with never_idle off decides launches in another place: the same rule holds there --

class TestWithNeverIdleOff:
    def test_enforce_refuses_an_unstamped_launch(self, tmp_path):
        guard = guard_with(tmp_path, "enforce", write_stamps(tmp_path / "stamps.json", "other"), never_idle=False)
        s = quiet_session(tmp_path)
        reason = decide(guard, payload(s, "Workflow", {"script": SCRIPT_TEXT}))
        assert reason is not None and GATE_SCRIPT in reason

    def test_enforce_lets_a_stamped_launch_through(self, tmp_path):
        guard = guard_with(tmp_path, "enforce", write_stamps(tmp_path / "stamps.json", SCRIPT_TEXT), never_idle=False)
        s = quiet_session(tmp_path)
        assert decide(guard, payload(s, "Workflow", {"script": SCRIPT_TEXT})) is None

    def test_warn_allows_with_one_line(self, tmp_path):
        guard = guard_with(tmp_path, None, never_idle=False)
        s = quiet_session(tmp_path)
        assert decide(guard, payload(s, "Workflow", {"script": SCRIPT_TEXT})) is None
        assert len(spend_log(guard)) == 1

    def test_off_allows_without_a_line(self, tmp_path):
        guard = guard_with(tmp_path, "off", never_idle=False)
        s = quiet_session(tmp_path)
        assert decide(guard, payload(s, "Workflow", {"script": SCRIPT_TEXT})) is None
        assert spend_log(guard) == []
