"""Tests for spend_audit.py.

Every input is built in tmp_path; nothing here reads a real transcript.
"""
import datetime as dt
import json
import os
import sys
import time
from pathlib import Path

import pytest

PACKAGE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PACKAGE))

import spend_audit as sa  # noqa: E402

UTC = dt.timezone.utc


def ts(day, hour, minute=0):
    return dt.datetime(2026, 12, day, hour, minute, tzinfo=UTC)


def iso(t):
    return t.strftime("%Y-%m-%dT%H:%M:%S.000Z")


def usage_line(mid, t, model="claude-opus-5-5", effort="high", inp=0, out=0, cw=0, cr=0):
    return json.dumps({
        "type": "assistant", "timestamp": iso(t), "effort": effort,
        "message": {"id": mid, "model": model, "usage": {
            "input_tokens": inp, "output_tokens": out,
            "cache_creation_input_tokens": cw, "cache_read_input_tokens": cr}}})


def write_lines(path, lines):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(x + "\n" for x in lines))


# ---------------------------------------------------------------- kind

@pytest.mark.parametrize("label,kind", [
    ("prereg", "plan"),
    ("widen-r3:plan", "plan"),
    ("prereg-critic-r1", "critic"),
    ("close", "critic"),
    ("widen-r3:build-fix-r3", "fix"),
    ("build-fix-r2", "fix"),
    ("widen-r4:read-fault-repair", "fix"),
    ("read-verify-r1", "verify"),
    ("verify-r1", "verify"),
    ("x:check-2", "verify"),
    ("ground:events", "build"),
    ("pull-tools", "build"),
    ("a:wire", "build"),
    ("a:read", "read"),
    ("a:refute-r2", "refute"),
    ("verdict", "verdict"),
    ("b:Synthesis", "synthesis"),
    ("ground:venues", "other"),
    ("measure", "other"),
    ("x:checks", "verify"),
    ("x:checks-build", "verify"),
    ("x:read_verify", "verify"),
    ("fix-build", "fix"),
    ("x:verify-read", "verify"),
])
def test_kind_from_last_part_of_label(label, kind):
    assert sa.classify_kind(label) == kind


def test_weighted_tokens_use_the_stated_weights():
    w = sa.weighted({"input": 100, "output": 200, "cache_write": 1000, "cache_read": 10000})
    assert w == pytest.approx(100 + 200 + 1250 + 1000)


# ---------------------------------------------------------------- transcripts

def test_repeated_message_id_counts_once_and_window_applies(tmp_path):
    p = tmp_path / "a.jsonl"
    write_lines(p, [
        usage_line("m1", ts(8, 1), out=10, cr=1000),
        usage_line("m1", ts(8, 1), out=10, cr=1000),   # same answer written twice
        usage_line("m2", ts(8, 2), out=5),
        usage_line("m0", ts(1, 2), out=999),            # before the window
        json.dumps({"type": "user", "message": {"content": "x"}}),
    ])
    msgs = sa.read_transcript(p, ts(7, 0).timestamp(), ts(22, 0).timestamp())
    assert sorted(m["id"] for m in msgs) == ["m1", "m2"]
    assert sum(m["output"] for m in msgs) == 15


def test_malformed_line_is_an_error_naming_file_and_line(tmp_path):
    p = tmp_path / "bad.jsonl"
    p.write_text(usage_line("m1", ts(8, 1), out=1) + "\n{not json\n" + usage_line("m2", ts(8, 2)) + "\n")
    with pytest.raises(sa.SpendError) as e:
        sa.read_transcript(p, 0, 2e10)
    assert "bad.jsonl" in str(e.value) and "line 2" in str(e.value)


def test_unfinished_last_line_of_a_live_file_is_skipped(tmp_path):
    p = tmp_path / "live.jsonl"
    p.write_text(usage_line("m1", ts(8, 1), out=7) + "\n" + '{"type": "assist')
    msgs = sa.read_transcript(p, 0, 2e10)
    assert [m["output"] for m in msgs] == [7]


