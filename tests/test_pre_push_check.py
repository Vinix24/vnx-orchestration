"""vnx pre-push-check: selection (incl. tests that read a file by name or glob), steps, plug-in."""

from __future__ import annotations

import importlib.util
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("pre_push_check", REPO / "scripts/ci/pre_push_check.py")
pps = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(pps)

HAS_PY311 = shutil.which("python3.11") is not None
needs_py311 = pytest.mark.skipif(not HAS_PY311, reason="python3.11 not installed")


# --- selection: the six tests the shadow missed ---------------------------------------------------

@pytest.mark.parametrize("touched, test", [
    ("tests/fixtures/operator_names/findings.tsv", "tests/test_no_operator_defaults.py"),
    ("scripts/ci/some_new_gate.py", "tests/test_ci_red_on_base_selection.py"),
    ("CLAUDE.md", "tests/test_project_claude_md_build_rules.py"),
    ("schemas/migrations/0099_new.sql", "tests/test_oi_track_bridge.py"),
    ("scripts/lib/vnx_paths.sh", "tests/test_vnx_paths_shell_worktree.py"),
    ("scripts/lib/brand_new_module.py", "tests/test_receipt_ci_guard.py"),
])
def test_missed_test_is_selected_by_reason_d(touched, test):
    selected = pps.select_tests(REPO, [touched])
    assert test in selected, sorted(selected)[:5]
    assert any(r.startswith("d:") for r in selected[test])


@pytest.mark.parametrize("touched, test", [
    ("scripts/ci/operator_names.py", "tests/test_no_operator_defaults.py"),
    ("scripts/lib/migration_linter.py", "tests/test_w_init_project_id_threading.py"),
])
def test_operator_guard_readers_select_their_tests(touched, test):
    selected = pps.select_tests(REPO, [touched])
    assert test in selected
    assert any(reason.startswith("c:") for reason in selected[test])


def _tests_tree(tmp_path, files):
    for rel, text in files.items():
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
    return tmp_path


def test_reason_a_touched_test_file(tmp_path):
    _tests_tree(tmp_path, {"tests/test_x.py": "def test_x(): pass\n"})
    assert "a: touched test [tests/test_x.py]" in pps.select_tests(tmp_path, ["tests/test_x.py"])["tests/test_x.py"]


def test_reason_b_neighbour_by_name(tmp_path):
    _tests_tree(tmp_path, {"tests/test_foo.py": "", "tests/test_foo_more.py": "", "tests/test_foobar.py": ""})
    sel = pps.select_tests(tmp_path, ["scripts/lib/foo.py"])
    assert set(sel) == {"tests/test_foo.py", "tests/test_foo_more.py"}


def test_reason_c_imports_module(tmp_path):
    _tests_tree(tmp_path, {
        "tests/test_a.py": "import foo\n",
        "tests/test_b.py": "from foo import bar\n",
        "tests/test_c.py": "import importlib\nimportlib.import_module('foo')\n",
        "tests/test_d.py": "import other\n",
    })
    sel = pps.select_tests(tmp_path, ["scripts/foo.py"])
    assert set(sel) == {"tests/test_a.py", "tests/test_b.py", "tests/test_c.py"}
    assert all(r.startswith("c:") for rs in sel.values() for r in rs)


def test_unparseable_test_is_still_matched_by_text(tmp_path):
    _tests_tree(tmp_path, {"tests/test_bad.py": "def (:\n 'scripts/lib/foo.py'\n"})
    assert "tests/test_bad.py" in pps.select_tests(tmp_path, ["scripts/lib/foo.py"])


def test_single_segment_dir_needs_a_glob(tmp_path):
    _tests_tree(tmp_path, {
        "tests/test_plain.py": "X = ROOT / 'scripts'\n",
        "tests/test_globs.py": "X = ROOT / 'scripts'\nlist(X.rglob('*.py'))\n",
    })
    assert set(pps.select_tests(tmp_path, ["scripts/lib/a.py"])) == {"tests/test_globs.py"}


