"""scripts/ci/test_stability.py on small trees, with real pytest runs."""
import contextlib
import importlib.util
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

REPO = Path(__file__).resolve().parents[1]
CI = REPO / "scripts" / "ci"
sys.path.insert(0, str(CI))

import test_stability as stability  # noqa: E402

# CI has pytest-xdist and runs with 4 workers; a host without it runs the same trees without.
WORKERS = 4 if importlib.util.find_spec("xdist") else 0
PASSES = "def test_ok():\n    pass\n"
# The shuffle seeds come from the commit id: fixed dates keep that id the same from one second to the next.
DATES = {"GIT_AUTHOR_DATE": "2026-01-01T00:00:00Z", "GIT_COMMITTER_DATE": "2026-01-01T00:00:00Z"}


def git(root, *args):
    identity = ["-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false"]
    return subprocess.run(["git", "-C", str(root), *identity, *args], check=True, capture_output=True, text=True,
                          env={**os.environ, **DATES}).stdout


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


def run(tmp_path, root, base, head, *extra, code=0, seed=None, setup=""):
    output = tmp_path / "out.json"
    script = [str(CI / "test_stability.py")]
    if seed is not None:  # every shuffled run takes this seed
        setup += f"s.seed_of = lambda *_: {seed}\n"
    if setup:
        script = ["-c", f"import sys; sys.path.insert(0, {str(CI)!r}); import test_stability as s\n"
                        f"{setup}sys.exit(s.main(sys.argv[1:]))"]
    done = subprocess.run(
        [sys.executable, *script, "--root", str(root), "--base", base, "--head", head,
         "--paths-file", str(tmp_path / "paths.txt"), "--output", str(output),
         "--load-processes", "1", "--load-seconds", "2", *extra],
        capture_output=True, text=True, env={k: v for k, v in os.environ.items() if not k.startswith("GITHUB_")})
    assert done.returncode == code, done.stdout + done.stderr
    return json.loads(output.read_text()), done


# With seed 1 test_needs_0 stands before its provider in every shuffled run (its row is broken), others after.
@pytest.mark.parametrize("seed", [None, 1], ids=["seed of the commit", "first needer never passes"])
def test_needs_its_neighbour_is_unstable_and_the_command_repeats_it(tmp_path, seed):
    needers = "".join(f"def test_needs_{i}():\n    assert STATE\n\n" for i in range(7))
    text = f"STATE = []\n\n{needers}def test_provides():\n    STATE.append(1)\n"
    root, base, head = tree(tmp_path, {"tests/test_order.py": text})
    report, done = run(tmp_path, root, base, head, code=4, seed=seed)
    assert report["verdict"] == "unstable"
    row = next(r for r in report["rows"] if "A" in r["runs"] and r["verdict"] == "unstable")
    assert "::error title=Test stability: unstable::" in done.stdout
    shim = tmp_path / "bin" / "python3"
    shim.parent.mkdir()
    shim.write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n')
    shim.chmod(0o755)
    again = subprocess.run(row["command"], shell=True, cwd=root, capture_output=True, text=True,
                           env={**os.environ, "PATH": f"{shim.parent}{os.pathsep}{os.environ['PATH']}"})
    assert again.returncode == 1 and row["test"] in again.stdout


def test_leftover_folder_is_found_in_c_only(tmp_path):
    text = ("import os\n\ndef test_cache():\n    assert not os.path.isdir('.vnx-data') or os.listdir('.vnx-data')\n"
            "    os.makedirs('.vnx-data/cache', exist_ok=True)\n")
    root, base, head = tree(tmp_path, {"tests/test_cache.py": text})
    report, _ = run(tmp_path, root, base, head, code=4)
    assert [(r["verdict"], r["runs"]) for r in report["rows"]] == [("unstable", ["C"])]
    command = report["rows"][0]["command"]
    assert command.startswith("mkdir .vnx-data build && ")  # it stops on a folder that is there
    assert subprocess.run(command, shell=True, cwd=root, capture_output=True).returncode != 0