def test_usage_missing_a_field_is_an_error(tmp_path):
    p = tmp_path / "u.jsonl"
    write_lines(p, [json.dumps({"type": "assistant", "timestamp": iso(ts(8, 1)),
                                "message": {"id": "m", "model": "x", "usage": {"input_tokens": 1}}})])
    with pytest.raises(sa.SpendError) as e:
        sa.read_transcript(p, 0, 2e10)
    assert "output_tokens" in str(e.value)


def _msg(t, cw=0, cr=0, inp=0):
    return {"ts": t, "input": inp, "output": 0, "cache_write": cw, "cache_read": cr}


def test_cache_rewrite_after_idle_gap_is_capped_at_the_earlier_context():
    msgs = [_msg(0, cw=50000),
            _msg(60, cr=50000, cw=1000),          # 1 minute later: a normal read
            _msg(60 + 600, cw=80000),             # 10 minutes later: context of 51000 written again, plus 29000 new
            _msg(60 + 660, cw=20000, cr=80000)]   # 1 minute later: new material, not a re-write
    assert sa.rewrites(msgs) == (1, 51000)


def test_only_a_finished_step_rerun_with_the_same_prompt_counts_as_waste():
    steps = [{"run": "r", "label": "build", "key": "k1", "status": "finished", "first_ts": 1, "weighted": 10.0},
             {"run": "r", "label": "build", "key": "k1", "status": "finished", "first_ts": 2, "weighted": 12.0},
             {"run": "r", "label": "plan", "key": "k2", "status": "finished", "first_ts": 3, "weighted": 5.0},
             {"run": "r", "label": "plan", "key": "k3", "status": "finished", "first_ts": 4, "weighted": 6.0},
             {"run": "r", "label": "read", "key": "k4", "status": "cut", "first_ts": 5, "weighted": 7.0},
             {"run": "r", "label": "read", "key": "k4", "status": "finished", "first_ts": 6, "weighted": 8.0}]
    n, w = sa.rerun_waste(steps)
    assert (n, w) == (1, 10.0)       # the first build was paid for and then run again unchanged


# ---------------------------------------------------------------- journal

def test_journal_status_finished_cut_paused_and_failed(tmp_path):
    j = tmp_path / "journal.jsonl"
    write_lines(j, [
        json.dumps({"type": "launched"}),
        json.dumps({"type": "started", "key": "k1", "agentId": "a1", "label": "x:build"}),
        json.dumps({"type": "result", "key": "k1", "agentId": "a1", "result": {"ok": 1}}),
        json.dumps({"type": "started", "key": "k2", "agentId": "a2", "label": "x:verify-r1"}),
        json.dumps({"type": "started", "key": "k3", "agentId": "a3", "label": "x:build-fix-r1"}),
        json.dumps({"type": "result", "key": "k3", "agentId": "a3", "result": "PAUSED_BY_USAGE_GUARD: room"}),
        json.dumps({"type": "started", "key": "k4", "agentId": "a4", "label": "read"}),
        json.dumps({"type": "failed", "key": "k4", "agentId": "a4"}),
    ])
    steps = {s["agentId"]: s for s in sa.read_journal(j)}
    assert steps["a1"]["status"] == "finished"
    assert steps["a2"]["status"] == "no_result"
    assert steps["a3"]["status"] == "cut"
    assert steps["a4"]["status"] == "no_result"
    assert steps["a3"]["label"] == "x:build-fix-r1"


