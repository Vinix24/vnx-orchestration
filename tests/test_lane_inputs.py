"""Lane inputs and the publication refusal of lane-owned paths (ADR-100 amendment A2): real git repos."""
from __future__ import annotations

import hashlib
import json
import logging
import stat
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts" / "lib"))

import lane_publication as lp
from dispatch_envelope import _AdapterResult, run_envelope_headless_plan
from dispatch_internal import issue_permit
from dispatch_plan import RuntimeSnapshot, compile_plan
from dispatch_spec import DispatchSpec, Provider, ValidatedSpec

DID = "dlv-inputs0001"
REF = f"dispatch/{DID}"


def git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture(scope="module", autouse=True)
def _refuse_a_stand_in():
    """S9i: this file runs the real step, so a ``lane_inputs`` without a file is dropped first."""
    if not getattr(sys.modules.get("lane_inputs"), "__file__", None):
        sys.modules.pop("lane_inputs", None)


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    origin = tmp_path / "origin.git"
    git(tmp_path, "init", "--bare", "-q", "-b", "main", str(origin))
    repo = tmp_path / "repo"
    git(tmp_path, "clone", "-q", str(origin), str(repo))
    git(repo, "config", "user.email", "t@example.com")
    git(repo, "config", "user.name", "t")
    (repo / ".gitignore").write_text(".vnx/\n")
    git(repo, "add", ".gitignore"), git(repo, "commit", "-qm", "base")
    git(repo, "push", "-q", "origin", "HEAD:main")
    base = git(repo, "rev-parse", "HEAD")
    wt = tmp_path / "wt"
    git(repo, "worktree", "add", "-q", "-b", REF, str(wt))
    # S11: the publication record needs a project id and the lane's occupancy claim.
    monkeypatch.setenv("VNX_PROJECT_ID", "lane-inputs-test")
    import dispatch_worktree_isolation as dwi
    dwi._acquire_occupancy(DID, wt, repo)
    yield {"origin": origin, "repo": repo, "wt": wt, "base": base, "tmp": tmp_path}
    dwi._release_occupancy(wt)


def commit_forced(env, path, *, link_to=None):
    """Commit *path* past `.gitignore`, as a regular file or as a symlink to *link_to*."""
    target = env["wt"] / path
    target.parent.mkdir(parents=True, exist_ok=True)
    if link_to is None:
        target.write_text("earlier round report")
    else:
        target.symlink_to(link_to)
    git(env["wt"], "add", "-f", path)
    git(env["wt"], "commit", "-qm", f"add {path}")


def publish(env):
    with patch("lane_publication.ensure_pr",
               return_value={"pr_number": 7, "created": True, "reason": None}) as ensure:
        out = lp.publish(dispatch_id=DID, wt_path=env["wt"], repo_root=env["repo"], ref=REF,
                         base_sha=env["base"], remote_url=lp.read_remote_url(env["repo"]))
    return out, ensure


def pushed(env):
    return git(env["origin"], "for-each-ref", "--format=%(objectname)", f"refs/heads/{REF}")


def assert_refused(env, reason):
    out, ensure = publish(env)
    assert not out.ok and out.reason == reason, out
    assert ensure.call_count == 0 and pushed(env) == ""


@pytest.mark.parametrize("path", [".vnx/inputs/x.md", ".vnx/inputs/a/b.md", ".vnx/inputs"],
                         ids=["file_in_dir", "nested", "inputs_is_a_file"])
def test_inputs_in_pinned_tree_are_refused_without_a_push(env, path):
    commit_forced(env, path)
    assert_refused(env, "inputs_in_commit")


@pytest.mark.parametrize("link_to", ["../elsewhere", "/nonexistent/outside"], ids=["relative", "absolute"])
def test_inputs_as_a_symlink_is_refused_without_a_push(env, link_to):
    commit_forced(env, ".vnx/inputs", link_to=link_to)
    assert_refused(env, "inputs_in_commit")


