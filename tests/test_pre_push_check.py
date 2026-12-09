"""vnx pre-push-check: selection (incl. tests that read a file by name or glob), steps, plug-in."""

from __future__ import annotations

import importlib.util
import json
import shutil
import subprocess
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


# --- --record, consumer repos, CI identity ----------------------------------------------------------

CANARY = "ghp_" + "a1B2c3D4e5F6" * 3


def _record_run(repo, tmp_path, *extra):
    rec = tmp_path / "rec" / "r.json"
    code = pps.main(["--repo", str(repo), "--base", "main", "--record", str(rec), *extra])
    return code, (json.loads(rec.read_text()) if rec.exists() else None)


def test_record_green_has_sha_tree_and_verdict(tmp_path, capsys):
    repo = _repo(tmp_path)
    _commit(repo, {"README.md": "y\n"})
    code, rec = _record_run(repo, tmp_path)
    assert code == 0 and rec["verdict"] == "green" and rec["lines"] == []
    assert rec["head_sha"] == _git_out(repo, "rev-parse", "HEAD")
    assert rec["tree"] == _git_out(repo, "rev-parse", "HEAD^{tree}")


def test_record_red_keeps_the_shown_lines_masked_and_capped(tmp_path, capsys):
    repo = _repo(tmp_path)
    _commit(repo, {"scripts/lib/m.py": "x = 1\n", "tests/test_m.py": f"def test_m():\n    print('{CANARY}')\n    assert False\n"})
    code, rec = _record_run(repo, tmp_path)
    shown = capsys.readouterr().out
    assert code == 1 and rec["verdict"] == "red" and pps.RED_TAIL in rec["lines"]
    assert any(line.startswith("[RED] tests") for line in rec["lines"])
    assert CANARY in shown and CANARY not in json.dumps(rec)
    assert len(rec["lines"]) <= 60 and len("\n".join(rec["lines"]).encode()) <= 8 * 1024


def test_record_lines_are_capped():
    lines = pps.record_lines("\n".join(f"line {i} " + "x" * 400 for i in range(200)))
    assert len(lines) <= 60 and len("\n".join(lines).encode()) <= 8 * 1024 and lines[-1].startswith("line 199")


def test_record_dirty_worktree_is_never_green(tmp_path, capsys):
    repo = _repo(tmp_path)
    _commit(repo, {"README.md": "y\n"})
    (repo / "README.md").write_text("changed\n")
    assert _record_run(repo, tmp_path)[1]["verdict"] == "dirty"
    _git(repo, "checkout", "--", "README.md")
    (repo / "new.py").write_text("x\n")
    assert _record_run(repo, tmp_path)[1]["verdict"] == "dirty"


def test_record_ignores_the_report_dir(tmp_path, capsys):
    repo = _repo(tmp_path)
    _commit(repo, {"README.md": "y\n"})
    (repo / ".vnx" / "report").mkdir(parents=True)
    (repo / ".vnx" / "report" / "d.md").write_text("report\n")
    assert _record_run(repo, tmp_path)[1]["verdict"] == "green"


def test_consumer_repo_runs_no_default_steps_only_no_command(tmp_path, capsys):
    repo = _repo(tmp_path, with_scripts=False)
    (repo / "scripts").mkdir()
    shutil.copy(REPO / "scripts/ci_lint_patterns.py", repo / "scripts/ci_lint_patterns.py")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "lint script")
    code, rec = _record_run(repo, tmp_path)
    assert code == 0 and rec["verdict"] == "no_command" and "[ok]" not in capsys.readouterr().out


def test_old_record_is_removed_first_and_bad_input_leaves_none(tmp_path):
    rec = tmp_path / "r.json"
    rec.write_text('{"verdict": "green"}')
    assert pps.main(["--repo", str(tmp_path), "--record", str(rec)]) == 2
    assert not rec.exists()


def test_run_that_dies_leaves_no_record(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    rec = tmp_path / "r.json"
    rec.write_text('{"verdict": "green"}')
    monkeypatch.setattr(pps, "run_check", lambda *a: (_ for _ in ()).throw(KeyboardInterrupt()))
    with pytest.raises(KeyboardInterrupt):
        pps.main(["--repo", str(repo), "--base", "main", "--record", str(rec)])
    assert not rec.exists()


def test_test_environment_has_no_operator_identity(monkeypatch):
    for k in ("GIT_AUTHOR_NAME", "GIT_COMMITTER_EMAIL", "EMAIL"):
        monkeypatch.setenv(k, "op@example.com")
    env = pps.ci_env()
    assert not any(k.startswith(("GIT_AUTHOR_", "GIT_COMMITTER_")) for k in env) and "EMAIL" not in env
    assert env["GIT_CONFIG_GLOBAL"] == "/dev/null" and env["GIT_CONFIG_NOSYSTEM"] == "1"
    assert (env["GIT_CONFIG_KEY_0"], env["GIT_CONFIG_VALUE_0"], env["GIT_CONFIG_COUNT"]) == ("user.useConfigOnly", "true", "1")


def test_commit_needing_a_global_identity_fails_under_the_test_environment(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    (home / ".gitconfig").write_text("[user]\n\tname = Op\n\temail = op@example.com\n")
    repo = tmp_path / "r"
    subprocess.run(["git", "init", "-q", str(repo)], check=True, capture_output=True)
    base = {k: v for k, v in pps.os.environ.items() if not k.startswith(("GIT_AUTHOR_", "GIT_COMMITTER_")) and k != "EMAIL"}
    cmd = ["git", "-C", str(repo), "commit", "-q", "--allow-empty", "-m", "x"]
    assert subprocess.run(cmd, env={**base, "HOME": str(home)}, capture_output=True).returncode == 0
    ci = {**pps.ci_env(), "HOME": str(home)}
    assert subprocess.run(cmd, env=ci, capture_output=True).returncode != 0


def _git_out(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout.strip()