def test_journal_a_finished_answer_that_only_mentions_the_pause_word_is_finished(tmp_path):
    """Only the shape a paused step returns counts as cut: the word at the start of the answer, or at the start
    of a text or list item inside it. A finished check that writes about the word mid-sentence was not cut."""
    j = tmp_path / "journal.jsonl"
    write_lines(j, [
        json.dumps({"type": "started", "key": "k1", "agentId": "a1", "label": "x:verify-r1"}),
        json.dumps({"type": "result", "key": "k1", "agentId": "a1", "result": {
            "pass": True, "findings": ["a step that returned PAUSED_BY_USAGE_GUARD is counted as cut"]}}),
        json.dumps({"type": "started", "key": "k2", "agentId": "a2", "label": "x:read"}),
        json.dumps({"type": "result", "key": "k2", "agentId": "a2", "result": "read it; no PAUSED_BY_USAGE_GUARD seen"}),
        json.dumps({"type": "started", "key": "k3", "agentId": "a3", "label": "x:build"}),
        json.dumps({"type": "result", "key": "k3", "agentId": "a3", "result": {"out": [1, "PAUSED_BY_USAGE_GUARD"]}}),
    ])
    steps = {s["agentId"]: s["status"] for s in sa.read_journal(j)}
    assert steps == {"a1": "finished", "a2": "finished", "a3": "cut"}


# ---------------------------------------------------------------- history and switches

def test_history_and_switch_log_are_read(tmp_path):
    h = tmp_path / "state_history.jsonl"
    write_lines(h, [json.dumps({"t": 200.0, "windows": {"seven_day": {"used_percentage": 5, "resets_at": 999}}}),
                    json.dumps({"t": 100.0, "windows": {"seven_day": {"used_percentage": 3, "resets_at": 999}}})])
    assert sa.read_history(h) == [(100.0, 3.0, 999.0), (200.0, 5.0, 999.0)]
    s = tmp_path / "cswap.log"
    s.write_text("2026-12-07T21:29:18 guard-switch 1 -> 2 result=switched reason=x\n"
                 "2026-12-08T01:00:00 guard-switch 2 -> 1 result=skipped reason=y\n"
                 "noise line\n")
    sw = sa.read_switches(s)
    assert len(sw) == 1 and sw[0][1:] == ("1", "2")
    assert sw[0][0] == dt.datetime(2026, 12, 7, 21, 29, 18).timestamp()


def test_history_line_without_seven_day_is_an_error(tmp_path):
    h = tmp_path / "state_history.jsonl"
    write_lines(h, [json.dumps({"t": 1.0, "windows": {}})])
    with pytest.raises(sa.SpendError) as e:
        sa.read_history(h)
    assert "seven_day" in str(e.value)


# ---------------------------------------------------------------- fit

def _fit_inputs(n_bins, noise=0.0):
    """Account 2 active all along; opus costs 2 points per million weighted tokens,
    fable 5; each 3-hour bin burns a different mix."""
    start = ts(8, 0).timestamp()
    switches = [(start - 3600, "1", "2")]
    history, events = [], []
    pct = 0.0
    history.append((start, pct, 9e9))
    for i in range(n_bins):
        a = start + i * 3 * 3600
        o = 0.5e6 * (1 + i % 3)
        f = 0.2e6 * (1 + (i * 7) % 4)
        events.append((a + 600, "claude-opus-5-5", o))
        events.append((a + 1200, "claude-fable-5-2", f))
        pct += 2 * o / 1e6 + 5 * f / 1e6 + (noise if i % 2 else -noise)
        history.append((a + 3 * 3600, pct, 9e9))
    return history, switches, events


def test_fit_recovers_known_rates():
    history, switches, events = _fit_inputs(12)
    fit = sa.fit_rates(history, switches, events, account="2", t0=ts(7, 0).timestamp(), t1=ts(22, 0).timestamp(), bin_hours=3)
    assert fit["n"] == 12
    assert fit["per_model"]["claude-opus-5-5"] == pytest.approx(2.0, rel=1e-6)
    assert fit["per_model"]["claude-fable-5-2"] == pytest.approx(5.0, rel=1e-6)
    assert fit["per_model_r2"] == pytest.approx(1.0)
    assert fit["ok"] is True


def test_fit_with_few_points_is_not_ok():
    history, switches, events = _fit_inputs(5)
    fit = sa.fit_rates(history, switches, events, account="2", t0=ts(7, 0).timestamp(), t1=ts(22, 0).timestamp(), bin_hours=3)
    assert fit["n"] == 5
    assert fit["ok"] is False


