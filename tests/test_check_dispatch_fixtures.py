"""check_dispatch_fixtures.py judges dispatch_bundle_*.json and nothing else."""
from __future__ import annotations

import json
import shlex
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "ci" / "check_dispatch_fixtures.py"
GOOD = {"dispatch_id": "d-1", "task_class": "analysis"}


def _run(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, str(SCRIPT), *args], capture_output=True, text=True)


def test_repository_fixtures_pass_beside_other_json() -> None:
    for other in ("ge4c1_parser_receipts_golden", "pr-1749-codex_gate.degenerate", "planning_cli_parser_shape"):
        assert (ROOT / "tests" / "fixtures" / f"{other}.json").is_file()
    res = _run()
    assert res.returncode == 0, res.stdout
    assert "All 2 dispatch fixture(s) valid." in res.stdout


@pytest.mark.parametrize("content", [
    "{broken",
    json.dumps([GOOD]),
    json.dumps({"task_class": "analysis"}),
    json.dumps({**GOOD, "task_class": ""}),
    json.dumps({**GOOD, "task_class": "  "}),
    json.dumps({**GOOD, "dispatch_id": None}),
    json.dumps({**GOOD, "dispatch_id": 7}),
])
def test_bad_fixture_fails_and_is_named(tmp_path: Path, content: str) -> None:
    (tmp_path / "dispatch_bundle_bad.json").write_text(content)
    res = _run(str(tmp_path))
    assert res.returncode == 1
    assert res.stdout.startswith("dispatch_bundle_bad.json: ")


def test_two_broken_files_give_two_lines(tmp_path: Path) -> None:
    (tmp_path / "dispatch_bundle_a.json").write_text("{broken")
    (tmp_path / "dispatch_bundle_b.json").mkdir()
    (tmp_path / "dispatch_bundle_c.json").write_text(json.dumps(GOOD))
    res = _run(str(tmp_path))
    assert res.returncode == 1
    assert [line.split(":")[0] for line in res.stdout.splitlines()] == [
        "dispatch_bundle_a.json", "dispatch_bundle_b.json",
    ]


@pytest.mark.parametrize("folder", ["", "absent"])
def test_nothing_to_check_is_a_failure(tmp_path: Path, folder: str) -> None:
    res = _run(str(tmp_path / folder))
    assert res.returncode == 1
    assert "nothing to check" in res.stdout


def test_workflow_step_calls_the_script() -> None:
    workflow = yaml.safe_load((ROOT / ".github" / "workflows" / "burn-in-headless.yml").read_text())
    steps = workflow["jobs"]["fixture-smoke"]["steps"]
    [step] = [s for s in steps if s.get("name") == "Validate fixture JSON files"]
    assert "<<" not in step["run"]
    words = shlex.split(step["run"].splitlines()[-1])
    assert words[1:] == ["$VNX_HOME/scripts/ci/check_dispatch_fixtures.py", "$VNX_HOME/tests/fixtures"]
    assert (ROOT / words[1].removeprefix("$VNX_HOME/")).is_file()