def test_always_failing_is_broken(tmp_path):
    root, base, head = tree(tmp_path, {"tests/test_bad.py": "def test_bad():\n    assert False, 'SECRETOUTPUT'\n"})
    report, _ = run(tmp_path, root, base, head, code=4)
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
        {stability.PROFILE: profile, stability.SERIAL: "",
         "tests/test_still.py": PASSES},
        before={stability.PROFILE: profile + 'QUARANTINE_K="not TestFlagGateClaude"\n', "tests/test_flag.py": "class TestFlagGateClaude:\n    pass\n",
                "tests/test_serial.py": PASSES, stability.SERIAL: "tests/test_serial.py::test_ok\n"},
        excluded=["tests/test_still.py"])
    selection = stability.select(root, base, head, tmp_path / "paths.txt")
    assert selection["files"] == ["tests/test_flag.py", "tests/test_serial.py"]
    assert selection["left_out"] == {"tests/test_still.py": "still on test_exclusions.txt"}


# The controller ends before the record is written, with and without xdist (a crashed worker is a failed test).
VANISH = ("import os\n\ndef pytest_sessionfinish(session):\n"
          "    if not hasattr(session.config, 'workerinput'):\n        os._exit(0)\n")


def test_a_failure_under_load_alone_warns_and_passes(tmp_path):
    marker = tmp_path / "load-started"  # run D is the last run: only it can see this
    text = f"import os\n\ndef test_under_load():\n    assert not os.path.exists({str(marker)!r})\n"
    root, base, head = tree(tmp_path, {"tests/test_load.py": text})
    setup = ("import subprocess\nlaunch = subprocess.Popen\n"
             "def load(args, *rest, **kwargs):\n"
             "    if 'while time.monotonic()' in str(args[-1]):\n"
             f"        open({str(marker)!r}, 'w').close()\n"
             "    return launch(args, *rest, **kwargs)\n"
             "subprocess.Popen = load\n")
    report, done = run(tmp_path, root, base, head, setup=setup)
    assert report["verdict"] == "unstable_under_load"
    assert [r["runs"] for r in report["rows"]] == [["D"]]
    summary = done.stdout[done.stdout.index("### Test stability"):]
    assert "tests/test_load.py::test_under_load" in summary and "advice" not in summary
    assert "::warning::test stability: unstable_under_load" in done.stdout and "::error" not in done.stdout


@pytest.mark.parametrize("excluded,verdict", [((), "nothing_to_run"), (("tests/test_out.py",), "partial")])
def test_select_only_without_a_file_to_run_leaves_a_verdict(tmp_path, excluded, verdict):
    changed = {name: PASSES for name in excluded} or {"notes.txt": "x\n"}
    root, base, head = tree(tmp_path, changed, excluded=excluded)
    report, done = run(tmp_path, root, base, head, "--select-only")
    assert report["verdict"] == verdict and report["head"] == head and report["runs"] == {}
    assert "run=false" in done.stdout.splitlines()
    assert ("### Test stability" in done.stdout) == (verdict == "partial")


@pytest.mark.parametrize("changed,extra,verdict", [
    ({"tests/test_gone.py": "import time\n\ndef test_slow():\n    time.sleep(30)\n"}, ["--budget-seconds", "2"], "cut_off"),
    ({"tests/test_gone.py": PASSES, "tests/conftest.py": VANISH}, [], "not_measured"),
    ({"tests/test_gone.py": PASSES}, ["--budget-seconds", "0"], "cut_off"),
], ids=["cut off", "no record", "not started"])
def test_a_cut_off_or_unreadable_run_is_never_stable(tmp_path, changed, extra, verdict):
    root, base, head = tree(tmp_path, changed)
    report, done = run(tmp_path, root, base, head, *extra, code=3)
    assert report["verdict"] == verdict and "**Run A did not test anything: " in done.stdout


