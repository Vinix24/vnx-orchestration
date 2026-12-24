"""scripts/ci/test_stability.py on small trees, with real pytest runs."""
import importlib.util
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[1]
CI = REPO / "scripts" / "ci"
sys.path.insert(0, str(CI))

import test_stability as stability  # noqa: E402

# CI has pytest-xdist and runs with 4 workers; a host without it runs the same trees without.
WORKERS = 4 if importlib.util.find_spec("xdist") else 0
PASSES = "def test_ok():\n    pass\n"


def git(root, *args):
    identity = ["-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false"]
    return subprocess.run(["git", "-C", str(root), *identity, *args], check=True, capture_output=True, text=True).stdout


def commit(root, files):
    for name, text in files.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text)
    git(root, "add", "-A")
    git(root, "commit", "-q", "--allow-empty", "-m", "c")
    return git(root, "rev-parse", "HEAD").strip()


def tree(tmp_path, changed, before=None, excluded=()):
    root = tmp_path / "tree"
    root.mkdir()
    git(root, "init", "-q")
    profile = (CI / "profile_a_pytest_args.sh").read_text()
    base = commit(root, {
        stability.PROFILE: profile.replace("XDIST_WORKERS=4", f"XDIST_WORKERS={WORKERS}"),
        stability.EXCLUSIONS: "".join(f"{name}\n" for name in excluded),
        stability.SERIAL: "", **(before or {})})
    head = commit(root, changed)
    (tmp_path / "paths.txt").write_text(git(root, "diff", "--name-only", base, head))
    return root, base, head


def run(tmp_path, root, base, head, *extra):
    output = tmp_path / "out.json"
    done = subprocess.run(
        [sys.executable, str(CI / "test_stability.py"), "--root", str(root), "--base", base, "--head", head,
         "--paths-file", str(tmp_path / "paths.txt"), "--output", str(output),
         "--load-processes", "1", "--load-seconds", "2", *extra],
        capture_output=True, text=True, env={k: v for k, v in os.environ.items() if not k.startswith("GITHUB_")})
    assert done.returncode == 0, done.stdout + done.stderr
    return json.loads(output.read_text()), done.stdout


def test_clean_file_is_stable_and_a_present_folder_survives(tmp_path):
    root, base, head = tree(tmp_path, {"tests/test_clean.py": PASSES})
    (root / ".vnx-data").mkdir()
    (root / ".vnx-data" / "keep").write_text("mine")
    report, _ = run(tmp_path, root, base, head)
    assert report["verdict"] == "stable"
    assert {name: r["state"] for name, r in report["runs"].items()} == dict.fromkeys(stability.RUNS, "done")
    assert (root / ".vnx-data" / "keep").read_text() == "mine"
    assert not (root / "build").exists()


def test_needs_its_neighbour_is_unstable_and_the_command_repeats_it(tmp_path):
    needers = "".join(f"def test_needs_{i}():\n    assert STATE\n\n" for i in range(7))
    text = f"STATE = []\n\n{needers}def test_provides():\n    STATE.append(1)\n"
    root, base, head = tree(tmp_path, {"tests/test_order.py": text})
    report, stdout = run(tmp_path, root, base, head)
    assert report["verdict"] == "unstable"
    row = next(r for r in report["rows"] if "A" in r["runs"])
    assert row["verdict"] == "unstable" and "::warning::test stability: unstable" in stdout
    shim = tmp_path / "bin" / "python3"
    shim.parent.mkdir()
    shim.write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n')
    shim.chmod(0o755)
    again = subprocess.run(row["command"], shell=True, cwd=root, capture_output=True, text=True,
                           env={**os.environ, "PATH": f"{shim.parent}{os.pathsep}{os.environ['PATH']}"})
    assert again.returncode == 1 and row["test"] in again.stdout


def test_leftover_folder_is_found_in_c_only(tmp_path):
    root, base, head = tree(tmp_path, {
        "tests/test_folder.py": "import os\n\ndef test_no_folder():\n    assert not os.path.exists('.vnx-data')\n"})
    report, _ = run(tmp_path, root, base, head)
    assert [(r["verdict"], r["runs"]) for r in report["rows"]] == [("unstable", ["C"])]
    assert report["rows"][0]["command"].startswith("mkdir -p .vnx-data build && ")
    assert not (root / ".vnx-data").exists()


def test_always_failing_is_broken(tmp_path):
    root, base, head = tree(tmp_path, {"tests/test_bad.py": "def test_bad():\n    assert False, 'SECRETOUTPUT'\n"})
    report, stdout = run(tmp_path, root, base, head)
    assert report["verdict"] == "broken"
    assert report["rows"][0]["runs"] == list(stability.RUNS)
    assert "SECRETOUTPUT" not in json.dumps(report) + stability.summary_of(report)


def test_over_the_limit_keeps_the_freed_file_and_names_the_rest(tmp_path):
    changed = {f"tests/test_n{i:02}.py": PASSES + "# x\n" * (20 - i) for i in range(14)}
    root, base, head = tree(tmp_path, {**changed, "tests/test_freed.py": PASSES + "# one line\n",
                                       stability.EXCLUSIONS: ""},
                            before={"tests/test_freed.py": PASSES}, excluded=["tests/test_freed.py"])
    report, _ = run(tmp_path, root, base, head)
    assert report["verdict"] == "partial"
    assert len(report["files_run"]) == 13 and "tests/test_freed.py" in report["files_run"]
    assert sorted(report["files_left_out"]) == ["tests/test_n12.py", "tests/test_n13.py"]


