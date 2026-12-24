"""scripts/ci/test_stability.py on small trees, with real pytest runs."""
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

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
    command = report["rows"][0]["command"]
    assert command.startswith("mkdir .vnx-data build && ")
    assert not (root / ".vnx-data").exists()
    (root / "build").mkdir()  # the printed command stops on a folder that is there
    assert subprocess.run(command, shell=True, cwd=root, capture_output=True).returncode != 0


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


def folders(root):
    for name in stability.EMPTY_DIRS:
        (root / name).mkdir()
        (root / name / "keep").write_text("mine")
    return lambda: sorted(str(f.relative_to(root)) for f in root.glob("*/keep")) + list(root.glob(".stability-*"))


def run_c(tmp_path, root, base, head, seconds=60):
    selection = stability.select(root, base, head, tmp_path / "paths.txt")
    options = SimpleNamespace(deadline=time.monotonic() + seconds)
    return stability.one_run(root, selection, "C", head, options)


KEPT = [".vnx-data/keep", "build/keep"]


@pytest.mark.parametrize("before", [False, True], ids=["left by run A", "there before"])
def test_run_c_starts_from_empty_folders_and_what_stood_there_comes_back(tmp_path, before):
    text = ("import os\n\ndef test_cache():\n    assert not os.path.isdir('.vnx-data') or os.listdir('.vnx-data')\n"
            "    os.makedirs('.vnx-data/cache', exist_ok=True)\n")
    root, base, head = tree(tmp_path, {"tests/test_cache.py": text})
    kept = folders(root) if before else None
    report, _ = run(tmp_path, root, base, head)
    assert [(r["verdict"], r["runs"]) for r in report["rows"]] == [("unstable", ["C"])]
    assert kept is None or kept() == KEPT
    assert (root / ".vnx-data" / "cache").is_dir()


def test_each_process_of_run_c_starts_from_empty_folders(tmp_path):
    text = ("import os\n\ndef test_empty():\n    for name in ('.vnx-data', 'build'):\n"
            "        assert os.listdir(name) == []\n        os.mkdir(name + '/left')\n")
    root, base, head = tree(tmp_path, {"tests/test_a.py": text, "tests/test_s.py": text,
                                       stability.SERIAL: "tests/test_s.py\n"})
    result = run_c(tmp_path, root, base, head)
    assert sorted(result["tests"].values()) == ["passed", "passed"]
    assert not any((root / name).exists() for name in stability.EMPTY_DIRS)


def test_a_cut_off_or_raising_run_c_puts_the_content_back(tmp_path, monkeypatch):
    root, base, head = tree(tmp_path, {"tests/test_slow.py": "import time\n\ndef test_slow():\n    time.sleep(60)\n"})
    kept = folders(root)
    assert run_c(tmp_path, root, base, head, seconds=5)["state"] == "cut off" and kept() == KEPT

    def boom(*_args):
        raise RuntimeError("boom")

    monkeypatch.setattr(stability, "run_pytest", boom)
    with pytest.raises(RuntimeError):
        run_c(tmp_path, root, base, head)
    assert kept() == KEPT


@pytest.mark.parametrize("kind", ["symlink", "dangling", "file"])
def test_a_symlink_or_file_at_the_name_is_the_same_afterwards(tmp_path, kind):
    text = "def test_write():\n    open('.vnx-data/new', 'w').close()\n"
    root, base, head = tree(tmp_path, {"tests/test_write.py": text})
    target, name = tmp_path / "target", root / ".vnx-data"
    if kind == "file":
        name.write_text("mine")
    else:
        name.symlink_to(target)
    if kind == "symlink":
        target.mkdir()
        (target / "keep").write_text("mine")
    assert run_c(tmp_path, root, base, head)["tests"] == {"tests/test_write.py::test_write": "passed"}
    if kind == "file":
        assert name.read_text() == "mine" and not name.is_symlink()
    else:
        assert os.readlink(name) == str(target)
        assert [f.name for f in target.glob("*")] == (["keep"] if kind == "symlink" else [])


@pytest.mark.parametrize("broken", ["aside", "back"])
def test_a_failed_move_is_never_stable_and_loses_nothing(tmp_path, monkeypatch, capsys, broken):
    root, base, head = tree(tmp_path, {"tests/test_clean.py": PASSES})
    kept, rename = folders(root), Path.rename

    def fail(path, to):
        if path.name == "build" and (path.parent == root) == (broken == "aside"):
            raise PermissionError("denied")
        return rename(path, to)

    monkeypatch.setattr(Path, "rename", fail)
    if broken == "aside":
        result = run_c(tmp_path, root, base, head)
        assert (result["state"], result["tests"], kept()) == ("no empty folders", {}, KEPT)
        assert stability.verdict_of([], ["done", result["state"]], False) == "not_measured"
        return
    args = ["--root", str(root), "--base", base, "--head", head, "--paths-file", str(tmp_path / "paths.txt")]
    assert stability.main([*args, "--output", str(tmp_path / "out.json"), "--load-processes", "0"]) == 2
    [holder] = root.glob(".stability-aside")
    assert str(holder / "build") in capsys.readouterr().err and (holder / "build" / "keep").read_text() == "mine"
    assert not (tmp_path / "out.json").exists()


def snapshot(root):
    return {p.relative_to(root): p.is_file() and p.read_bytes() for p in root.rglob("*") if ".git" not in p.parts}


def test_a_second_run_c_in_one_checkout_changes_nothing(tmp_path):
    kept = folders(tmp_path)
    with stability.empty_folders(tmp_path) as first:
        first()
        before = snapshot(tmp_path)
        with stability.empty_folders(tmp_path) as second:
            with pytest.raises(OSError):
                second()
            assert snapshot(tmp_path) == before
        assert snapshot(tmp_path) == before
    assert kept() == KEPT and (tmp_path / "build" / "keep").read_text() == "mine"


def test_run_c_leaves_the_folder_of_a_killed_run_alone(tmp_path, capsys):
    root, base, head = tree(tmp_path, {"tests/test_clean.py": PASSES})
    (root / ".stability-aside" / "build").mkdir(parents=True)
    (root / ".stability-aside" / "build" / "keep").write_text("mine")
    before = snapshot(root)
    result = run_c(tmp_path, root, base, head)
    assert (result["state"], result["tests"], snapshot(root)) == ("no empty folders", {}, before)
    assert str(root.resolve() / ".stability-aside") in capsys.readouterr().err


@pytest.mark.parametrize("body, state", [("pass", "done"), ("import time; time.sleep(60)", "cut off")])
def test_no_aside_folder_stays_after_run_c(tmp_path, body, state):
    root, base, head = tree(tmp_path, {"tests/test_a.py": f"def test_a():\n    {body}\n"})
    assert run_c(tmp_path, root, base, head, seconds=5)["state"] == state
    assert not list(root.glob(".stability-*"))