def test_inputs_added_in_an_earlier_commit_still_in_the_tree_is_refused(env):
    commit_forced(env, ".vnx/inputs/x.md")
    (env["wt"] / "work.txt").write_text("work")
    git(env["wt"], "add", "work.txt"), git(env["wt"], "commit", "-qm", "work on top")
    assert_refused(env, "inputs_in_commit")


@pytest.mark.parametrize("path", ["work.txt", ".vnx/inputs_notes.md", ".vnx/inputsx/a.md", "docs/.vnx/inputs/a.md"])
def test_commit_without_vnx_inputs_is_published(env, path):
    commit_forced(env, path)
    out, ensure = publish(env)
    assert out.ok and out.pr_number == 7, out
    assert ensure.call_count == 1 and pushed(env) == out.sha


@pytest.mark.parametrize("path,reason", [(".vnx/report/x.md", "report_in_commit"),
                                         (".vnx/pr/title", "pr_metadata_in_commit")])
def test_other_lane_paths_keep_their_own_reason(env, path, reason):
    commit_forced(env, path)
    assert_refused(env, reason)


def test_unknown_pinned_sha_is_unreadable_not_a_pass(env):
    assert lp.check_pinned_tree(env["wt"], "0" * 40) == "pinned_tree_unreadable"


LANE_FILES = [(".vnx/inputs/x", "inputs_in_commit"), (".vnx/report/x.md", "report_in_commit"),
              (".vnx/pr/title", "pr_metadata_in_commit")]


def remove(env, path):
    git(env["wt"], "rm", "-qf", path)
    git(env["wt"], "commit", "-qm", f"remove {path}")


def work(env, name="work.txt"):
    (env["wt"] / name).write_text("work")
    git(env["wt"], "add", name), git(env["wt"], "commit", "-qm", f"add {name}")


@pytest.mark.parametrize("path,reason", LANE_FILES)
def test_added_then_removed_in_the_pushed_range_is_refused(env, path, reason):
    commit_forced(env, path)
    remove(env, path)
    assert lp.check_pinned_tree(env["wt"], git(env["wt"], "rev-parse", "HEAD")) is None
    assert_refused(env, reason)


def test_removing_a_lane_path_that_the_base_holds_is_refused(env):
    commit_forced(env, ".vnx/inputs/x")
    env["base"] = git(env["wt"], "rev-parse", "HEAD")
    remove(env, ".vnx/inputs/x")
    assert_refused(env, "inputs_in_commit")


def test_add_and_remove_on_a_merged_side_branch_is_refused(env):
    git(env["wt"], "checkout", "-qb", "side")
    commit_forced(env, ".vnx/inputs/x")
    remove(env, ".vnx/inputs/x")
    git(env["wt"], "checkout", "-q", REF)
    work(env)
    git(env["wt"], "merge", "-q", "--no-ff", "-m", "merge side", "side")
    assert_refused(env, "inputs_in_commit")


def test_a_graft_in_the_common_dir_does_not_hide_a_pushed_commit(env):
    commit_forced(env, ".vnx/inputs/x")
    remove(env, ".vnx/inputs/x")
    head = git(env["wt"], "rev-parse", "HEAD")
    (env["repo"] / ".git" / "info").mkdir(exist_ok=True)
    (env["repo"] / ".git" / "info" / "grafts").write_text(f"{head} {env['base']}\n")
    assert_refused(env, "inputs_in_commit")


def test_lane_paths_already_in_the_base_do_not_block(env):
    commit_forced(env, ".vnx/inputs/x")
    remove(env, ".vnx/inputs/x")
    env["base"] = git(env["wt"], "rev-parse", "HEAD")
    git(env["wt"], "push", "-q", "origin", "HEAD:main")  # a base is left out only when the remote holds it
    work(env)
    out, _ = publish(env)
    assert out.ok and pushed(env) == out.sha, out


