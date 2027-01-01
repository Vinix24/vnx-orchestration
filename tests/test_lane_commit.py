"""The lane commits what a codex builder left (ADR-100): real git, a linked worktree, no mock of git."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
sys.path[:0] = [str(SCRIPTS / "lib"), str(SCRIPTS / "hooks")]

import dispatch_envelope as de  # noqa: E402
import dispatch_worktree_isolation as isolation  # noqa: E402
import lane_commit as lc  # noqa: E402
import pretooluse_worker_scope_enforce as hook  # noqa: E402
from dispatch_spec import DispatchPath, PathAccess, Provider  # noqa: E402

DID = "dlv-commit01"


def git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout


@pytest.fixture
def wt(tmp_path, monkeypatch):
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1"), monkeypatch.setenv("VNX_GLOBAL_CONFIG_FILE", str(tmp_path / "config.json"))
    monkeypatch.setenv("VNX_DATA_DIR", str(tmp_path / "data")), monkeypatch.setenv("VNX_DATA_DIR_EXPLICIT", "1")
    for name in ("VNX_PROJECT_ROOT", "PROJECT_ROOT", "VNX_HOME", "VNX_STATE_DIR", "VNX_REPORT_PATH", "VNX_DISPATCH_TMPDIR", "VNX_ENFORCE_WORKER_PERMISSIONS", "VNX_OVERRIDE_ENFORCE_WORKER_PERMISSIONS"):
        monkeypatch.delenv(name, raising=False)
    repo, tree = tmp_path / "repo", tmp_path / "wt"
    git(tmp_path, "init", "-q", "-b", "main", str(repo))
    git(repo, "config", "user.name", "Project Owner"), git(repo, "config", "user.email", "owner@example.com")
    (repo / "src").mkdir(), (repo / ".vnx").mkdir()
    for name in ("src/a.py", "src/gone.py", "src/run.sh", "other.txt", ".vnx/policy.yaml"):
        (repo / name).write_text(name)
    git(repo, "add", "."), git(repo, "commit", "-qm", "base"), git(repo, "worktree", "add", "-qb", f"dispatch/{DID}", str(tree))
    return tree


def commit(wt, paths=(), base="main", text="intro\n# feat(x): the title\n# second\n", role=None):
    repo = wt.parent / "repo"
    inputs = lc.read_inputs(project_root=repo, wt_path=wt, instruction=text, dispatch_id=DID)
    return lc.commit_builder_work(
        inputs=inputs, project_root=repo, wt_path=wt, allowed=lc.write_rule(role, list(paths)), dispatch_id=DID,
        provider="codex", model="gpt-x", base_sha=base and git(repo, "rev-parse", base).strip())


def state(wt):
    files = {p: p.read_bytes() for p in wt.rglob("*") if p.is_file()}
    return git(wt, "rev-parse", "HEAD"), git(wt, "ls-files", "-s"), files


def test_one_commit_holds_the_work_and_no_hook_or_filter_ran(wt):
    repo, ran = wt.parent / "repo", wt.parent / "ran"
    for hook in ("pre-commit", "post-commit", "reference-transaction", "post-index-change"):
        path = repo / ".git" / "hooks" / hook
        path.parent.mkdir(exist_ok=True), path.write_text(f"#!/bin/sh\necho {hook} >> '{ran}'\n"), path.chmod(0o755)
    git(repo, "config", "filter.spy.clean", f"echo filter >> '{ran}'; cat")
    (wt / ".gitattributes").write_text("src/a.py -filter\nstray.txt filter=spy\nother.txt filter=spy\n")
    (wt / "src/a.py").write_text("changed"), (wt / "src/gone.py").unlink(), (wt / "src/run.sh").chmod(0o755)
    odd = ["src/a b.py", "src/*", "src/line\nbreak"]
    for name in [*odd, "stray.txt", ".vnx/new"]:
        (wt / name).write_text("new")
    assert commit(wt, ["src/", ".gitattributes"]) == "left out, outside the write scope: 'stray.txt'"
    assert not ran.exists()
    rows = git(wt, "diff-tree", "-r", "--name-status", "-z", "main", "HEAD").split("\0")[:-1]
    assert dict(zip(rows[1::2], rows[::2])) == {
        ".gitattributes": "A", "src/a.py": "M", "src/gone.py": "D", "src/run.sh": "M", **dict.fromkeys(odd, "A")}
    assert git(wt, "ls-tree", "HEAD", "src/run.sh").startswith("100755") and git(wt, "show", "HEAD:src/a.py") == "changed"
    assert git(wt, "log", "-1", "--format=%P|%an <%ae>|%cn <%ce>|%B").strip() == (
        git(wt, "rev-parse", "main").strip() + "|Project Owner <owner@example.com>" * 2
        + f"|feat(x): the title\n\nProvider: codex, model: gpt-x\n\nDispatch-ID: {DID}")
    git(repo, "config", "--unset", "filter.spy.clean")
    assert git(wt, "status", "--porcelain").splitlines() == ["?? .vnx/new", "?? stray.txt"]
    assert git(wt, "symbolic-ref", "HEAD").strip() == f"refs/heads/dispatch/{DID}"


def nested(wt):
    git(wt.parent, "clone", "-q", "repo", str(wt / "src/inner"))


@pytest.mark.parametrize("act,paths,why", [
    (lambda wt: (wt / "other.txt").write_text("x"), ["src"], "outside_scope: 'other.txt'"),
    (lambda wt: (wt / "other.txt").unlink(), ["other/**"], "outside_scope: 'other.txt'"),
    (lambda wt: (wt / ".vnx/policy.yaml").write_text("x"), (), "outside_scope: '.vnx/policy.yaml'"),
    (nested, (), "nested_repository: 'src/inner/'"),
    (lambda wt: git(wt, "commit", "-q", "--allow-empty", "-m", "other"), (), "head_moved"),
    (lambda wt: None, (), "no_changes"),
    (lambda wt: (wt / "src/new").write_text("x"), ["src:read"], "no_changes: left out: 'src/new'"),
    (lambda wt: ((wt / "src/new").write_text("x"), Path(git(wt, "rev-parse", "--git-dir").strip(), "index.lock").touch()),
     (), "commit_git_failed: git read-tree"),
    *((lambda wt, rule=rule: ((wt / ".gitattributes").write_text(f"src/a.py {rule}\n"), (wt / "src/a.py").write_text("x")),
       (), "filter_attribute: 'src/a.py'$") for rule in ("filter=lfs", "filter=", "filter")),
])
def test_a_refusal_changes_nothing(wt, act, paths, why):
    act(wt)
    before = state(wt)
    with pytest.raises(lc.LaneCommitRefused, match=f"^{why}"):
        commit(wt, paths)
    assert state(wt) == before


def test_a_filled_submodule_is_refused_without_running_its_git(wt):
    repo = wt.parent / "repo"
    git(repo, "update-index", "--add", "--cacheinfo", f"160000,{git(repo, 'rev-parse', 'HEAD').strip()},sub")
    git(repo, "commit", "-qm", "sub"), git(wt, "reset", "-q", "--hard", "main")
    (wt / "src/a.py").write_text("x")
    assert commit(wt) == ""
    git(wt, "reset", "-q", "--hard", "main"), (wt / "sub/file").write_text("x")
    with pytest.raises(lc.LaneCommitRefused, match="nested_repository: 'sub'"):
        commit(wt)


def test_no_identity_is_refused_and_a_missing_title_falls_back(wt):
    (wt / "src/a.py").write_text("x"), commit(wt, text="no title")
    assert git(wt, "log", "-1", "--format=%s").strip() == f"dispatch({DID})"
    git(wt, "config", "--unset", "user.email")
    with pytest.raises(lc.LaneCommitRefused, match="no_identity"):
        commit(wt)


@pytest.mark.parametrize("base", [None, ""])
def test_an_unknown_base_is_refused(wt, base):
    (wt / "src/a.py").write_text("x")
    with pytest.raises(lc.LaneCommitRefused, match="base_unknown"):
        commit(wt, base=base)


def test_a_file_that_changes_during_the_commit_is_refused(wt, monkeypatch):
    real = lc._select

    def select_then_restore(*args):
        chosen = real(*args)
        (wt / "src/a.py").write_text("src/a.py")
        return chosen

    monkeypatch.setattr(lc, "_select", select_then_restore)
    (wt / "src/a.py").write_text("x")
    with pytest.raises(lc.LaneCommitRefused, match="worktree_changed"):
        commit(wt)
    assert git(wt, "rev-parse", "HEAD") == git(wt, "rev-parse", "main")


@pytest.mark.parametrize("base_rule,hidden", [("old*\n", "':(top)new1', 'src/.gitignore', 'src/own'"), (None, "':(top)new1', 'old1', 'src/.gitignore', 'src/own'")])
def test_what_an_ignore_rule_of_the_run_hides_is_named(wt, base_rule, hidden):
    repo = wt.parent / "repo"
    if base_rule:
        (repo / ".gitignore").write_text(base_rule), git(repo, "add", "."), git(repo, "commit", "-qm", "rules")
        git(wt, "reset", "-q", "--hard", "main")
    (wt / ".gitignore").write_text("old*\n*new*\n"), (wt / "src/.gitignore").write_text("*\n")
    for name in ("old1", ":(top)new1", "src/own"):
        (wt / name).write_text("x")
    assert commit(wt) == f"hidden by an ignore rule of this run: {hidden}"
    assert git(wt, "diff-tree", "-r", "--name-only", "main", "HEAD") == ".gitignore\n"


@pytest.mark.parametrize("role,paths,name,allowed", [
    (None, [], "src/new", True), (None, [], "a/b/c/d/e/f/new", False), ("no-such-role", [], "src/new", True),
    (None, ["src/**"], "src/deep/new", True), (None, ["src/**"], "stray", False), (None, ["src"], "src/deep/new", True),
    (None, ["src"], "srcs/new", False), (None, ["src/n.py"], "src/n.py", True), (None, ["src/n.py"], "src/n.py.bak", False),
    (None, ["src:read"], "src/new", False), (None, ["src:read", "stray:create"], "stray", True), ("frontend-developer", [], "src/new", False),
    ("frontend-developer", ["src", "dashboard"], "src/new", False), ("frontend-developer", ["src", "dashboard"], "dashboard/new", True)])
def test_the_hook_and_the_lane_allow_the_same(wt, monkeypatch, role, paths, name, allowed):
    monkeypatch.setenv("VNX_ENFORCE_WORKER_PERMISSIONS", "1"), monkeypatch.setenv("VNX_WORKER_ROLE", role or "")
    monkeypatch.setenv("VNX_DISPATCH_PATHS", json.dumps(paths))
    call = {"tool_name": "Write", "tool_input": {"file_path": str(wt / name)}, "cwd": str(wt)}
    assert (hook.evaluate(call)[0] == "allow") is allowed
    (wt / name).parent.mkdir(parents=True, exist_ok=True), (wt / name).write_text("x")
    if allowed:
        assert commit(wt, paths, role=role) == ""
        assert git(wt, "diff-tree", "-r", "--name-only", "main", "HEAD") == f"{name}\n"
    else:
        with pytest.raises(lc.LaneCommitRefused, match=f"no_changes: left out: '{name}'"):
            commit(wt, paths, role=role)


def test_a_policy_that_cannot_be_read_refuses_only_with_the_hook_on(wt, monkeypatch):
    (policy := wt.parent / "broken/.vnx/worker_permissions.yaml").parent.mkdir(parents=True), policy.write_text("profiles: [")
    monkeypatch.setenv("VNX_PROJECT_ROOT", str(wt.parent / "broken"))
    assert lc.write_rule("backend-developer", [])("docs/a.md")
    monkeypatch.setenv("VNX_ENFORCE_WORKER_PERMISSIONS", "1")
    with pytest.raises(lc.LaneCommitRefused, match="permission_policy_refused"):
        lc.write_rule("backend-developer", [])


@pytest.mark.parametrize("switch,config,on", [(None, None, False), ("maybe", None, False), ("1", None, True), (None, "{", True)])
def test_the_role_counts_only_while_the_hook_is_on(wt, monkeypatch, switch, config, on):
    names = ["changelog.d/x.md", "docs/core/A.md", "scripts/lib/a.py"]
    for name in [*names, "stray"]:
        (wt / name).parent.mkdir(parents=True, exist_ok=True), (wt / name).write_text("base")
    git(wt, "add", names[1]), git(wt, "commit", "-qm", "doc"), (wt / names[1]).write_text("changed")
    switch and monkeypatch.setenv("VNX_ENFORCE_WORKER_PERMISSIONS", switch)
    config and ((wt.parent / "config.json").write_text(config), monkeypatch.setenv("VNX_OVERRIDE_ENFORCEMENT_PROFILE", "shadow"))
    if on:
        with pytest.raises(lc.LaneCommitRefused, match="outside_scope: 'docs/core/A.md'"):
            commit(wt, names, role="backend-developer", base="dispatch/" + DID)
    else:
        assert commit(wt, names, role="backend-developer", base="dispatch/" + DID).endswith("write scope: 'stray'")
        assert git(wt, "diff-tree", "-r", "--name-only", "HEAD~1", "HEAD").split() == names


def lane(wt, monkeypatch, work, provider=Provider.CODEX, status="success"):
    """The real work block of the envelope and its push guard; only the publication is a stand-in."""
    repo, seen = wt.parent / "repo", []
    (text := wt.parent / "instruction.md").write_text("# feat(x): by the lane\n")
    isolation._write_claim_atomic(DID, worktree_path=wt, project_root=repo, base_ref="main", branch=f"dispatch/{DID}",
                                  base_sha=git(repo, "rev-parse", "main").strip())

    def worker():
        seen.append("worker"), work()
        return de._AdapterResult(returncode=0, completion_text="done", status=status)

    monkeypatch.setattr(de, "_lane_publish", lambda state, did, wt_path, root, ref, base, result, *rest, **kw: (
        seen.append((state, git(wt_path, "log", "-1", "--format=%s").strip())) or (result, None)))
    monkeypatch.setattr("publication_outcome.settle", lambda result, **_: result)
    plan = SimpleNamespace(dispatch_id=DID, provider=provider, model="gpt-x", role=None, instruction_file=text, work_ref=None,
                           dispatch_paths=(DispatchPath("src/**", PathAccess.READ_WRITE),))
    return de._work_then_govern(
        SimpleNamespace(govern=lambda spec, result, *a, **kw: result, close=lambda result: None), plan,
        SimpleNamespace(data_dir=None, provider=provider.value, role=None, terminal_id="T1"), worker, lane_word="provider",
        state_dir=wt.parent, wt_path=wt, project_root=repo, base_ref="main", target_branch=f"dispatch/{DID}", skip_pr=True,
        target_remote_head=None, integrity=None), seen


def test_the_lane_commits_for_codex_and_the_push_guard_sees_it(wt, monkeypatch):
    result, seen = lane(wt, monkeypatch, lambda: [(wt / name).write_text("x") for name in ("src/a.py", "stray")])
    assert seen == ["worker", ("committed", "feat(x): by the lane")]
    assert (result.status, result.completion_text) == ("success", "done\n[lane-commit] left out, outside the write scope: 'stray'")


@pytest.mark.parametrize("provider,status", [(Provider.CLAUDE, "success"), (Provider.CODEX, "failure")])
def test_no_commit_for_another_builder_or_a_failed_run(wt, monkeypatch, provider, status):
    result, _ = lane(wt, monkeypatch, lambda: (wt / "src/a.py").write_text("x"), provider, status)
    assert result.status == status and git(wt, "rev-parse", "HEAD") == git(wt, "rev-parse", "main")


def test_a_refused_commit_or_a_missing_identity_is_a_failed_run(wt, monkeypatch):
    result, seen = lane(wt, monkeypatch, lambda: None)
    assert (result.status, result.returncode, result.error, seen) == ("failure", 1, "no_changes", ["worker"])
    git(wt, "config", "--unset", "user.email"), isolation._claim_path(DID, wt.parent / "repo").unlink()
    result, seen = lane(wt, monkeypatch, lambda: None)
    assert result.status == "failure" and "no_identity" in result.error and seen == []