def test_lists_taken_off_quarantine_included_and_still_excluded_left_out(tmp_path):
    profile = (CI / "profile_a_pytest_args.sh").read_text()
    root, base, head = tree(
        tmp_path,
        {stability.PROFILE: profile.replace("not TestFlagGateClaude and ", ""), stability.SERIAL: "",
         "tests/test_still.py": PASSES},
        before={"tests/test_flag.py": "class TestFlagGateClaude:\n    pass\n",
                "tests/test_serial.py": PASSES, stability.SERIAL: "tests/test_serial.py::test_ok\n"},
        excluded=["tests/test_still.py"])
    selection = stability.select(root, base, head, tmp_path / "paths.txt")
    assert selection["files"] == ["tests/test_flag.py", "tests/test_serial.py"]
    assert selection["left_out"] == {"tests/test_still.py": "still on test_exclusions.txt"}


# The controller ends before the record is written, with and without xdist (a crashed worker is a failed test).
VANISH = ("import os\n\ndef pytest_sessionfinish(session):\n"
          "    if not hasattr(session.config, 'workerinput'):\n        os._exit(0)\n")


@pytest.mark.parametrize("changed,extra", [
    ({"tests/test_gone.py": "import time\n\ndef test_slow():\n    time.sleep(30)\n"}, ["--budget-seconds", "2"]),
    ({"tests/test_gone.py": PASSES, "tests/conftest.py": VANISH}, []),
], ids=["cut off", "no record"])
def test_a_cut_off_or_unreadable_run_is_never_stable(tmp_path, changed, extra):
    root, base, head = tree(tmp_path, changed)
    report, _ = run(tmp_path, root, base, head, *extra)
    assert report["verdict"] == "not_measured"


def test_an_unknown_or_missing_run_state_is_not_stable():
    for states in ([], [None], [""], ["weird"], ["done", "cut off"], ["not started"]):
        assert stability.verdict_of([], states, False) == "not_measured", states


@pytest.mark.parametrize("record", [None, "{", "{}", '{"exitstatus": null, "collected": [], "outcomes": {}}',
                                    '{"exitstatus": 9, "collected": [], "outcomes": {}}',
                                    '{"exitstatus": 0, "collected": ["t::a"], "outcomes": {}}'])
def test_a_missing_or_partial_record_is_unreadable(tmp_path, record):
    path = tmp_path / "record.json"
    if record is not None:
        path.write_text(record)
    assert stability.read_record(path, 0)[0] == "unreadable"


@pytest.mark.parametrize("broken", ["", 'QUARANTINE_K="x or y"'])
def test_unusable_input_exits_2(tmp_path, broken):
    root, base, head = tree(tmp_path, {"tests/test_clean.py": PASSES})
    (root / stability.PROFILE).write_text(broken)
    args = ["--root", str(root), "--head", head, "--paths-file", str(tmp_path / "paths.txt"), "--base"]
    assert stability.main([*args, base]) == 2
    (root / stability.PROFILE).write_text((CI / "profile_a_pytest_args.sh").read_text())
    assert stability.main([*args, "nosuchrev"]) == 2  # git failed


def test_shuffle_order_follows_the_seed_and_is_off_without_it(tmp_path):
    (tmp_path / "test_many.py").write_text("".join(f"def test_{i}():\n    pass\n" for i in range(12)))

    def order(*extra):
        done = subprocess.run(
            [sys.executable, "-m", "pytest", "--collect-only", "-q", "-p", "no:cacheprovider", "-p",
             "shuffle_order", f"--rootdir={tmp_path}", str(tmp_path / "test_many.py"), *extra],
            capture_output=True, text=True, check=True, env={**os.environ, "PYTHONPATH": str(CI)})
        return [line for line in done.stdout.splitlines() if "::" in line]

    assert order("--shuffle-seed=1") == order("--shuffle-seed=1") != order("--shuffle-seed=2")
    assert [line.rsplit("_", 1)[1] for line in order()] == [str(i) for i in range(12)]


def test_the_workflow_is_advice_of_its_own():
    text = (REPO / ".github" / "workflows" / "test-stability.yml").read_text()
    doc = yaml.safe_load(text)
    assert doc[True] == {"pull_request": {"types": ["opened", "synchronize", "reopened"]}}
    assert doc["permissions"] == {"contents": "read"}
    assert doc["concurrency"]["cancel-in-progress"] is True
    job = doc["jobs"]["test-stability"]
    assert job["timeout-minutes"] == 20 and "continue-on-error" not in text
    assert all("${{" not in step.get("run", "") for step in job["steps"])
    assert [s.get("if") for s in job["steps"] if "prelude" in s.get("uses", "")] == [
        "steps.select.outputs.run == 'true'"]
    ci = (REPO / ".github" / "workflows" / "vnx-ci.yml").read_text()
    assert "test-stability" not in ci and "test_stability.py" not in ci