def test_fit_is_not_fooled_by_a_second_flat_series_read_in_between():
    """The history file mixes readings of two accounts that may share a reset time: a flat
    idle one (36) read between the rising active one's readings. A jump from 36 to the
    active level is not spend."""
    history, switches, events = _fit_inputs(12)
    mixed = list(history)
    for t, _p, r in history[:-1]:
        mixed.append((t + 1800, 36.0, r))
    mixed.sort()
    fit = sa.fit_rates(mixed, switches, events, account="2", t0=ts(7, 0).timestamp(), t1=ts(22, 0).timestamp(), bin_hours=3)
    # the rising series crosses 36 on its way up: each reading must stay with its own series
    assert fit["n"] == 12
    assert fit["ok"] is True
    assert fit["per_model"]["claude-opus-5-5"] == pytest.approx(2.0, rel=1e-6)
    assert fit["per_model"]["claude-fable-5-2"] == pytest.approx(5.0, rel=1e-6)


def test_fit_counts_idle_rises_and_busy_slices():
    start = ts(8, 0).timestamp()
    sw = [(start - 3600, "1", "2")]
    span = 3 * 3600
    # slice 1: 6 M spent, +3 points; slice 2: nothing spent, +2 points; slice 3: 10 M, +4 points
    hist = [(start, 0.0, 9e9), (start + span, 3.0, 9e9), (start + 2 * span, 5.0, 9e9), (start + 3 * span, 9.0, 9e9)]
    ev = [(start + 60, "claude-opus-5-5", 6e6), (start + 2 * span + 60, "claude-opus-5-5", 10e6)]
    fit = sa.fit_rates(hist, sw, ev, account="2", t0=start, t1=start + 3 * span, bin_hours=3)
    assert fit["n"] == 3
    assert fit["idle"] == {"n": 1, "points": 2.0}
    assert fit["busy"]["n"] == 2 and fit["busy"]["points"] == 7.0 and fit["busy"]["million"] == pytest.approx(16.0)
    assert fit["busy"]["ratio"] == pytest.approx(7.0 / 16.0)


def test_fit_ignores_time_when_the_other_account_was_active():
    history, switches, events = _fit_inputs(12)
    switches = [(history[0][0] - 3600, "2", "1")]   # account 1 active the whole time
    fit = sa.fit_rates(history, switches, events, account="2", t0=ts(7, 0).timestamp(), t1=ts(22, 0).timestamp(), bin_hours=3)
    assert fit["n"] == 0 and fit["ok"] is False and fit["points_per_million_weighted_tokens"] is None


# ---------------------------------------------------------------- end to end

POINTS_PER_MILLION = 2.0     # the rate the matched history is built with, for every model


