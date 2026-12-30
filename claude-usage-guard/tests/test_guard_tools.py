"""Two tools around the usage guard:

guard_workflow_line.py  sets the run stop in the guard's config: the global workflow_threshold, and since
                        2026-12-06 a stop of its own per account (account_workflow_threshold).
guard_install_from_copy.py  installs a build's changed files from a copy into the live folder, refusing when
                        live moved since the copy was made.

Everything runs on tmp_path: the tools' config path is pointed at a scratch file, the folders are scratch.
"""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

TOOLS = Path(__file__).resolve().parent.parent


def load(name: str):
    spec = importlib.util.spec_from_file_location(f"op_{name}", TOOLS / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# --- guard_workflow_line.py -------------------------------------------------------------------------------

BEFORE = {"threshold": 1.0, "workflow_threshold": 0.93, "autonomous_cap": 0.95,
          "account_autonomous_cap": {"2": 0.97}, "never_idle": True, "windows": ["five_hour", "seven_day"]}


@pytest.fixture
def line_tool(tmp_path, monkeypatch):
    cfg = tmp_path / "config.json"
    cfg.write_text(json.dumps(BEFORE, indent=2))
    mod = load("guard_workflow_line")
    monkeypatch.setattr(mod, "CFG", cfg)
    return mod, cfg


def after(cfg: Path) -> dict:
    return json.loads(cfg.read_text())


class TestSetAccount:
    def test_it_writes_the_accounts_stop(self, line_tool):
        mod, cfg = line_tool
        mod.main(["set-account", "2", "0.97"])
        assert after(cfg)["account_workflow_threshold"] == {"2": 0.97}

    def test_it_touches_nothing_else(self, line_tool):
        mod, cfg = line_tool
        mod.main(["set-account", "2", "0.97"])
        rest = {k: v for k, v in after(cfg).items() if k != "account_workflow_threshold"}
        assert rest == BEFORE

    def test_it_keeps_the_other_accounts_entries(self, line_tool):
        mod, cfg = line_tool
        mod.main(["set-account", "2", "0.97"])
        mod.main(["set-account", "1", "0.93"])
        assert after(cfg)["account_workflow_threshold"] == {"2": 0.97, "1": 0.93}

    @pytest.mark.parametrize("bad", ["0.4", "1.01", "x", "nan"])
    def test_a_share_out_of_range_is_a_usage_error_and_writes_nothing(self, line_tool, bad):
        mod, cfg = line_tool
        assert (mod.main(["set-account", "2", bad]), after(cfg)) == (2, BEFORE)

    def test_an_account_that_is_not_a_number_is_a_usage_error(self, line_tool):
        mod, cfg = line_tool
        assert (mod.main(["set-account", "first", "0.97"]), after(cfg)) == (2, BEFORE)


class TestUnsetAccount:
    def test_it_removes_only_its_entry(self, line_tool):
        mod, cfg = line_tool
        mod.main(["set-account", "2", "0.97"])
        mod.main(["set-account", "1", "0.93"])
        mod.main(["unset-account", "2"])
        assert after(cfg)["account_workflow_threshold"] == {"1": 0.93}

    def test_it_touches_nothing_else(self, line_tool):
        mod, cfg = line_tool
        mod.main(["set-account", "2", "0.97"])
        mod.main(["unset-account", "2"])
        rest = {k: v for k, v in after(cfg).items() if k != "account_workflow_threshold"}
        assert rest == BEFORE


class TestShowAndSet:
    def test_show_prints_the_new_key(self, line_tool, capsys):
        mod, _cfg = line_tool
        mod.main(["set-account", "2", "0.97"])
        capsys.readouterr()
        mod.main(["show"])
        assert "account_workflow_threshold: {'2': 0.97}" in capsys.readouterr().out

    def test_set_still_moves_the_global_stop_only(self, line_tool):
        mod, cfg = line_tool
        mod.main(["set", "0.9"])
        assert after(cfg) == dict(BEFORE, workflow_threshold=0.9)

    def test_no_arguments_is_a_usage_error(self, line_tool):
        mod, _cfg = line_tool
        assert mod.main([]) == 2


# --- guard_install_from_copy.py -----------------------------------------------------------------------------

def tree(root: Path, files: dict) -> Path:
    for rel, text in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
    return root


def contents(root: Path) -> dict:
    return {str(p.relative_to(root)): p.read_text() for p in sorted(root.rglob("*")) if p.is_file()}


ORIGINAL = {"guard_common.py": "X = 1\n", "scopes.py": "import guard_common\n", "gate.py": "import scopes\n",
            "README.md": "old\n", "tests/test_a.py": "a\n", "untouched.py": "same\n"}


@pytest.fixture
def folders(tmp_path):
    """base and live: the live folder when the copy was made; work: the build (scopes and gate changed,
    a new module and a new test, caches that must be skipped, and a file deleted in work)."""
    base = tree(tmp_path / "base", ORIGINAL)
    live = tree(tmp_path / "live", ORIGINAL)
    work = tree(tmp_path / "work", dict(ORIGINAL, **{
        "scopes.py": "import guard_common\nimport account_lines\n", "gate.py": "import scopes\n# new\n",
        "account_lines.py": "Y = 2\n", "tests/test_b.py": "b\n",
        "__pycache__/scopes.cpython-39.pyc": "bytecode", ".pytest_cache/v/x": "cache", "stray.pyc": "bytecode"}))
    (work / "untouched.py").unlink()
    return base, work, live


def install(folders, action: str = "install") -> int:
    base, work, live = folders
    return load("guard_install_from_copy").main([action, "--base", str(base), "--work", str(work), "--live", str(live)])


class TestInstallFromCopy:
    def test_it_copies_exactly_the_new_and_changed_files(self, folders):
        _base, work, live = folders
        install(folders)
        changed = {k: v for k, v in contents(live).items() if ORIGINAL.get(k) != v}
        assert changed == {k: contents(work)[k] for k in ("account_lines.py", "gate.py", "scopes.py", "tests/test_b.py")}

    def test_it_leaves_every_other_file_alone(self, folders):
        _base, _work, live = folders
        install(folders)
        kept = {k: v for k, v in contents(live).items() if k in ("guard_common.py", "README.md", "tests/test_a.py",
                                                                 "untouched.py")}
        assert kept == {k: ORIGINAL[k] for k in ("guard_common.py", "README.md", "tests/test_a.py", "untouched.py")}

    def test_it_never_copies_a_cache(self, folders):
        _base, _work, live = folders
        install(folders)
        assert [k for k in contents(live) if "cache" in k or k.endswith(".pyc")] == []

    def test_it_exits_0_when_done(self, folders):
        assert install(folders) == 0

    def test_it_refuses_when_live_moved_and_copies_nothing(self, folders):
        _base, _work, live = folders
        (live / "gate.py").write_text("import scopes\n# someone else's edit\n")
        before = contents(live)
        assert (install(folders), contents(live)) == (1, before)

    def test_it_refuses_when_a_new_file_already_exists_in_live(self, folders):
        _base, _work, live = folders
        (live / "account_lines.py").write_text("Y = 3\n")
        before = contents(live)
        assert (install(folders), contents(live)) == (1, before)

    def test_check_copies_nothing(self, folders):
        _base, _work, live = folders
        before = contents(live)
        assert (install(folders, "check"), contents(live)) == (0, before)

    def test_check_refuses_when_live_moved(self, folders):
        _base, _work, live = folders
        (live / "scopes.py").write_text("moved\n")
        assert install(folders, "check") == 1

    def test_a_missing_folder_is_a_usage_error(self, folders, tmp_path):
        base, work, _live = folders
        mod = load("guard_install_from_copy")
        assert mod.main(["install", "--base", str(base), "--work", str(work), "--live", str(tmp_path / "nope")]) == 2

    def test_the_order_puts_new_files_first_then_callees_before_callers(self, folders, capsys):
        install(folders, "check")
        lines = [ln.split()[-1] for ln in capsys.readouterr().out.splitlines() if ln.startswith("  ")]
        assert lines == ["account_lines.py", "tests/test_b.py", "scopes.py", "gate.py"]

    def test_the_copied_file_keeps_the_live_files_mode(self, folders):
        _base, _work, live = folders
        (live / "gate.py").chmod(0o755)
        install(folders)
        assert (live / "gate.py").stat().st_mode & 0o777 == 0o755


LISTED = ("account_lines.py", "gate.py", "scopes.py", "tests/test_b.py")


def listed_in(root: Path) -> dict:
    have = contents(root)
    return {k: have.get(k) for k in LISTED}


class TestAnInstallThatStoppedHalfway:
    """verify r1, must-fix 2: a copy that fails midway (an OSError, Ctrl-C, the session killed) leaves live
    holding part of the build; a re-run must finish it, not refuse."""

    def test_a_rerun_finishes_an_install_a_failed_copy_stopped(self, folders):
        _base, work, live = folders
        (live / "tests").chmod(0o555)          # tests/test_b.py cannot be written: a real OSError after 1 copy
        first = install(folders)
        (live / "tests").chmod(0o755)
        second = install(folders)
        assert (first, second, listed_in(live)) == (1, 0, listed_in(work))

    def test_files_live_already_holds_from_work_count_as_done(self, folders):
        _base, work, live = folders
        for rel in ("account_lines.py", "scopes.py"):
            (live / rel).write_text((work / rel).read_text())
        assert (install(folders), listed_in(live)) == (0, listed_in(work))

    def test_check_accepts_a_live_folder_halfway_through_the_install(self, folders):
        _base, work, live = folders
        (live / "account_lines.py").write_text((work / "account_lines.py").read_text())
        assert install(folders, "check") == 0

    def test_a_file_that_differs_from_both_base_and_work_still_refuses(self, folders):
        _base, work, live = folders
        (live / "account_lines.py").write_text((work / "account_lines.py").read_text())
        (live / "scopes.py").write_text("import guard_common\n# someone else's edit\n")
        before = contents(live)
        assert (install(folders), contents(live)) == (1, before)


class TestAModuleWhoseImportsCannotBeRead:
    """verify r1, must-fix 2: the callee-first order needs every changed module's imports; one that cannot be
    read or parsed stops the tool before the first copy (it would otherwise sort as importing nothing)."""

    def test_an_unparsable_changed_module_stops_the_install_before_any_copy(self, folders):
        _base, work, live = folders
        (work / "gate.py").write_text("import scopes\ndef broken(:\n")
        before = contents(live)
        assert (install(folders), contents(live)) == (1, before)

    def test_an_unreadable_changed_module_stops_the_install_before_any_copy(self, folders):
        _base, work, live = folders
        (work / "scopes.py").chmod(0)
        before = contents(live)
        result = install(folders)
        (work / "scopes.py").chmod(0o644)
        assert (result, contents(live)) == (1, before)

    def test_check_names_the_module(self, folders, capsys):
        _base, work, _live = folders
        (work / "gate.py").write_text("import scopes\ndef broken(:\n")
        assert (install(folders, "check"), "gate.py" in capsys.readouterr().out.split("REFUSED", 1)[-1]) == (1, True)