def test_an_unknown_or_missing_run_state_is_not_stable():
    assert stability.verdict_of([], ["done"], False) == "stable"
    for states in ([], [None], [""], ["weird"], ["weird", "cut off"]):
        assert stability.verdict_of([], states, False) == "not_measured", states
    for bad in ({}, {"state": None}, {"state": ""}, {"state": "weird"}):
        assert stability.exit_code({"verdict": "stable", "runs": {"A": {"state": "done"}, "B1": bad}}) == 3, bad


def row(verdict="unstable", load_only=False):
    return {"verdict": verdict, "load_only": load_only}


@pytest.mark.parametrize("rows,states,incomplete,verdict,code", [
    ([row(), row("broken")], ["done"], False, "unstable", 4),
    ([row("broken"), row(load_only=True)], ["done"], False, "broken", 4),
    ([], ["done", "unreadable", "cut off"], False, "not_measured", 3),
    ([], ["done", "no empty folders"], False, "not_measured", 3),
    ([row(load_only=True)], ["done", "weird"], False, "not_measured", 3),
    ([], ["done", "cut off"], True, "cut_off", 3),
    ([], ["not started"], False, "cut_off", 3),
    ([row(load_only=True)], ["done"], True, "unstable_under_load", 0),
    ([], ["done"], True, "partial", 0),
    ([], ["done"], False, "stable", 0),
    ([row(load_only=True)], ["done", "cut off"], False, "cut_off", 3),
    ([row()], ["done", "cut off"], False, "unstable", 4),
    ([{"verdict": "unstable"}], ["done"], False, "unstable", 4),
    ([row(load_only=None)], ["done"], False, "unstable", 4),
    ([row(load_only="yes")], ["done"], False, "unstable", 4),
    ([row("weird", True)], ["done"], False, "not_measured", 3),
    ([row(None, True)], ["done"], False, "not_measured", 3),
    ([{"load_only": True}], ["done"], False, "not_measured", 3),
])
def test_the_verdict_and_its_exit_code(rows, states, incomplete, verdict, code):
    assert stability.verdict_of(rows, states, incomplete) == verdict
    runs = {str(i): {"state": state} for i, state in enumerate(states)}
    assert stability.exit_code({"verdict": verdict, "runs": runs}) == code


@pytest.mark.parametrize("report", [{}, {"verdict": None}, {"verdict": ""}, {"verdict": "weird"}])
def test_an_unknown_verdict_word_exits_3(report):
    assert stability.exit_code({**report, "runs": {"A": {"state": "done"}}}) == 3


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


def run_c(tmp_path, root, base, head, seconds=60):
    selection = stability.select(root, base, head, tmp_path / "paths.txt")
    options = SimpleNamespace(deadline=time.monotonic() + seconds)
    return stability.one_run(root, selection, "C", head, options, [])


def test_each_process_of_run_c_starts_from_empty_folders(tmp_path):
    text = ("import os\n\ndef test_empty():\n    for name in ('.vnx-data', 'build'):\n"
            "        assert os.listdir(name) == []\n        os.mkdir(name + '/left')\n")
    root, base, head = tree(tmp_path, {"tests/test_a.py": text, "tests/test_s.py": text,
                                       stability.SERIAL: "tests/test_s.py\n"})
    result = run_c(tmp_path, root, base, head)
    assert sorted(result["tests"].values()) == ["passed", "passed"]
    assert not any((root / name).exists() for name in stability.EMPTY_DIRS)


def content(path):
    if path.is_symlink():
        return "link", os.readlink(path), content(path.resolve())
    if path.is_dir():
        return {child.name: content(child) for child in path.iterdir()}
    return path.read_bytes() if path.exists() else None