@pytest.mark.parametrize("base", [None, "", "main", "--all", "0" * 40],
                         ids=["none", "empty", "ref_name", "option", "unknown_sha"])
def test_missing_or_unreadable_base_is_refused(env, base):
    work(env)
    env["base"] = base
    assert_refused(env, "pushed_range_unknown")


def test_base_that_is_not_an_ancestor_is_refused(env):
    git(env["wt"], "checkout", "-qb", "other")
    work(env, "other.txt")
    other = git(env["wt"], "rev-parse", "HEAD")
    git(env["wt"], "checkout", "-q", REF)
    work(env)
    env["base"] = other
    assert_refused(env, "pushed_range_unknown")


@pytest.mark.parametrize("command", ["merge-base", "log"])
def test_a_failing_range_git_call_is_refused(env, command):
    work(env)
    real = lp._git

    def failing(*args, **kwargs):
        if command in args:
            return subprocess.CompletedProcess(args, 128, "", "boom")
        return real(*args, **kwargs)

    with patch("lane_publication._git", side_effect=failing):
        assert_refused(env, "pushed_range_unknown")


def test_removed_canary_is_nowhere_in_the_remote(env):
    canary = "canary-7f3a9c1e5b"
    target = env["wt"] / ".vnx" / "inputs" / "x"
    target.parent.mkdir(parents=True)
    target.write_text(canary)
    git(env["wt"], "add", "-f", ".vnx/inputs/x"), git(env["wt"], "commit", "-qm", "add input")
    remove(env, ".vnx/inputs/x")
    assert_refused(env, "inputs_in_commit")
    assert canary not in git(env["origin"], "log", "--all", "-p")


CANARY = "sk-canary0123456789abcdefXYZ"  # S9a: what the lane writes into .vnx/inputs/


@pytest.fixture
def lane(env):
    data = env["tmp"] / "store"
    (data / "unified_reports").mkdir(parents=True)
    (data / "state").mkdir()
    (data / ".vnx-project-id").write_text("proj-a\n")
    (data / "unified_reports" / f"{DID}.md").write_text(f"round one\ntoken {CANARY}\n")
    for other in ("dlv-other0001.md", f"{DID}0.md", f"x{DID}.md", f"{DID}-r2.md", f"{DID}-r3.md"):
        (data / "unified_reports" / other).write_text("not for this round")
    return {**env, "data": data}


def select(lane, **over):
    import lane_inputs
    return lane_inputs.select_inputs(**{
        "dispatch_id": f"{DID}-r2", "project_id": "proj-a", "data_dir": lane["data"],
        "state_dir": lane["data"] / "state", "project_root": lane["repo"], "base_ref": "origin/main", **over})


@pytest.mark.parametrize("over,names", [
    ({}, [f"{DID}.md"]), ({"project_id": "proj-b"}, []), ({"project_id": ""}, []),
    ({"dispatch_id": "dlv-nothing01-r2"}, []), ({"dispatch_id": None}, []), ({"dispatch_id": ""}, []),
    ({"dispatch_id": f"../{DID}-r2"}, []), ({"dispatch_id": f"{DID} -r2"}, [])],
    ids=["own", "other_project", "no_project", "other_delivery", "none", "empty", "traversal", "malformed"])
def test_only_earlier_rounds_of_this_project_and_delivery_are_selected(lane, over, names):
    assert list(select(lane, **over)) == names


@pytest.mark.parametrize("suffix,names", [
    ("", []), ("-r1", [f"{DID}.md"]), ("-r2", [f"{DID}-r1.md", f"{DID}.md"])],
    ids=["base_is_round_0", "r1", "r2"])
def test_the_base_dispatch_is_round_0_and_rk_is_round_k(lane, suffix, names):
    reports = lane["data"] / "unified_reports"
    (reports / f"{DID}-r1.md").write_text("first rebuild")
    got = select(lane, dispatch_id=f"{DID}{suffix}")
    assert list(got) == names
    assert all(got[name] == (reports / name).read_text() for name in names)
    assert select(lane, dispatch_id=f"{DID}{suffix}", project_id="proj-b") == {}