# --- the steps, on a throwaway repo -------------------------------------------------------------

def _git(repo, *args):
    subprocess.run(["git", "-C", str(repo), "-c", "user.email=t@t", "-c", "user.name=t", *args],
                   check=True, capture_output=True)


def _repo(tmp_path, with_scripts=True):
    repo = tmp_path / "repo"
    repo.mkdir()
    if with_scripts:
        for rel in ("scripts/ci_lint_patterns.py", "scripts/ci/check_function_size_ratchet.py",
                    "scripts/lib/function_size_gate.py", "scripts/ci/pre_push_check.py"):
            (repo / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(REPO / rel, repo / rel)
    (repo / "README.md").write_text("x\n", encoding="utf-8")
    (repo / ".gitignore").write_text("__pycache__/\n.pytest_cache/\n", encoding="utf-8")
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "base")
    _git(repo, "checkout", "-qb", "work")
    return repo


def _commit(repo, files):
    for rel, text in files.items():
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text(text, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "work")


def _run(repo, capsys):
    code = pps.main(["--repo", str(repo), "--base", "main"])
    return code, capsys.readouterr().out


@needs_py311
def test_compile_red_on_a_312_only_construct(tmp_path, capsys):
    repo = _repo(tmp_path)
    _commit(repo, {"scripts/new312.py": "type X = int\n"})
    code, out = _run(repo, capsys)
    assert code == 1
    assert "[RED] compile" in out and pps.RED_TAIL in out


def test_compile_red_when_python311_is_missing(tmp_path, capsys, monkeypatch):
    repo = _repo(tmp_path)
    _commit(repo, {"scripts/ok.py": "X = 1\n"})
    monkeypatch.setattr(pps.shutil, "which", lambda name: None)
    code, out = _run(repo, capsys)
    assert code == 1
    assert "python3.11 not found: CI compiles on 3.11" in out


@needs_py311
def test_lint_red_on_added_silent_except_and_untouched_file_does_not_count(tmp_path, capsys):
    bad = "try:\n    pass\nexcept:\n    pass\n"
    repo = _repo(tmp_path)
    _commit(repo, {"scripts/untouched.py": bad})
    _git(repo, "checkout", "-q", "main")
    _git(repo, "merge", "-q", "work")
    _git(repo, "checkout", "-qb", "work2")
    _commit(repo, {"scripts/clean.py": "X = 1\n"})
    code, out = _run(repo, capsys)
    assert code == 0, out
    _commit(repo, {"scripts/dirty.py": bad})
    code, out = _run(repo, capsys)
    assert code == 1
    assert "[RED] lint patterns" in out and "dirty.py" not in out.split("[RED] lint patterns")[0]


@needs_py311
def test_ratchet_red_on_function_grown_past_limit(tmp_path, capsys):
    repo = _repo(tmp_path)
    small = "def big():\n" + "".join(f"    x{i} = {i}\n" for i in range(10)) + "    return 1\n"
    _commit(repo, {"scripts/lib/grow.py": small})
    _git(repo, "checkout", "-q", "main")
    _git(repo, "merge", "-q", "work")
    _git(repo, "checkout", "-qb", "work2")
    _commit(repo, {"scripts/lib/grow.py": "def big():\n" + "".join(f"    x{i} = {i}\n" for i in range(90)) + "    return 1\n"})
    code, out = _run(repo, capsys)
    assert code == 1
    assert "[RED] ratchet" in out and "big" in out


@needs_py311
def test_green_run_prints_no_test_selects_and_exits_zero(tmp_path, capsys):
    repo = _repo(tmp_path)
    _commit(repo, {"scripts/lib/foo.py": "X = 1\n"})
    code, out = _run(repo, capsys)
    assert code == 0, out
    assert "no test selects scripts/lib/foo.py" in out
    assert "pre-push check: GREEN" in out


