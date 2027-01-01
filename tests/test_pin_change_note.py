"""`pin_change_note.py`: the line that says when a changed engine pin takes effect (ADR-111 section 7)."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "lib" / "pin_change_note.py"
HEAD = "head-new"
REPORT = {"gates": [{"gate": "deepseek_gate", "head_sha": HEAD}]}
NOTE = "merging is the approval"
NOT_POSSIBLE = "Pin check was not possible"


def _record(state_dir: Path, body: object, *, pr: int = 7, gate: str = "deepseek_gate") -> None:
    requests = state_dir / "review_gates" / "requests"
    requests.mkdir(parents=True, exist_ok=True)
    text = body if isinstance(body, str) else json.dumps(body)
    (requests / f"pr-{pr}-{gate}.json").write_text(text, encoding="utf-8")


def _run(state_dir: Path, report: object = REPORT) -> str:
    proc = subprocess.run(
        [sys.executable, str(SCRIPT), "--pr", "7", "--state-dir", str(state_dir)],
        input=report if isinstance(report, str) else json.dumps(report, indent=2),
        capture_output=True, text=True, timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    return proc.stdout


def test_root_pin_prints_one_line(tmp_path: Path) -> None:
    _record(tmp_path, {"commit_sha": HEAD, "changed_files": ["a.py", ".vnx-version"]})
    out = _run(tmp_path)
    assert NOTE in out and len(out.splitlines()) == 1


@pytest.mark.parametrize("files", [["tests/data/.vnx-version"], ["a.py"]])
def test_pin_in_a_subfolder_or_no_pin_prints_nothing(tmp_path: Path, files: list) -> None:
    _record(tmp_path, {"commit_sha": HEAD, "changed_files": files})
    assert _run(tmp_path) == ""


@pytest.mark.parametrize("body", [
    None,
    "{not json",
    [],
    {"commit_sha": HEAD},
    {"commit_sha": HEAD, "changed_files": None},
    {"commit_sha": HEAD, "changed_files": []},
    {"commit_sha": HEAD, "changed_files": ".vnx-version"},
    {"commit_sha": HEAD, "changed_files": [1]},
    {"changed_files": ["a.py"]},
    {"commit_sha": "head-old", "changed_files": ["a.py"]},
])
def test_unreadable_files_are_said_out_loud(tmp_path: Path, body: object) -> None:
    if body is not None:
        _record(tmp_path, body)
    assert NOT_POSSIBLE in _run(tmp_path)


def test_another_pr_with_a_similar_number_is_not_read(tmp_path: Path) -> None:
    _record(tmp_path, {"commit_sha": HEAD, "changed_files": [".vnx-version"]}, pr=70)
    assert NOT_POSSIBLE in _run(tmp_path)


@pytest.mark.parametrize("report", [
    "no report here",
    {"gates": []},
    {"gates": [{"gate": "deepseek_gate", "head_sha": ""}]},
    {"gates": [{"gate": "a", "head_sha": HEAD}, {"gate": "b", "detail": {"commit_sha": "other"}}]},
])
def test_a_run_without_one_head_is_said_out_loud(tmp_path: Path, report: object) -> None:
    _record(tmp_path, {"commit_sha": HEAD, "changed_files": [".vnx-version"]})
    assert NOT_POSSIBLE in _run(tmp_path, report)


def test_a_pre_booked_entry_states_its_head_in_the_request_payload(tmp_path: Path) -> None:
    _record(tmp_path, {"commit_sha": HEAD, "changed_files": [".vnx-version"]})
    assert NOTE in _run(tmp_path, {"gates": [{"gate": "deepseek_gate", "detail": {"commit_sha": HEAD}}]})