def select_with_ci(lane, report, log, older=(), old=2):
    """A pushed delivery branch with one gate result for its head, and a fake ``gh``."""
    (lane["data"] / "unified_reports" / "gate.md").write_text("gate finding")
    git(lane["wt"], "push", "-q", "origin", f"HEAD:{REF}")
    git(lane["repo"], "fetch", "-q", "origin")
    results = lane["data"] / "state" / "review_gates" / "results"
    results.mkdir(parents=True)
    record = {"commit_sha": lane["base"], "branch": REF, "report_path": f"{lane['data']}/unified_reports/{report}"}
    (results / "pr-7-codex_gate.json").write_text(json.dumps(record))
    real = subprocess.run

    def run(argv, **kwargs):
        if argv[0] != "gh":
            return real(argv, **kwargs)
        logs = [log, *older]  # run 5 is the newest, 4 and lower are older; the last one is of another commit
        runs = [{"databaseId": 5 - i, "headSha": "old" if i == old else "abc", "workflowName": "VNX CI"}
                for i in range(len(logs))]
        out = json.dumps(runs) if argv[2] == "list" else logs[5 - int(argv[3])]
        return subprocess.CompletedProcess(argv, 1 if out is None else 0, out or "", "")

    with patch("lane_inputs.subprocess.run", side_effect=run):
        return select(lane, base_ref=f"origin/{REF}")


@pytest.mark.parametrize("report,log,ok", [
    ("gate.md", "test_x FAILED", True), ("gone.md", "x", False), ("../../escape.md", "x", False),
    ("gate.md", None, False), ("gate.md", "", False)], ids=["read", "gone", "outside", "gh_fails", "log_empty"])
def test_gate_report_and_ci_lines_are_selected_or_refused(lane, report, log, ok):
    import lane_inputs
    if not ok:
        with pytest.raises(lane_inputs.LaneInputsRefused, match="inputs_unavailable"):
            select_with_ci(lane, report, log)
        return
    got = select_with_ci(lane, report, log)
    assert got["gate-pr-7-codex_gate.md"] == "gate finding" and log in got["ci-failure.txt"]


def ci_file(lane, log, *older):
    return select_with_ci(lane, "gate.md", log, older)["ci-failure.txt"]


def ci_log(job, *texts):
    return "".join(f"{job}\tRun tests\t\ufeff2026-12-29T08:09:22.1965879Z {text}\n" for text in texts)


def test_a_red_test_far_above_the_end_of_the_log_is_named_first(lane):
    log = ci_log("shard 1", "FAILED tests/test_a.py::test_red", "E   assert 1 == 2") + ci_log("sum", *["noise"] * 201)
    top = ci_file(lane, log).split("the last 80 lines of the log:")[0]
    assert "shard 1\tFAILED tests/test_a.py::test_red\nshard 1\tE   assert 1 == 2\n" in top


def test_every_red_run_of_the_newest_commit_gets_a_part(lane):
    got = ci_file(lane, ci_log("guard", "plain"), ci_log("shard", "FAILED t.py::test_red"), ci_log("x", "stale"))
    newer, older = got.split("CI run 4 (VNX CI) on abc")
    assert "CI run 5 (VNX CI) on abc\nno test is named in this log" in newer
    assert "FAILED t.py::test_red" in older and "no test is named" not in older and "stale" not in got


@pytest.mark.parametrize("count,last", [
    (4, None), (5, "1 more red runs of abc are left out: 1"),
    (10, "at least 6 more red runs of abc are left out: 1, 0, -1, -2, -3, -4")], ids=["four", "five", "ten"])