@needs_py311
def test_failing_selected_test_is_red(tmp_path, capsys):
    repo = _repo(tmp_path)
    _commit(repo, {"scripts/lib/foo.py": "X = 1\n", "tests/test_foo.py": "def test_x():\n    assert False\n"})
    code, out = _run(repo, capsys)
    assert code == 1
    assert "[RED] tests" in out and pps.RED_TAIL in out


def test_missing_scripts_are_skipped_with_a_line(tmp_path, capsys):
    repo = _repo(tmp_path)
    _commit(repo, {"scripts/lib/foo.py": "X = 1\n"})
    (repo / "scripts/ci/check_function_size_ratchet.py").unlink()
    code, out = _run(repo, capsys)
    assert "skipped: ratchet (scripts/ci/check_function_size_ratchet.py not in this repo)" in out


# --- the plug-in ----------------------------------------------------------------------------------

def _config(repo, text):
    (repo / ".vnx").mkdir(exist_ok=True)
    (repo / ".vnx/config.yml").write_text(text, encoding="utf-8")


def test_plugin_command_failure_is_red_and_named(tmp_path, capsys):
    repo = _repo(tmp_path)
    _config(repo, 'pre_push_command: "exit 3"\n')
    code, out = _run(repo, capsys)
    assert code == 1
    assert "pre_push_command: exit 3" in out and pps.RED_TAIL in out


def test_plugin_command_success_skips_default_steps(tmp_path, capsys):
    repo = _repo(tmp_path)
    _commit(repo, {"scripts/new312.py": "type X = int\n"})
    _config(repo, "other: 1\npre_push_command: 'true'\n")
    code, out = _run(repo, capsys)
    assert code == 0
    assert "compile" not in out and "pre_push_command: true" in out


@pytest.mark.parametrize("cfg", ["", "pre_push_command:\n", "pre_push_command: ''\n", "garbage line\n", "x: 1\n"])
def test_no_command_and_no_scripts_exits_zero_with_notice(tmp_path, capsys, cfg):
    repo = _repo(tmp_path, with_scripts=False)
    _config(repo, cfg)
    code, out = _run(repo, capsys)
    assert code == 0
    assert pps.NO_COMMAND in out


# --- bad input and the CLI ------------------------------------------------------------------------

def test_unknown_base_is_exit_2(tmp_path, capsys):
    repo = _repo(tmp_path)
    assert pps.main(["--repo", str(repo), "--base", "nope/none"]) == 2


def test_not_a_repo_is_exit_2(tmp_path, capsys):
    assert pps.main(["--repo", str(tmp_path)]) == 2
    assert pps.main(["--repo", str(tmp_path / "absent")]) == 2


def test_command_option_wins_and_an_empty_one_is_no_option(tmp_path, capsys):
    repo, rec = _repo(tmp_path, with_scripts=False), tmp_path / "r.json"
    _commit(repo, {".vnx/config.yml": "pre_push_command: echo from-file; exit 1\n"})

    def run(*extra):
        code = pps.main(["--repo", str(repo), "--base", "main", "--record", str(rec), *extra])
        return code, capsys.readouterr().out, json.loads(rec.read_text())
    plain = run()
    assert plain[0] == 1 and "from-file" in plain[2]["lines"]
    assert run("--command", "") == run("--command= ") == plain
    code, out, _ = run("--command=echo from-option")
    assert code == 0 and "from-option" in out and "from-file" not in out


def test_unreadable_config_is_exit_2(tmp_path, capsys):
    repo = _repo(tmp_path)
    (repo / ".vnx").mkdir()
    (repo / ".vnx/config.yml").write_bytes(b"\xff\xfe\x00bad")
    assert pps.main(["--repo", str(repo), "--base", "main"]) == 2


