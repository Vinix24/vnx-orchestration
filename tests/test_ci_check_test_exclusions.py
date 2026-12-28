"""Tests for scripts/ci/check_test_exclusions.py.

The gate enforces that every entry in scripts/ci/test_exclusions.txt carries
an inline reason, resolves to a real file, and is not duplicated. Each test
builds a minimal repo layout with a fake exclusions file and asserts the
check's exit code and output.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts" / "ci"))

import classify_ci_profile as classifier  # noqa: E402
import early_round  # noqa: E402
import impact_shadow  # noqa: E402
import test_stability  # noqa: E402


_CHECK_SCRIPT = (
    Path(__file__).resolve().parent.parent
    / "scripts" / "ci" / "check_test_exclusions.py"
)


END = "oi=OI-0999 until=2027-01-15"
TODAY = ("--today", "2026-12-28")


def _write_repo(repo: Path, exclusions_text: str) -> None:
    """Create a minimal repo with a scripts/ci/test_exclusions.txt."""
    (repo / "scripts" / "ci").mkdir(parents=True)
    (repo / "scripts" / "ci" / "test_exclusions.txt").write_text(
        exclusions_text, encoding="utf-8"
    )
    (repo / "scripts" / "ci" / "profile_a_pytest_args.sh").write_text('-k "$QUARANTINE_K"\n', encoding="utf-8")
    # A real test file the entries can point at.
    (repo / "tests").mkdir()
    (repo / "tests" / "test_ok.py").write_text("class TestK:\n    def test_in(self): pass\n\ndef test_ok(): pass\n", encoding="utf-8")


def _run_check(repo: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(_CHECK_SCRIPT), str(repo), *(args or TODAY)],
        capture_output=True,
        text=True,
        cwd=str(repo),
        env={**os.environ, "PYTHONPATH": str(repo)},
    )


def test_entry_without_reason_is_flagged(tmp_path: Path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _write_repo(repo, "tests/test_ok.py\n")

    result = _run_check(repo)
    assert result.returncode == 1, f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
    assert "missing exclusion reason" in result.stdout
    assert "test_ok.py" in result.stdout


def test_entry_with_reason_passes(tmp_path: Path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _write_repo(repo, "tests/test_ok.py  " + END + "  # OI-999: red on main, repair tracked\n")

    result = _run_check(repo)
    assert result.returncode == 0, f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
    assert "PASS" in result.stdout


def test_stale_path_is_flagged(tmp_path: Path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _write_repo(
        repo,
        "tests/test_deleted.py  " + END + "  # OI-999: was red on main, now repaired and gone\n",
    )

    result = _run_check(repo)
    assert result.returncode == 1, f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
    assert "path does not exist" in result.stdout


def test_duplicate_entry_is_flagged(tmp_path: Path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _write_repo(
        repo,
        "tests/test_ok.py  " + END + "  # OI-999: first listing\n"
        "tests/test_ok.py  " + END + "  # OI-999: second listing\n",
    )

    result = _run_check(repo)
    assert result.returncode == 1, f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
    assert "duplicate entry" in result.stdout


def test_header_comments_and_blanks_are_ignored(tmp_path: Path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _write_repo(
        repo,
        "# Full-suite exclusions.\n"
        "# Each entry cites its tracking item.\n"
        "\n"
        "tests/test_ok.py  " + END + "  # OI-999: documented reason\n"
        "\n",
    )

    result = _run_check(repo)
    assert result.returncode == 0, f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"


def test_missing_exclusions_file_skips(tmp_path: Path):
    repo = tmp_path / "repo"
    repo.mkdir()
    result = _run_check(repo)
    assert result.returncode == 0, f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
    assert "skip" in result.stdout


def test_local_ci_registers_test_exclusion_reason_gate():
    """The gate must stay registered in local-ci.sh or a bare exclusion goes silent."""
    repo_root = Path(__file__).resolve().parent.parent
    script = (repo_root / "scripts" / "local-ci.sh").read_text(encoding="utf-8")
    assert 'run_gate "test-exclusion-reason"' in script
    assert "check_test_exclusions.py" in script


def test_current_tree_is_green():
    """The check must pass on the current (clean) tree — every exclusion has a reason."""
    repo_root = Path(__file__).resolve().parent.parent
    result = subprocess.run(
        [sys.executable, str(_CHECK_SCRIPT), str(repo_root), *TODAY],
        capture_output=True,
        text=True,
        cwd=str(repo_root),
        env={**os.environ, "PYTHONPATH": str(repo_root)},
    )
    assert result.returncode == 0, (
        f"Check failed on current tree:\nstdout:\n{result.stdout}\nstderr:\n{result.stderr}"
    )
    assert "PASS" in result.stdout


@pytest.mark.parametrize("rows, message", [
    ("tests/test_ok.py  # r", "exactly one of until= or runs-in="),
    ("tests/test_ok.py  until=2027-01-15  # r", "missing oi="),
    ("tests/test_ok.py  oi=nope until=2027-01-15  # r", "is not OI-nnnn"),
    ("tests/test_ok.py  oi=OI-0999 until=2027-02-30  # r", "is not a date"),
    ("tests/test_ok.py  oi=OI-0999 until=20270115  # r", "is not a date"),
    ("tests/test_ok.py  oi=OI-0999 until=  # r", "is not a date"),
    ("tests/test_ok.py  oi=OI-0999 until=2027-02-27  # r", "more than 60 days ahead"),
    (f"tests/test_ok.py  {END} owner=x  # r", "unknown field 'owner'"),
    (f"tests/test_ok.py  later {END}  # r", "unknown field 'later'"),
    (f"tests/test_ok.py::test_gone  {END}  # r", "name does not exist"),
    (f"tests/test_ok.py::TestK::test_gone  {END}  # r", "name does not exist"),
    (f"tests/test_ok.py  {END}  # r\ntests/test_ok.py::test_ok  {END}  # r", "left out as a whole"),
])
def test_a_bad_row_is_refused(tmp_path: Path, rows: str, message: str):
    _write_repo(tmp_path, rows + "\n")
    result = _run_check(tmp_path)
    assert result.returncode == 1 and message in result.stdout, result.stdout


@pytest.mark.parametrize("typed", ['-k "not test_ok"', "--deselect=tests/test_ok.py::test_ok",
                                   'QUARANTINE_K="not test_ok"', 'QUARANTINE_K="$QUARANTINE_K and not test_ok"', None])
def test_a_typed_or_unreadable_selection_is_refused(tmp_path: Path, typed: str | None):
    _write_repo(tmp_path, f"tests/test_ok.py  {END}  # r\n")
    script = tmp_path / "scripts" / "ci" / "profile_a_pytest_args.sh"
    script.write_text(typed + "\n") if typed else script.unlink()
    result = _run_check(tmp_path)
    assert result.returncode == 1 and ("typed selection" if typed else "cannot read") in result.stdout, result.stdout


def test_an_expired_row_is_printed_and_never_red(tmp_path: Path):
    _write_repo(tmp_path, "tests/test_ok.py::TestK::test_in  oi=OI-0999 until=2027-02-26  # r\n"
                          "tests/test_ok.py::test_ok  oi=OI-0007 until=2026-12-27  # r\n")
    for args in (TODAY, (*TODAY, "--summary")):
        result = _run_check(tmp_path, *args)
        assert result.returncode == 0, result.stdout
        assert "EXPIRED tests/test_ok.py::test_ok: OI-0007, ended 2026-12-27, 1 day(s) ago" in result.stdout
    assert result.stdout.index("EXPIRED") < result.stdout.index("until 2027-02-26 (OI-0999)")
    assert _run_check(tmp_path, "--today", "soon").returncode == 2


STEP = {"name": "Guard", "run": 'set -euo pipefail\npytest -q \\\n  "$GITHUB_WORKSPACE/tests/test_ok.py"\n'}


@pytest.mark.parametrize("step, workflow, passes", [
    (STEP, "vnx-ci.yml", True),
    ({**STEP, "name": "Renamed"}, "vnx-ci.yml", False),
    ({**STEP, "run": "pytest -q tests/test_other.py"}, "vnx-ci.yml", False),
    ({**STEP, "run": "pytest tests/test_ok.py || true"}, "vnx-ci.yml", False),
    ({**STEP, "run": "pytest -k x tests/test_ok.py"}, "vnx-ci.yml", False),
    ({**STEP, "run": None}, "vnx-ci.yml", False),
    ({**STEP, "continue-on-error": True}, "vnx-ci.yml", False),
    ({**STEP, "continue-on-error": "maybe"}, "vnx-ci.yml", False),
    ({**STEP, "if": "false"}, "vnx-ci.yml", False),
    (STEP, "other.yml", False),
    (None, "vnx-ci.yml", False),
])
def test_runs_in_is_proven_against_the_required_check(tmp_path: Path, step, workflow: str, passes: bool):
    _write_repo(tmp_path, f"tests/test_ok.py  runs-in=.github/workflows/{workflow}:Guard  # r\n")
    (tmp_path / ".github" / "workflows").mkdir(parents=True)
    jobs = {"required": {"name": "Profile A (doctor + core tests)", "steps": [step] if step else None}}
    for name in ("vnx-ci.yml", "other.yml"):
        (tmp_path / ".github" / "workflows" / name).write_text(yaml.safe_dump({"jobs": jobs}))
    result = _run_check(tmp_path)
    assert result.returncode == (0 if passes else 1), result.stdout


def test_every_reader_leaves_out_the_same_files(tmp_path: Path):
    rows = (f"tests/test_whole.py  {END}  # r\ntests/test_ok.py::test_ok  {END}  # r\n"
            f"tests/test_ok.py::TestK::test_in  {END}  # r\n")
    _write_repo(tmp_path, rows)
    listed = tmp_path / "scripts" / "ci" / "test_exclusions.txt"
    (tmp_path / "scripts" / "lib").mkdir()
    for rel in ("ci/profile_a_pytest_args.sh", "lib/vnx_resolve_root.sh"):
        shutil.copy2(_CHECK_SCRIPT.parents[1] / rel, tmp_path / "scripts" / rel)
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    env = {k: v for k, v in os.environ.items() if not k.startswith(("VNX_", "PROJECT_ROOT"))}
    subprocess.run(["bash", str(tmp_path / "scripts/ci/profile_a_pytest_args.sh"), str(tmp_path / "out")],
                   env={**env, "VNX_CI_XDIST": "0"}, cwd=tmp_path, check=True, capture_output=True)
    vector = (tmp_path / "out" / "full.args").read_text().split("\0")
    empty = tmp_path / "skips.txt"
    empty.write_text("")
    whole = {"tests/test_whole.py"}
    assert {a.split(f"{tmp_path.resolve()}/")[1] for a in vector if a.startswith("--ignore=")} == whole
    assert vector[vector.index("-k") + 1] == "not test_ok and not test_in"
    assert set(classifier.read_exclusion_entries(rows)) == whole
    assert classifier.select_test_paths(["tests/test_ok.py"], rows.splitlines(), tmp_path)["excluded_touched"] == []
    assert early_round._excluded(listed) == whole
    assert impact_shadow.known_failure_files(listed, empty)[0] == whole
    assert test_stability.quarantined(rows, "") == {"test_ok", "test_in"}