def test_red_runs_that_are_left_out_are_named(lane, count, last):
    logs = [ci_log("s", f"FAILED t.py::test_{n}") for n in range(count)]
    got = select_with_ci(lane, "gate.md", logs[0], logs[1:], old=None)["ci-failure.txt"]
    assert got.count("(VNX CI) on abc") == 4
    if last is None:  # byte for byte what it was: it ends with the log of the fourth run
        assert got.endswith("FAILED t.py::test_3\n") and "left out" not in got
    else:
        assert got.endswith(f"\n{last}\n")


def test_named_tests_survive_the_limit_and_the_rest_is_counted(lane):
    log = ci_log("s", *["E   boom"] * 130, *[f"FAILED t.py::test_{n}" for n in range(9)])
    top = ci_file(lane, log).split("the last 80 lines of the log:")[0]
    assert all(f"test_{n}\n" in top for n in range(9))
    assert top.count("E   boom") == 111 and "19 more such lines are left out" in top


def test_a_key_across_the_line_cut_is_masked_before_the_cut(lane):
    made_up = "sk-" + "madeup0123456789abcdef"
    got = ci_file(lane, ci_log("s", "E   " + "a" * 385 + " " + made_up))
    assert made_up[:6] not in got and max(map(len, got.splitlines())) == 400


def test_a_run_without_lines_is_named_beside_one_with_lines(lane):
    got = ci_file(lane, "", ci_log("s", "FAILED t.py::test_red"))
    assert "CI run 5 shows no failing lines" in got and "CI run 4 (VNX CI)" in got and "test_red" in got


def test_only_runs_without_lines_are_refused(lane):
    import lane_inputs
    with pytest.raises(lane_inputs.LaneInputsRefused, match="CI run 5 is red but shows no failing lines"):
        ci_file(lane, "", " \n")


def run_lane(lane, base_ref="origin/main"):
    """Through the envelope entry point; returns (result, spawn mock, receipts text)."""
    instruction = lane["tmp"] / "instruction.md"
    instruction.write_text("# round two\n")
    spec = DispatchSpec(
        schema_version=1, project_id="proj-a", dispatch_id=f"{DID}-r2", staging_id="s",
        instruction_file=instruction, role="backend-developer", target_slot="T1", gate="codex_gate",
        dispatch_paths=(), base_ref=base_ref, provider=Provider.CLAUDE, model="sonnet", pr_id=None,
        allow_headless=True, headless_reason="test")
    vspec = ValidatedSpec(spec, instruction.read_text(), (), hashlib.sha256(instruction.read_bytes()).hexdigest())
    plan = compile_plan(vspec, RuntimeSnapshot(staging_promoted=True, target_health={"T1": "healthy"},
                                               target_capable={"T1": True}))
    with patch("dispatch_worktree_isolation.create_dispatch_worktree", return_value=lane["wt"]), \
         patch("dispatch_worktree_isolation.resolve_consumer_project_root", return_value=lane["repo"]), \
         patch("dispatch_worktree_isolation.remove_dispatch_worktree"), \
         patch("dispatch_envelope.ClaudeSubprocessAdapter.run", return_value=_AdapterResult(1, "", "failure")) as spawn:
        result = run_envelope_headless_plan(
            plan, issue_permit(plan), state_dir=lane["data"] / "state", data_dir=lane["data"])
    receipts = lane["data"] / "state" / "t0_receipts.ndjson"
    return result, spawn, receipts.read_text() if receipts.exists() else ""


def test_the_spawn_finds_masked_read_only_inputs_and_no_log_holds_the_value(lane, caplog):
    caplog.set_level(logging.DEBUG)
    _, spawn, _ = run_lane(lane)
    written = lane["wt"] / ".vnx" / "inputs" / f"{DID}.md"
    assert spawn.call_count == 1
    assert "round one" in written.read_text() and CANARY not in written.read_text()
    assert stat.S_IMODE(written.stat().st_mode) == 0o444
    assert f"in {DID}.md" in caplog.text and CANARY not in caplog.text
    assert git(lane["wt"], "status", "--porcelain", "--untracked-files=all") == ""