def test_bin_vnx_pre_push_check_reaches_the_script():
    done = subprocess.run([str(REPO / "bin" / "vnx"), "pre-push-check", "--help"],
                          capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    assert "pre_push_check.py" in done.stdout and "--base" in done.stdout


# --- step timeout -----------------------------------------------------------------------------

def _expire(*args, **kwargs):
    raise subprocess.TimeoutExpired(cmd=args[0], timeout=kwargs.get("timeout", 0))


def test_step_that_sleeps_past_the_timeout_is_red_with_reason_timeout(tmp_path, capsys, monkeypatch):
    repo = _repo(tmp_path)
    _commit(repo, {"scripts/new.py": "X = 1\n"})
    monkeypatch.setattr(pps.subprocess, "run", _expire)
    code = pps.guarded("ratchet", lambda: pps.step_ratchet(repo, "main"))
    out = capsys.readouterr().out
    assert code is False
    assert "[RED] ratchet: timeout (reason: timeout" in out


def test_timeout_reaches_the_run_as_a_red_exit(tmp_path, capsys, monkeypatch):
    repo = _repo(tmp_path)
    _commit(repo, {"scripts/lib/foo.py": "X = 1\n", "tests/test_foo.py": "def test_x():\n    pass\n"})
    real_run = subprocess.run

    def run(cmd, *args, **kwargs):
        if isinstance(cmd, list) and "pytest" in cmd:
            _expire(cmd, **kwargs)
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(pps.subprocess, "run", run)
    code, out = _run(repo, capsys)
    assert code == 1
    assert "[RED] tests: timeout (reason: timeout" in out and pps.RED_TAIL in out


def test_plugin_command_timeout_is_red(tmp_path, capsys, monkeypatch):
    repo = _repo(tmp_path)
    _config(repo, 'pre_push_command: "sleep 1000"\n')
    real_run = subprocess.run

    def run(cmd, *args, **kwargs):
        if kwargs.get("shell"):
            _expire(cmd, **kwargs)
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(pps.subprocess, "run", run)
    code, out = _run(repo, capsys)
    assert code == 1
    assert "reason: timeout" in out and pps.RED_TAIL in out


def test_step_timeout_env_override_and_default(monkeypatch):
    monkeypatch.delenv(pps.STEP_TIMEOUT_ENV, raising=False)
    assert pps.step_timeout() == pps.DEFAULT_STEP_TIMEOUT
    monkeypatch.setenv(pps.STEP_TIMEOUT_ENV, "12.5")
    assert pps.step_timeout() == 12.5


@pytest.mark.parametrize("bad", ["abc", "0", "-3", "inf", "nan"])
def test_bad_step_timeout_is_bad_input_not_a_silent_default(monkeypatch, bad):
    monkeypatch.setenv(pps.STEP_TIMEOUT_ENV, bad)
    with pytest.raises(pps.BadInput):
        pps.step_timeout()


def _record_run(repo, tmp_path):
    rec = tmp_path / "r.json"
    code = pps.main(["--repo", str(repo), "--base", "main", "--record", str(rec)])
    return code, (json.loads(rec.read_text()) if rec.exists() else None)


def test_record_green_then_dirty_and_the_report_dir_is_not_dirt(tmp_path):
    repo = _repo(tmp_path)
    _commit(repo, {"README.md": "y\n"})
    (repo / ".vnx" / "report").mkdir(parents=True)
    (repo / ".vnx" / "report" / "d.md").write_text("report\n")
    code, rec = _record_run(repo, tmp_path / "repo" / ".vnx" / "report")
    assert (code, rec["verdict"], len(rec["head_sha"]), len(rec["tree"])) == (0, "green", 40, 40)
    (repo / "new.py").write_text("x\n")
    assert _record_run(repo, tmp_path)[1]["verdict"] == "dirty"


def test_record_red_is_masked_and_capped(tmp_path, capsys):
    canary = "ghp_" + "a1B2c3D4e5F6" * 3
    repo = _repo(tmp_path)
    _commit(repo, {"scripts/lib/m.py": "x = 1\n", "tests/test_m.py": f"def test_m():\n    print('{canary}')\n    assert False\n"})
    code, rec = _record_run(repo, tmp_path)
    assert (code, rec["verdict"]) == (1, "red") and pps.RED_TAIL in rec["lines"]
    assert canary in capsys.readouterr().out and canary not in json.dumps(rec)
    capped = pps.record_lines("\n".join(f"{i} " + "x" * 400 for i in range(200)))
    assert len(capped) <= 60 and len("\n".join(capped).encode()) <= 8 * 1024 and capped[-1].startswith("199 ")


def test_consumer_repo_with_a_lint_script_runs_no_default_steps(tmp_path):
    repo = _repo(tmp_path, with_scripts=False)
    _commit(repo, {"scripts/ci_lint_patterns.py": "raise SystemExit(1)\n"})
    code, rec = _record_run(repo, tmp_path)
    assert (code, rec["verdict"]) == (0, "no_command")


def test_old_record_is_gone_after_bad_input_or_a_run_that_dies(tmp_path, monkeypatch):
    repo, rec = _repo(tmp_path), tmp_path / "r.json"
    rec.write_text('{"verdict": "green"}')
    assert pps.main(["--repo", str(tmp_path), "--record", str(rec)]) == 2 and not rec.exists()
    rec.write_text('{"verdict": "green"}')
    monkeypatch.setattr(pps, "run_check", lambda *a: (_ for _ in ()).throw(KeyboardInterrupt()))
    with pytest.raises(KeyboardInterrupt):
        _record_run(repo, tmp_path)
    assert not rec.exists()


def test_tests_step_has_no_operator_git_identity(tmp_path, monkeypatch):
    (tmp_path / ".gitconfig").write_text("[user]\n\tname = Op\n\temail = op@example.com\n")
    for key in ("GIT_AUTHOR_NAME", "GIT_COMMITTER_EMAIL", "EMAIL"):
        monkeypatch.setenv(key, "op@example.com")
    monkeypatch.setenv("HOME", str(tmp_path))
    subprocess.run(["git", "init", "-q", str(tmp_path / "r")], check=True, capture_output=True)
    cmd = ["git", "-C", str(tmp_path / "r"), "commit", "-q", "--allow-empty", "-m", "x"]
    assert subprocess.run(cmd, env=pps.ci_env(), capture_output=True).returncode != 0


@pytest.mark.parametrize("plugin", [False, True])
def test_record_green_run_is_not_dirtied_by_its_own_test_cache(tmp_path, monkeypatch, plugin):
    monkeypatch.delenv("PYTEST_ADDOPTS", raising=False)
    monkeypatch.delenv("PYTHONDONTWRITEBYTECODE", raising=False)
    repo = _repo(tmp_path)
    # neither cache is ignored for the plug-in; the default steps keep the fabric's __pycache__ line
    (repo / ".gitignore").write_text("" if plugin else "__pycache__/\n", encoding="utf-8")
    files = {"tests/test_ok.py": "def test_ok():\n    assert True\n"}
    if plugin:
        files[".vnx/config.yml"] = f'pre_push_command: "{sys.executable} -m pytest -q tests"\n'
    _commit(repo, files)
    code, rec = _record_run(repo, tmp_path)
    assert (code, rec["verdict"]) == (0, "green")
    assert not (repo / ".pytest_cache").exists()


# --- failures that are already red on the merge base ------------------------------------------------

_OLD = "def test_old():\n    assert False\n"
_PASSES = "def test_new():\n    assert True\n"
_BREAKS = "def test_new():\n    assert False\n"
_OLD_ID, _NEW_ID = "tests/test_foo.py::test_old", "tests/test_foo.py::test_new"


def _based_repo(tmp_path, monkeypatch, base_files, head_files):
    """base_files are committed on main, head_files on the branch; temp copies land in tmp_path/scratch."""
    repo = _repo(tmp_path)
    _commit(repo, {"scripts/lib/foo.py": "X = 1\n", **base_files})
    _git(repo, "checkout", "-q", "main")
    _git(repo, "merge", "-q", "work")
    _git(repo, "checkout", "-qb", "work2")
    _commit(repo, {"scripts/lib/foo.py": "X = 2\n", **head_files})
    (tmp_path / "scratch").mkdir()
    monkeypatch.setattr(pps.tempfile, "tempdir", str(tmp_path / "scratch"))
    return repo


@needs_py311
@pytest.mark.parametrize("base_src, head_src, verdict, old, new", [
    (_OLD, _OLD + "# touched\n", "green", [_OLD_ID], []),
    (_PASSES, _BREAKS, "red", [], [_NEW_ID]),
    (_OLD + _PASSES, _OLD + _BREAKS, "red", [_OLD_ID], [_NEW_ID]),
    (_OLD, _OLD + _BREAKS, "red", [_OLD_ID], [_NEW_ID]),
])
def test_only_failures_new_on_the_head_are_red(tmp_path, monkeypatch, base_src, head_src, verdict, old, new):
    repo = _based_repo(tmp_path, monkeypatch, {"tests/test_foo.py": base_src}, {"tests/test_foo.py": head_src})
    _, rec = _record_run(repo, tmp_path)
    assert (rec["verdict"], rec["pre_existing"]) == (verdict, old), rec
    red = "\n".join(rec["lines"])
    assert all(i in red for i in new) and not any(i in red for i in old)
    assert not list((tmp_path / "scratch").iterdir())


@needs_py311
def test_a_new_test_file_that_fails_is_red(tmp_path, monkeypatch):
    repo = _based_repo(tmp_path, monkeypatch, {}, {"tests/test_foo.py": _BREAKS})
    _, rec = _record_run(repo, tmp_path)
    assert (rec["verdict"], rec["pre_existing"]) == ("red", [])
    assert f"did not run on the base: new or renamed): {_NEW_ID}" in "\n".join(rec["lines"])


@needs_py311
@pytest.mark.parametrize("base_src, head_src, why", [
    ("import absent_mod\n", "import absent_mod\n# x\n", "collection"),
    # A module that exits at import: serial pytest dies without a junit XML, xdist loses its workers
    # and ends with exit 5. CI has xdist, a sandbox may not.
    (_OLD, "import os\nos._exit(1)\n", "no readable junit XML|pytest exit 5 is not a plain test failure"),
    (_OLD, "import os\n\ndef test_old():\n    os._exit(3)\n", "no base comparison"),
    ("import os\n\ndef test_old():\n    os._exit(3)\n", _OLD, "crashed|base run"),
])
def test_a_run_that_proves_nothing_stays_red(tmp_path, monkeypatch, base_src, head_src, why):
    repo = _based_repo(tmp_path, monkeypatch, {"tests/test_foo.py": base_src}, {"tests/test_foo.py": head_src})
    _, rec = _record_run(repo, tmp_path)
    assert (rec["verdict"], rec["pre_existing"]) == ("red", [])
    assert re.search(why, "\n".join(rec["lines"])), rec["lines"]
    assert not list((tmp_path / "scratch").iterdir())


def test_a_head_run_that_ends_with_exit_5_is_red(tmp_path, monkeypatch, capsys):
    """What xdist makes of lost workers, asserted whether or not xdist is installed."""
    repo = _repo(tmp_path)
    _commit(repo, {"tests/test_foo.py": _OLD})
    monkeypatch.setattr(pps, "_pytest",
                        lambda cwd, targets, work, env: (subprocess.CompletedProcess([], 5, "", ""), work / "x.xml"))
    pre_existing: list[str] = []
    assert pps.step_tests(repo, "main", ["tests/test_foo.py"], pre_existing) is False
    assert pre_existing == []
    assert "pytest exit 5 is not a plain test failure" in capsys.readouterr().out


@needs_py311
@pytest.mark.parametrize("broken, why", [("clone", "cannot build the base copy"), ("pytest", "base run: timeout")])
def test_a_base_copy_or_base_run_that_fails_is_red(tmp_path, monkeypatch, broken, why):
    repo = _based_repo(tmp_path, monkeypatch, {"tests/test_foo.py": _OLD}, {"tests/test_foo.py": _OLD + "# x\n"})
    real_run = subprocess.run

    def run(cmd, *args, **kwargs):
        if broken == "clone" and "clone" in cmd:
            return subprocess.CompletedProcess(cmd, 128, "", "fatal: no space")
        if broken == "pytest" and "pytest" in cmd and Path(kwargs["cwd"]).name == "base":
            _expire(cmd, **kwargs)
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(pps.subprocess, "run", run)
    _, rec = _record_run(repo, tmp_path)
    assert (rec["verdict"], rec["pre_existing"]) == ("red", [])
    assert why in "\n".join(rec["lines"])
    assert not list((tmp_path / "scratch").iterdir())


def test_a_base_ref_that_does_not_exist_is_red_with_the_reason(tmp_path, capsys):
    repo = _repo(tmp_path)
    _commit(repo, {"tests/test_foo.py": _OLD})
    assert pps.step_tests(repo, "nope/none", ["tests/test_foo.py"], []) is False
    assert "cannot build the base copy" in capsys.readouterr().out


def test_base_run_never_imports_from_the_head_worktree(tmp_path, monkeypatch):
    repo, clone = tmp_path / "head", tmp_path / "base"
    monkeypatch.setenv("PYTHONPATH", f"{repo}/scripts{pps.os.pathsep}{repo}-sibling")
    assert pps._base_env(repo, clone)["PYTHONPATH"] == f"{clone}/scripts{pps.os.pathsep}{repo}-sibling"


# --- cause of a red record (ADR-100 A6) ---------------------------------------------------------

_EPERM = "touch: /private/x: Operation not permitted"
_PYTEST_EPERM = "FAILED tests/test_a.py::t - PermissionError: [Errno 1] Operation not permitted: '/x'"
_PYTEST_FAIL = "FAILED tests/test_a.py::test_t - assert 1 == 2"


def _plugin_record(tmp_path, output, exit_code=1):
    """A real record of a plug-in command that prints ``output`` and exits ``exit_code``."""
    repo = _repo(tmp_path)
    _commit(repo, {"out.txt": output, ".vnx/config.yml": f'pre_push_command: "cat out.txt; exit {exit_code}"\n'})
    return _record_run(repo, tmp_path)[1]


@pytest.mark.parametrize("output, cause", [
    (_EPERM, "sandbox_refused"),
    ("sandbox-exec: sandbox_apply: Operation not permitted", "sandbox_refused"),
    ("kernel: (Sandbox) Sandbox: python3(41) deny(1) file-write-create /private/x", "sandbox_refused"),
    (f"E   PermissionError: [Errno 1] Operation not permitted: '/x'\n{_PYTEST_EPERM}", "sandbox_refused"),
    ("E   claude_sandbox.LaneUnsandboxed: lane_unsandboxed: cannot list /x: [Errno 1] Operation not permitted: '/x'",
     "sandbox_refused"),
    (_PYTEST_FAIL, "test_failure"),
    ("ERROR tests/test_a.py - ImportError: no module", "test_failure"),
    ("E   LaneUnsandboxed: lane_unsandboxed: --settings has no value\n" + _PYTEST_FAIL, "test_failure"),
    (f"{_PYTEST_EPERM}\n{_PYTEST_FAIL}", "unknown"),
    (f"{_EPERM}\n{_PYTEST_FAIL}", "unknown"),
    (f"    assert err == 'Operation not permitted'\n{_PYTEST_FAIL}", "unknown"),
    ("E   AssertionError: expected: Operation not permitted", "unknown"),
    ("", "unknown"),
    ("something broke", "unknown"),
    ("ERROR    root:x.py:3 boom", "unknown"),
])
def test_a_red_record_names_its_cause(tmp_path, output, cause):
    rec = _plugin_record(tmp_path, output)
    assert (rec["verdict"], rec["cause"]) == ("red", cause)


def test_a_green_record_has_no_cause(tmp_path):
    rec = _plugin_record(tmp_path, _EPERM, exit_code=0)
    assert rec["verdict"] == "green" and "cause" not in rec


def test_a_timeout_step_is_cause_unknown(tmp_path, monkeypatch):
    monkeypatch.setenv(pps.STEP_TIMEOUT_ENV, "1")
    repo = _repo(tmp_path)
    _commit(repo, {".vnx/config.yml": f'pre_push_command: "echo \'{_EPERM}\'; sleep 5"\n'})
    rec = _record_run(repo, tmp_path)[1]
    assert (rec["verdict"], rec["cause"]) == ("red", "unknown")


_REFUSED = "def test_new():\n    raise PermissionError(1, 'Operation not permitted')\n"


@needs_py311
@pytest.mark.parametrize("head_src, lint, cause", [
    (_REFUSED, False, "sandbox_refused"),
    (_BREAKS, False, "test_failure"),
    (_REFUSED + "def test_other():\n    assert False\n", False, "unknown"),
    (_BREAKS, True, "unknown"),
])
def test_the_cause_is_judged_per_red_step_and_per_new_failure(tmp_path, monkeypatch, head_src, lint, cause):
    files = {"tests/test_foo.py": head_src}
    if lint:  # a second red step, refused
        files["scripts/ci_lint_patterns.py"] = f"print({_EPERM!r})\nraise SystemExit(1)\n"
    repo = _based_repo(tmp_path, monkeypatch, {}, files)
    rec = _record_run(repo, tmp_path)[1]
    assert (rec["verdict"], rec["cause"]) == ("red", cause), rec["lines"]


# --- reason c: the dotted origin of an import ----------------------------------------------------

def _selects(tmp_path, path, text, package=True):
    files = {"tests/test_t.py": text, path: ""}
    if package:
        files[f"{path.rsplit('/', 1)[0]}/__init__.py"] = ""
    return "tests/test_t.py" in pps.select_tests(_tests_tree(tmp_path, files), [path])


@pytest.mark.parametrize("text", [
    "from vnx_cli.main import x\n",
    "from vnx_cli import main\n",
    "import vnx_cli.main\n",
    "X = 'vnx_cli.main'\n",
    "X = 'python -m vnx_cli.main'\n",
    "from . import main\n",
    "from .main import x\n",
])
def test_reason_c_selects_on_a_fitting_origin(tmp_path, text):
    assert _selects(tmp_path, "vnx_cli/main.py", text)


@pytest.mark.parametrize("text", [
    "from other import main\n",
    "from other.thing import main\n",
    "X = 'main'\n",
    "X = 'other_vnx_cli.main'\n",
    "import importlib\nimportlib.import_module('os')\nX = 'main'\n",
])
def test_reason_c_ignores_a_name_from_elsewhere(tmp_path, text):
    assert not _selects(tmp_path, "vnx_cli/main.py", text)


@pytest.mark.parametrize("text", ["import name\n", "from scripts.lib import name\n", "X = 'name'\n"])
def test_reason_c_selects_a_module_outside_a_package(tmp_path, text):
    assert _selects(tmp_path, "scripts/lib/name.py", text, package=False)


@pytest.mark.parametrize("text", [
    "def (:\nfrom vnx_cli import main\n",
    "import importlib\nm = 'main'\nimportlib.import_module(f'vnx_cli.{m}')\n",
    "import importlib\nimportlib.import_module(NAME)\nX = 'main'\n",
    "import importlib\nimportlib.import_module('.main', package=PKG)\nX = 'main'\n",
    "__import__('vnx_cli', fromlist=['main'])\n",
])
def test_reason_c_keeps_a_test_whose_origin_cannot_be_read(tmp_path, text):
    assert _selects(tmp_path, "vnx_cli/main.py", text)