@pytest.mark.parametrize("kind", ["folder", "empty folder", "file", "symlink", "dangling symlink"])
def test_what_stands_there_is_not_touched_and_run_c_does_not_start(tmp_path, kind):
    root, base, head = tree(tmp_path, {"tests/test_clean.py": PASSES})
    name, target = root / ".vnx-data", tmp_path / "target"
    if "symlink" in kind:
        name.symlink_to(target)
    holder = target if kind == "symlink" else name
    if kind == "file":
        name.write_text("mine")
    elif kind != "dangling symlink":
        holder.mkdir()
        if kind != "empty folder":
            (holder / "keep").write_text("mine")
    before = content(name), content(root / "build")
    report, done = run(tmp_path, root, base, head, code=3)
    assert (content(name), content(root / "build")) == before
    states = {run_name: r["state"] for run_name, r in report["runs"].items()}
    assert states == {**dict.fromkeys(stability.RUNS, "done"), "C": "no empty folders"}
    assert report["verdict"] == "not_measured"
    assert f".vnx-data stood in {root.resolve()}" in done.stderr
    summary = done.stdout[done.stdout.index("### Test stability"):].splitlines()  # after what pytest prints
    assert summary[2].startswith("**Run C did not test anything: .vnx-data stood in ")


def test_a_root_that_cannot_be_listed_is_not_taken_for_empty(tmp_path):
    with pytest.raises(OSError):
        stability.measure(tmp_path / "gone", {"files": []}, "head", None)


@pytest.mark.parametrize("broken", ["mkdir", "rmtree"])
def test_an_os_error_on_the_folders_of_run_c_is_no_empty_folders(tmp_path, monkeypatch, broken):
    root, base, head = tree(tmp_path, {"tests/test_clean.py": PASSES})
    owner = Path if broken == "mkdir" else stability.shutil
    real = getattr(owner, broken)

    def fail(path, *args, **kwargs):
        if Path(path) == root / "build":
            raise PermissionError("denied")
        return real(path, *args, **kwargs)

    monkeypatch.setattr(owner, broken, fail)
    assert run_c(tmp_path, root, base, head)["state"] == "no empty folders"


def test_ctrl_c_ends_the_pytest_process(tmp_path, monkeypatch):
    marker = tmp_path / "started"
    text = ("import time\n\ndef test_writes():\n    for _ in range(3000):\n"
            f"        open('.vnx-data/keep', 'w').write('theirs')\n        open({str(marker)!r}, 'w').close()\n"
            "        time.sleep(0.02)\n")
    root, base, head = tree(tmp_path, {"tests/test_writes.py": text})
    (root / ".vnx-data").mkdir()
    (root / ".vnx-data" / "keep").write_text("mine")
    selection = stability.select(root, base, head, tmp_path / "paths.txt")  # git waits too: before the patch
    wait, seen = subprocess.Popen.wait, []

    def interrupted(process, timeout=None):
        if seen:
            return wait(process, timeout)
        seen.append(process)
        deadline = time.monotonic() + 60
        while not marker.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        raise KeyboardInterrupt

    monkeypatch.setattr(subprocess.Popen, "wait", interrupted)
    try:
        with pytest.raises(KeyboardInterrupt):
            stability.measure(root, selection, head, SimpleNamespace(deadline=time.monotonic() + 90))
        assert marker.exists() and seen[0].returncode == -signal.SIGKILL
    finally:
        if seen and seen[0].returncode is None:
            os.killpg(seen[0].pid, signal.SIGKILL)
            wait(seen[0])


def gone(pid, seconds=10):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        time.sleep(0.01)
    return False