@pytest.mark.parametrize("case,reason", [("fetch", "base_fetch_failed"), ("report", "inputs_unavailable"),
                                         ("symlink", "inputs_unavailable")])
def test_a_refusal_leaves_a_receipt_with_its_reason_and_spawns_nothing(lane, case, reason):
    outside = lane["tmp"] / "outside"
    outside.mkdir()
    if case == "report":
        (lane["data"] / "unified_reports" / f"{DID}-r1.md").mkdir()  # listed, but not a readable file
    elif case == "symlink":
        (lane["wt"] / ".vnx").mkdir()
        (lane["wt"] / ".vnx" / "inputs").symlink_to(outside)
    result, spawn, receipts = run_lane(lane, "origin/absent" if case == "fetch" else "origin/main")
    assert spawn.call_count == 0 and result.status == "failure" and reason in result.error
    assert reason in receipts and not list(outside.iterdir())


def test_an_unrelated_module_needs_no_jsonschema(tmp_path):
    """Profile C installs pytest and pyyaml only: the suite-wide fixtures must not pull in the lane."""
    tests = Path(__file__).resolve().parent
    code = "import sys, pytest; sys.modules['jsonschema'] = None; sys.exit(pytest.main(sys.argv[1:]))"
    run = subprocess.run(
        [sys.executable, "-c", code, str(tests / "test_docs_command_validation.py"), "-q",
         "-p", "no:cacheprovider", f"--basetemp={tmp_path / 'inner'}"],
        cwd=tests.parent, capture_output=True, text=True, timeout=300)
    assert run.returncode == 0, run.stdout[-3000:]


def test_a_stand_in_planted_before_this_file_is_removed_before_the_real_import(tmp_path):
    code = ("import sys, types, pytest; sys.modules['lane_inputs'] = types.ModuleType('lane_inputs'); "
            "sys.exit(pytest.main(sys.argv[1:]))")
    run = subprocess.run(
        [sys.executable, "-c", code, f"{Path(__file__).resolve()}::test_only_earlier_rounds_of_this_project_and_delivery_are_selected",
         "-q", "-p", "no:cacheprovider", f"--basetemp={tmp_path / 'inner'}"],
        cwd=Path(__file__).resolve().parent.parent, capture_output=True, text=True, timeout=300)
    assert run.returncode == 0, run.stdout[-3000:]


def test_the_stand_in_survives_a_monkeypatch_undo_and_ends_with_its_test(tmp_path):
    """S9i: the two suite-wide fixtures alone, around a test that undoes its own ``monkeypatch``."""
    (tmp_path / "conftest.py").write_text(
        "import importlib.util\n"
        f"spec = importlib.util.spec_from_file_location('suite_conftest', {str(Path(__file__).parent / 'conftest.py')!r})\n"
        "suite = importlib.util.module_from_spec(spec)\n"
        "spec.loader.exec_module(suite)\n"
        "_lane_inputs_off = suite._lane_inputs_off\n"
        "_restore_sys_modules = suite._restore_sys_modules\n")
    (tmp_path / "test_undo.py").write_text(
        "import sys\n\n"
        "def test_undo(monkeypatch):\n"
        "    stand_in = sys.modules['lane_inputs']\n"
        "    monkeypatch.undo()\n"
        "    assert sys.modules.get('lane_inputs') is stand_in and stand_in.bring_inputs() is None\n")
    code = ("import sys, pytest; rc = pytest.main(sys.argv[1:]); "
            "sys.exit(rc or (7 if 'lane_inputs' in sys.modules else 0))")
    run = subprocess.run(
        [sys.executable, "-c", code, str(tmp_path), "-q", "-p", "no:cacheprovider",
         f"--rootdir={tmp_path}", f"--confcutdir={tmp_path}", f"--basetemp={tmp_path / 'inner'}"],
        cwd=tmp_path, capture_output=True, text=True, timeout=300)
    assert run.returncode == 0, f"exit {run.returncode}\n{run.stdout[-3000:]}"
