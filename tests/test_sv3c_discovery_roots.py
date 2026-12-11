"""SV-3c (scratch-volume): ``discovery_roots`` keeps every old root that still holds work."""
import json
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts" / "lib"))

import worktree_location as wl


def _git(cwd, *args):
    subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True)


@pytest.fixture()
def env(tmp_path, monkeypatch):
    """A repo with the key unset and an isolated claim registry."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "--allow-empty", "-m", "i")
    for name in (wl.WORKTREE_ROOT_KEY, "VNX_BENCH_WORKTREE_ROOT"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("VNX_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("VNX_DATA_DIR_EXPLICIT", "1")
    monkeypatch.setattr(wl.config_runtime, "get", lambda key, strict=False: None)
    claims = tmp_path / "data" / "state" / "dispatch_worktree_claims"
    claims.mkdir(parents=True)
    default = repo / ".vnx-data" / "worktrees"
    return {"repo": repo, "tmp": tmp_path.resolve(), "claims": claims, "default": default}


def _roots(env):
    return wl.resolve_worktree_location("p", env["repo"]).discovery_roots


def _add(env, rel):
    path = env["tmp"] / rel
    _git(env["repo"], "worktree", "add", "-q", "-b", rel.replace("/", "-"), str(path))
    return path


@pytest.mark.parametrize("name", ["dispatch-a", "gate-a", "pool-a"])
def test_root_of_a_registered_worktree_stays_with_key_unset(env, name):
    _add(env, f"vol/{name}")
    assert _roots(env) == (env["default"], env["tmp"] / "vol")


def test_create_root_first_and_no_duplicates(env):
    _add(env, "vol/dispatch-a")
    _add(env, "vol/dispatch-b")
    _git(env["repo"], "worktree", "add", "-q", "-b", "d", str(env["default"] / "dispatch-d"))
    roots = _roots(env)
    assert roots == (env["default"], env["tmp"] / "vol")


def test_unmanaged_name_and_emptied_root_stay_out(env):
    _add(env, "elsewhere/my-feature")
    gone = _add(env, "vol/dispatch-a")
    _git(env["repo"], "worktree", "remove", str(gone))
    assert _roots(env) == (env["default"],)


def test_claim_alone_keeps_a_root(env):
    (env["claims"] / "a.json").write_text(
        json.dumps({"worktree_path": str(env["tmp"] / "vol" / "dispatch-a")}))
    (env["claims"] / "a.occupancy").write_text("")
    assert _roots(env) == (env["default"], env["tmp"] / "vol")


@pytest.mark.parametrize("body", [
    "", "not json", "[]", "{}", '{"worktree_path": null}', '{"worktree_path": ""}',
    '{"worktree_path": 7}', '{"worktree_path": "rel/dispatch-a"}'])
def test_unusable_claim_is_reported_not_refused(env, body):
    """SV-3d: it no longer refuses discovery; it is named, and the other roots stay."""
    (env["claims"] / "a.json").write_text(body)
    location = wl.resolve_worktree_location("p", env["repo"])
    assert [c.file.name for c in location.unusable_claims] == ["a.json"]
    assert location.create_root in location.discovery_roots


def test_unlistable_claims_dir_refuses(env):
    env["claims"].rmdir()
    env["claims"].write_text("")
    with pytest.raises(wl.WorktreeLocationError) as ei:
        _roots(env)
    assert ei.value.reason == "worktree_root_unreadable"


@pytest.mark.parametrize("breakage", ["corrupt_repo", "no_git_binary"])
def test_failing_git_worktree_list_refuses(env, monkeypatch, breakage):
    if breakage == "corrupt_repo":
        (env["repo"] / ".git" / "HEAD").write_text("garbage\n")
    else:
        monkeypatch.setenv("PATH", str(env["tmp"] / "empty"))
    with pytest.raises(wl.WorktreeLocationError) as ei:
        _roots(env)
    assert ei.value.reason == "worktree_root_unreadable"


def test_create_root_for_makers_does_not_depend_on_old_roots(env):
    (env["claims"] / "a.json").write_text("not json")
    assert wl.create_root_for(env["repo"]) == env["default"]


@pytest.mark.parametrize("source", ["git", "claim", "symlinked_claim", "from_linked_worktree"])
def test_root_that_contains_the_checkout_refuses(env, source):
    repo, root = env["repo"], env["tmp"]
    sibling = root / "dispatch-x"
    if source == "claim":
        (env["claims"] / "a.json").write_text(json.dumps({"worktree_path": str(sibling)}))
    elif source == "symlinked_claim":
        link = root / "vol" / "link"
        link.parent.mkdir()
        link.symlink_to(root)
        (env["claims"] / "a.json").write_text(json.dumps({"worktree_path": str(link / "dispatch-x")}))
        root, sibling = link, link / "dispatch-x"
    else:
        _add(env, "dispatch-x")
        if source == "from_linked_worktree":
            repo = _add(env, "vol/feature")
    with pytest.raises(wl.WorktreeLocationError) as ei:
        wl.resolve_worktree_location("p", repo)
    assert ei.value.reason == "worktree_root_contains_checkout"
    assert f"worktree {sibling} " in str(ei.value) and f"root {root} " in str(ei.value)