def test_a_process_left_behind_by_a_test_is_ended(tmp_path):
    marker = tmp_path / "pid"
    text = ("import subprocess, sys\n\ndef test_leaves():\n"
            "    child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
            f"    open({str(marker)!r}, 'w').write(str(child.pid))\n")
    root, base, head = tree(tmp_path, {"tests/test_leaves.py": text})
    settings = stability.select(root, base, head, tmp_path / "paths.txt")["settings"]
    args = stability.pytest_args(settings, None, ["tests/test_leaves.py"], 0)
    try:
        assert stability.run_pytest(root, args, time.monotonic() + 60)[0] == "done"
        assert gone(int(marker.read_text()))
    finally:
        if marker.exists() and not gone(int(marker.read_text()), 0.1):
            os.kill(int(marker.read_text()), signal.SIGKILL)


@pytest.mark.parametrize("error", [ProcessLookupError, PermissionError, OSError])
def test_only_a_group_that_is_gone_is_passed_over(monkeypatch, error):
    process = subprocess.Popen([sys.executable, "-c", ""], start_new_session=True)
    process.wait()

    def killpg(*_args):
        raise error("other")

    monkeypatch.setattr(os, "killpg", killpg)
    with pytest.raises(OSError) if error is OSError else contextlib.nullcontext():
        stability.end_group(process)


def test_the_workflow_is_a_check_of_its_own():
    text = (REPO / ".github" / "workflows" / "test-stability.yml").read_text()
    doc = yaml.safe_load(text)
    assert doc[True] == {"pull_request": {"types": ["opened", "synchronize", "reopened"]}}
    assert doc["permissions"] == {"contents": "read", "actions": "read"}
    assert doc["concurrency"]["cancel-in-progress"] is True
    job = doc["jobs"]["test-stability"]
    assert job["name"] == "Test stability"  # the merge door asks for this name
    assert job["timeout-minutes"] == 55 and "continue-on-error" not in text
    assert all("continue-on-error" not in step for step in job["steps"])
    assert all("${{" not in step.get("run", "") for step in job["steps"])
    conditions = {s.get("id") or s.get("name"): s["if"] for s in job["steps"] if "if" in s}
    assert conditions == {
        # a push that changes no test still repeats what is `open`
        "prelude": "steps.select.outputs.run == 'true' || steps.memory.outputs.open == 'true'",
        "Run the changed tests in other company, order and load": "steps.select.outputs.run == 'true'",
        # also after a red measuring step, only with something `open` and the `prelude` done
        "Repeat the open findings":
            "!cancelled() && steps.prelude.outcome == 'success' && steps.memory.outputs.open == 'true'",
        # `always()`, unless the branch is from before the program: `present` is then false
        "Record what stays open": "always() && steps.memory.outputs.present != 'false'",
        "Upload the verdict": "always()"}
    assert [s.get("id") for s in job["steps"] if "GH_TOKEN" in s.get("env", {})] == ["memory"]
    assert text.count("GH_TOKEN") == 1 and text.count("github.token") == 1
    assert job["steps"][0]["with"]["persist-credentials"] is False
    ci = (REPO / ".github" / "workflows" / "vnx-ci.yml").read_text()
    assert "test-stability" not in ci and "test_stability.py" not in ci


def workflow_step(name):
    workflow = yaml.safe_load((REPO / ".github" / "workflows" / "test-stability.yml").read_text())
    [step] = [s for s in workflow["jobs"]["test-stability"]["steps"] if s.get("name") == name]
    return step


NOT_MEASURED = ("Not measured", "a run did not finish, see the summary")
MEASURING = {3: NOT_MEASURED, 4: None}  # on 4 the script printed the error
RECORDING = {3: ("Memory not complete", "see the summary; a rerun of the job repairs a failed read"),
             4: ("Still unstable", "a repeat stayed red, see the summary")}


@pytest.mark.parametrize("code", [0, 1, 2, 3, 4])
@pytest.mark.parametrize("step,titles", [("Select the changed test files", MEASURING),
                                         ("Run the changed tests in other company, order and load", MEASURING),
                                         ("Record what stays open", RECORDING)],
                         ids=["select", "measure", "record"])