def _session(tmp_path, n_bins=12, fresh_running=False, matched=False):
    """matched: a second finished build (three times the tokens), a main chat of 72 answers over 24 hours, and a
    history whose every rise is exactly POINTS_PER_MILLION per million weighted tokens the transcripts spent, so
    the fit holds. Otherwise the history comes from _fit_inputs and does not match the transcripts."""
    root = tmp_path / "proj"
    sess = root / "sess1"
    run = sess / "subagents" / "workflows" / "wf_1"
    start = ts(8, 0)
    spent = []          # (time, weighted tokens) of every answer written, each once
    # three steps: a build that finished, a verify that was cut, a fix paused by the guard
    steps = [("a1", "w:build", "finished", 1), ("a2", "w:verify-r1", "none", 1), ("a3", "w:build-fix-r1", "paused", 1)]
    if matched:
        steps.append(("a4", "w:build-r2", "finished", 3))
    journal = [json.dumps({"type": "launched"})]
    for i, (aid, label, how, x) in enumerate(steps):
        journal.append(json.dumps({"type": "started", "key": "k" + aid, "agentId": aid, "label": label}))
        if how == "finished":
            journal.append(json.dumps({"type": "result", "key": "k" + aid, "agentId": aid, "result": {"x": 1}}))
        if how == "paused":
            journal.append(json.dumps({"type": "result", "key": "k" + aid, "agentId": aid,
                                       "result": {"error": "PAUSED_BY_USAGE_GUARD"}}))
        t = start + dt.timedelta(hours=i)
        write_lines(run / ("agent-%s.jsonl" % aid), [
            usage_line(aid + "m1", t, out=1000 * x, cw=100000 * x, cr=0),
            usage_line(aid + "m2", t + dt.timedelta(minutes=1), out=2000 * x, cr=100000 * x),
            usage_line(aid + "m2", t + dt.timedelta(minutes=1), out=2000 * x, cr=100000 * x),
        ])
        spent += [(t, x * (1000 + 1.25 * 100000)), (t + dt.timedelta(minutes=1), x * (2000 + 0.1 * 100000))]
        (run / ("agent-%s.meta.json" % aid)).write_text(json.dumps({"description": label, "model": "claude-opus-5-5"}))
    write_lines(run / "journal.jsonl", journal)
    (sess / "workflows").mkdir(parents=True)
    (sess / "workflows" / "wf_1.json").write_text(json.dumps({"status": "failed", "workflowProgress": [
        {"type": "workflow_agent", "agentId": a, "label": l, "effort": "max"} for a, l in (("a1", "w:build"), ("a4", "w:build-r2"))]}))
    # main chat
    n_main = 72 if matched else 30
    main = [usage_line("c%d" % i, start + dt.timedelta(minutes=20 * i), model="claude-fable-5-2", effort="xhigh",
                       out=500, cr=200000) for i in range(n_main)]
    spent += [(start + dt.timedelta(minutes=20 * i), 500 + 0.1 * 200000) for i in range(n_main)]
    write_lines(root / "sess1.jsonl", main)
    # history: account 2 active, percent rises with use
    history, switches, events = _fit_inputs(n_bins)
    if matched:
        # a reading at every 3-hour edge from 7 Dec 21:00 (the window starts 7 Dec 00:00): the week's percent is the
        # rate times every token spent up to that moment (an answer on an edge belongs to the slice it ends)
        edges = [ts(7, 21) + dt.timedelta(hours=3 * k) for k in range(11)]
        history = [(e.timestamp(), POINTS_PER_MILLION * sum(w for t, w in spent if t <= e) / 1e6, 9e9) for e in edges]
    h = tmp_path / "state_history.jsonl"
    write_lines(h, [json.dumps({"t": t, "windows": {"seven_day": {"used_percentage": p, "resets_at": r}}})
                    for t, p, r in history])
    s = tmp_path / "cswap.log"
    s.write_text("2026-12-01T00:00:00 guard-switch 1 -> 2 result=switched reason=x\n")
    return sess, h, s


def _run(sess, h, s, out, extra=()):
    return sa.main(["--session-dir", str(sess), "--from", "2026-12-07", "--to", "2026-12-21",
                    "--out-dir", str(out), "--history", str(h), "--switch-log", str(s), *extra])


def test_end_to_end_writes_contract_and_short_report(tmp_path):
    sess, h, s = _session(tmp_path, matched=True)
    out = tmp_path / "out"
    assert _run(sess, h, s, out) == 0
    sizes = json.loads((out / "sizes.json").read_text())
    assert set(sizes) == {"built_at", "window", "unit", "fit", "sizes", "by_model_effort", "default"}
    assert sizes["window"] == ["2026-12-07", "2026-12-21"]
    assert sizes["unit"] == "percent of the account's week"
    assert set(sizes["fit"]) == {"points_per_million_weighted_tokens", "r2", "n", "ok", "note"}
    assert isinstance(sizes["fit"]["n"], int)
    # the history rises 2 points per million weighted tokens over 9 slices with spend: the fit holds
    assert sizes["fit"]["ok"] is True and sizes["fit"]["n"] == 9
    assert sizes["fit"]["points_per_million_weighted_tokens"] == pytest.approx(2.0)
    assert sizes["fit"]["r2"] == pytest.approx(1.0)
    # only the finished steps make a size; their effort comes from the run record. Each 1x step spends
    # 138,000 weighted tokens (0.276 points at 2 per million); the second build three times that (0.828).
    assert len(sizes["sizes"]) == 1
    row = sizes["sizes"][0]
    assert (row["model"], row["effort"], row["kind"], row["n"]) == ("claude-opus-5-5", "max", "build", 2)
    assert row["median"] == 0.552                    # (0.276 + 0.828) / 2
    assert row["p90"] == 0.773                       # 0.276 + 0.9 x 0.552 = 0.7728
    assert row["max"] == 0.828
    assert sizes["by_model_effort"] == {"claude-opus-5-5": {"max": {"n": 2, "median": 0.552, "p90": 0.773}}}
    assert sizes["default"] == 0.55                  # the median of the finished steps, two decimals
    report = (out / "audit_20261221.md").read_text().splitlines()
    assert 0 < len(report) <= 80
    text = "\n".join(report)
    assert "1.25" in text and "0.1" in text
    assert "@" not in text