def test_a_step_passes_only_on_exit_0_and_names_every_other_code(tmp_path, step, titles, code):
    text = workflow_step(step)["run"]
    git(tmp_path, "init", "-q")
    head = commit(tmp_path, {})
    shim = tmp_path / "bin" / "python3"
    shim.parent.mkdir()
    shim.write_text(f"#!/bin/sh\nexit {code}\n")
    shim.chmod(0o755)
    env = {**os.environ, "PATH": f"{shim.parent}{os.pathsep}{os.environ['PATH']}", "BASE_SHA": head,
           "HEAD_SHA": head, "MERGE_BASE_SHA": head, "RUNNER_TEMP": str(tmp_path), "PR": "7",
           "GITHUB_WORKSPACE": str(tmp_path), "GITHUB_ENV": str(tmp_path / "github_env")}
    done = subprocess.run(["bash", "-e", "-c", text], cwd=tmp_path, env=env, capture_output=True, text=True)
    errors = [line for line in done.stdout.splitlines() if line.startswith("::error ")]
    named = titles.get(code, ("Test stability did not run", f"exit {code}")) if code else None
    assert done.returncode == code, done.stdout + done.stderr
    assert errors == (["::error title={}::{}".format(*named)] if named else [])


def test_a_load_process_that_cannot_start_leaves_none_behind(tmp_path, monkeypatch):
    launch, started = subprocess.Popen, []

    def second_fails(*args, **kwargs):
        if started:
            raise OSError("no more processes")
        started.append(launch(*args, **kwargs))
        return started[0]

    monkeypatch.setattr(subprocess, "Popen", second_fails)
    options = SimpleNamespace(deadline=time.monotonic() + 60, load_seconds=60, load_processes=2)
    try:
        with pytest.raises(OSError):
            stability.one_run(tmp_path, {}, "D", "head", options, [])
        assert started[0].returncode == -signal.SIGKILL  # set only once it was waited for
    finally:
        started[0].kill()
        started[0].wait()


# What GitHub puts in for each expression; a step that asks for another one fails the test.
EXPRESSIONS = {"github.token": "t", "github.repository": "o/r", "github.head_ref": "b",
               "github.event.pull_request.number": "7", "github.run_id": "99", "github.run_attempt": "1"}


def run_step(root, name, shims, **extra):
    """The real text of the step *name* in *root*; its outputs beside the result."""
    step, output = workflow_step(name), root.parent / "github_output"
    output.write_text("")
    env = {**{k: v for k, v in os.environ.items() if not k.startswith("GITHUB_")},
           **{k: EXPRESSIONS[v.strip("${} ")] for k, v in step.get("env", {}).items()},
           "PATH": f"{shims}{os.pathsep}{os.environ['PATH']}", "RUNNER_TEMP": str(root.parent),
           "GITHUB_WORKSPACE": str(root), "GITHUB_OUTPUT": str(output), **extra}
    done = subprocess.run(["bash", "-e", "-c", step["run"]], cwd=root, env=env, capture_output=True, text=True)
    return done, dict(line.split("=", 1) for line in output.read_text().splitlines())


@pytest.mark.parametrize("body,served,code", [("assert False", True, 4), ("pass", True, 0), ("pass", False, 3)],
                         ids=["still red", "repaired", "read fails"])
def test_the_memory_steps_read_repeat_and_record(tmp_path, body, served, code):
    program = {str(path.relative_to(REPO)): path.read_text()  # classify_ci_profile needs release/
               for folder in (CI, CI.parent / "release") for path in folder.glob("*.py")}
    root, _, head = tree(tmp_path, {"tests/test_open.py": f"def test_open():\n    {body}\n"}, before=program)
    finding = {"test": "tests/test_open.py::test_open", "shape": "A", "files": ["tests/test_open.py"], "since": "s"}
    line = "test-stability-record: " + json.dumps({"pr": 7, "head": "s", "unread": False, "open": [finding]})
    job = {"id": 5, "name": "Test stability", "status": "completed", "started_at": "1", "steps": [{}]}
    shims = tmp_path / "bin"
    shims.mkdir()
    (shims / "gh").write_text(
        f"#!{sys.executable}\nimport sys\npath = sys.argv[-1]\n"
        f"if not {served}:\n    sys.exit('HTTP 502')\n"
        f"if '/workflows/' in path:\n    print({json.dumps({'total_count': 1, 'workflow_runs': [{'id': 1, 'run_attempt': 1}]})!r})\n"
        f"elif '/jobs?' in path:\n    print({json.dumps({'total_count': 1, 'jobs': [job]})!r})\n"
        f"else:\n    print({'2026-01-01T00:00:00Z ' + line!r})\n")
    # The program as it is, without its pause between two tries and with one repeat instead of thirty.
    (shims / "python3").write_text(
        f'#!/bin/sh\nshift\nexec "{sys.executable}" -c "import sys; sys.path.insert(0, \'scripts/ci\'); '
        "import test_stability_memory as m; m.PAUSE_SECONDS = 0; a = sys.argv[1:]; "
        'sys.exit(m.main(a + [\'--times\', \'1\'] if a[0] == \'again\' else a))" "$@"\n')
    for shim in shims.iterdir():
        shim.chmod(0o755)
    done, outputs = run_step(root, "Read the open findings", shims, MERGE_BASE_SHA=head)
    assert done.returncode == 0 and outputs == {"open": "true" if served else "false"}, done.stdout + done.stderr
    if served:  # the condition of the step: only with something `open`
        done, _ = run_step(root, "Repeat the open findings", shims, HEAD_SHA=head)
        assert done.returncode == 0 and "::error" not in done.stdout, done.stdout + done.stderr
    done, _ = run_step(root, "Record what stays open", shims, HEAD_SHA=head)
    assert done.returncode == code, done.stdout + done.stderr
    printed = [text for text in done.stdout.splitlines() if not text.startswith("::error ")]
    assert printed[-1].startswith("test-stability-record: ")
    record = json.loads(printed[-1].split(": ", 1)[1])
    assert record["unread"] is (not served) and record["open"] == ([{**finding}] if code == 4 else [])


@pytest.mark.parametrize("at_base,merge_base,code", [(False, None, 0), (True, None, 2), (False, "gone", 128)],
                         ids=["from before the program", "removed here", "merge base unreadable"])
def test_a_tree_without_the_program(tmp_path, at_base, merge_base, code):
    program = "scripts/ci/test_stability_memory.py"
    root, _, head = tree(tmp_path, {}, before={program: ""} if at_base else {})
    if at_base:
        (root / program).unlink()
    done, outputs = run_step(root, "Read the open findings", tmp_path, MERGE_BASE_SHA=merge_base or head)
    assert done.returncode == code, done.stdout + done.stderr
    assert outputs == ({"present": "false"} if code == 0 else {})
    assert ("::warning title=No memory::" in done.stdout) == (code == 0)
    assert ("::error title=Memory removed::" in done.stdout) == (code == 2)


@pytest.mark.parametrize("found", [None, "{", "{}", '{"open": null}', '{"open": "weird"}'])
def test_a_failed_read_is_named_and_lets_the_job_go_on(tmp_path, found):
    root, _, head = tree(tmp_path, {"scripts/ci/test_stability_memory.py": ""})
    if found is not None:
        (tmp_path / "open-findings.json").write_text(found)
    (tmp_path / "python3").write_text("#!/bin/sh\nexit 2\n")
    (tmp_path / "python3").chmod(0o755)
    done, outputs = run_step(root, "Read the open findings", tmp_path, MERGE_BASE_SHA=head)
    assert done.returncode == 0 and outputs == {"open": "false"}, done.stdout + done.stderr
    assert "::error title=Memory not read::exit 2" in done.stdout