def test_end_to_end_cut_steps_and_totals(tmp_path):
    sess, h, s = _session(tmp_path)
    out = tmp_path / "out"
    assert _run(sess, h, s, out) == 0
    data = json.loads((out / "audit_data.json").read_text())
    # each step: m1 = 1000 + 125000, m2 = 2000 + 10000 (the repeat counted once)
    per_step = 1000 + 1.25 * 100000 + 2000 + 0.1 * 100000
    steps = {x["agentId"]: x for x in data["steps"]}
    assert steps["a1"]["weighted"] == pytest.approx(per_step)
    assert steps["a2"]["status"] == "cut" and steps["a3"]["status"] == "cut"
    assert data["cut"]["count"] == 2
    assert data["cut"]["weighted"] == pytest.approx(2 * per_step)
    main_w = 30 * (500 + 0.1 * 200000)
    assert data["main_chat"]["weighted"] == pytest.approx(main_w)
    assert data["total_weighted"] == pytest.approx(3 * per_step + main_w)
    assert data["check"]["parts_sum_within_1pct"] is True


def test_fresh_step_without_result_in_a_run_without_record_is_running(tmp_path):
    sess, h, s = _session(tmp_path)
    (sess / "workflows" / "wf_1.json").unlink()
    now = time.time()
    os.utime(sess / "subagents" / "workflows" / "wf_1" / "agent-a2.jsonl", (now, now))
    out = tmp_path / "out"
    assert _run(sess, h, s, out) == 0
    data = json.loads((out / "audit_data.json").read_text())
    steps = {x["agentId"]: x for x in data["steps"]}
    assert steps["a2"]["status"] == "running"
    assert steps["a3"]["status"] == "cut"          # paused by the guard is cut whatever its age
    assert steps["a2"]["effort"] == "high"         # no record, no effort in meta: read from the transcript


def test_fit_not_ok_nulls_every_size(tmp_path):
    sess, h, s = _session(tmp_path, n_bins=4)
    out = tmp_path / "out"
    assert _run(sess, h, s, out) == 0
    sizes = json.loads((out / "sizes.json").read_text())
    assert sizes["fit"]["ok"] is False
    for row in sizes["sizes"]:
        assert row["median"] is None and row["p90"] is None and row["max"] is None
    for eff in sizes["by_model_effort"].values():
        for v in eff.values():
            assert v["median"] is None and v["p90"] is None
    assert sizes["default"] == 1.75


def test_bad_input_fails_loud_with_exit_code(tmp_path, capsys):
    sess, h, s = _session(tmp_path)
    with open(sess / "subagents" / "workflows" / "wf_1" / "journal.jsonl", "a") as f:
        f.write("{broken\n")
        f.write(json.dumps({"type": "launched"}) + "\n")
    out = tmp_path / "out"
    assert _run(sess, h, s, out) == 2
    err = capsys.readouterr().err
    assert "journal.jsonl" in err
    assert not (out / "sizes.json").exists()


def test_missing_session_dir_fails_loud(tmp_path, capsys):
    _, h, s = _session(tmp_path)
    assert _run(tmp_path / "nope", h, s, tmp_path / "out") == 2
    assert "nope" in capsys.readouterr().err
