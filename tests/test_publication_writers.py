"""Every push of VNX to GitHub is read for secrets and private names first (ADR-100 A2). Every name is invented."""
import subprocess, sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts" / "lib"))

import chain_origin_anchor as coa
import pr_enforcement as pe
import publication_guard as pg
import worktree_release as wr

NAME, CANARY, BRANCH, SEAL = "Acme Example", "ghp_" + "Ca7" * 10, "dispatch/dlv-1", "chain-origin-seal/t/epoch-1"
FOUND, SECRET = "private_name_in_publication", "secret_in_publication"

def git(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True).stdout.strip()

def commit(cwd, name, text, message="work"):
    (Path(cwd) / name).write_text(text)
    git(cwd, "add", "-A"), git(cwd, "commit", "-qm", message)

@pytest.fixture
def box(tmp_path, monkeypatch):
    home, bare, repo = tmp_path / "home", tmp_path / "origin.git", tmp_path / "repo"
    names = home / ".config/vnx/private-names.txt"
    names.parent.mkdir(parents=True), names.write_text(f"{NAME}\n")
    for key, value in {"HOME": home, "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1",
                       **{f"GIT_{who}_{what}": "t@example.com" for who in ("AUTHOR", "COMMITTER") for what in ("NAME", "EMAIL")}}.items():
        monkeypatch.setenv(key, str(value))
    for key in ("VNX_PRIVATE_NAMES_FILE", "VNX_PUBLICATION_NAME_CHECK", "VNX_DISPATCH_ID"):
        monkeypatch.delenv(key, raising=False)
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(bare)], check=True)
    subprocess.run(["git", "clone", "-q", str(bare), str(repo)], check=True, capture_output=True)
    git(repo, "checkout", "-qB", "main"), commit(repo, "a.txt", "a\n"), git(repo, "push", "-q", "-u", "origin", "main")
    wt = repo / ".vnx-data" / "worktrees" / "wt"
    git(repo, "worktree", "add", "-q", "-b", BRANCH, str(wt), "origin/main")
    said = SimpleNamespace(bare=bare, repo=repo, wt=wt)
    said.refs = lambda: set(git(bare, "for-each-ref", "--format=%(refname:lstrip=2)").split())
    return said

def _enforce(box, cwd, detach=False):
    git(box.wt, "checkout", "-q", "--detach") if detach else None
    out = pe._push_branch(branch=BRANCH, cwd=cwd)
    assert out.landed is out.ok
    return out.ok, out.reason

def _rescue(box, kind, branch=BRANCH):
    if kind != "unpushed_commits":
        (box.wt / "late.txt").write_text("late\n")
    ok, ref, why = wr.rescue_worktree(str(box.wt), branch, kind, dry_run=False)
    assert ok or (ref == "" and box.wt.is_dir())
    return ok, why

def _seal(box, act):
    try:
        act()
    except RuntimeError as exc:
        return False, str(exc)
    return True, ""

PUSHES = {
    "enforce": (BRANCH, lambda box: _enforce(box, box.wt)), "enforce detached": (BRANCH, lambda box: _enforce(box, box.wt, True)),
    "enforce from the main checkout": (BRANCH, lambda box: _enforce(box, box.repo)),
    "rescue committable": (f"vnx-release/{BRANCH}", lambda box: _rescue(box, "committable")),
    "rescue unpushed": (BRANCH, lambda box: _rescue(box, "unpushed_commits", f"refs/heads/{BRANCH}")),
    "rescue both": (BRANCH, lambda box: _rescue(box, "both")),
    "seal": (SEAL, lambda box: _seal(box, lambda: coa._commit_and_push_anchor(box.wt, "main", [{"key": "k"}], identity="t", epoch=1))),
    "seal resumed": (SEAL, lambda box: (git(box.wt, "branch", SEAL), _seal(box, lambda: coa._resume_partial_seal(box.repo, "main", "t", 1)))[1]),
}

@pytest.mark.parametrize("text, reason", [(NAME, FOUND), (CANARY, SECRET), ("fine", None)], ids=["name", "secret", "clean"])
@pytest.mark.parametrize("writer", PUSHES)
def test_a_push_reads_every_commit_first(box, monkeypatch, caplog, writer, text, reason):
    monkeypatch.setattr(coa, "ensure_pr", lambda *a, **k: {"pr_number": None})
    ref, push = PUSHES[writer]
    commit(box.wt, "b.txt", f"x\n{text}\n"), commit(box.wt, "b.txt", "x\n")  # gone again in the last commit
    ok, why = push(box)
    assert ok is (reason is None) and (reason is None or reason in why), why
    assert box.refs() == ({"main"} if reason else {"main", ref})
    assert text == "fine" or text not in f"{why}{caplog.text}"

@pytest.mark.parametrize("writer", PUSHES)
def test_a_commit_that_arrives_after_the_reading_is_not_pushed(box, monkeypatch, writer):
    monkeypatch.setattr(coa, "ensure_pr", lambda *a, **k: {"pr_number": None})
    ref, push = PUSHES[writer]
    local = "HEAD" if writer == "enforce detached" else f"refs/heads/{SEAL if ref == SEAL else BRANCH}"
    reading, seen = pg.lane._find_published_names, {}

    def read_then_commit(*args):
        verdict, seen["read"] = reading(*args), git(box.wt, "rev-parse", local)
        seen["new"] = git(box.wt, "commit-tree", f"{local}^{{tree}}", "-p", seen["read"], "-m", NAME)
        git(box.wt, "update-ref", local, seen["new"])
        return verdict

    monkeypatch.setattr(pg.lane, "_find_published_names", read_then_commit)
    commit(box.wt, "b.txt", "x\n")
    ok, why = push(box)
    assert git(box.bare, "rev-parse", ref) == seen["read"] == git(box.repo, "rev-parse", f"refs/remotes/origin/{ref}")
    assert subprocess.run(["git", "-C", str(box.bare), "cat-file", "-e", seen["new"]], capture_output=True).returncode != 0
    if writer.startswith("rescue"):
        assert not ok and "head_moved_during_push" in why
        assert box.wt.is_dir() and git(box.wt, "rev-parse", "HEAD") == seen["new"]
    else:
        assert ok, why

@pytest.mark.parametrize("writer", PUSHES)
def test_the_worktree_configuration_does_not_move_the_push(box, monkeypatch, writer):
    monkeypatch.setattr(coa, "ensure_pr", lambda *a, **k: {"pr_number": None})
    ref, push = PUSHES[writer]
    second, reading = box.repo.parent / "second.git", pg.lane._find_published_names
    subprocess.run(["git", "init", "-q", "--bare", str(second)], check=True)

    def read_then_redirect(*args):
        verdict = reading(*args)
        git(box.wt, "config", f"url.{second}.insteadOf", str(box.bare))
        return verdict

    monkeypatch.setattr(pg.lane, "_find_published_names", read_then_redirect)
    commit(box.wt, "b.txt", "x\n")
    ok, why = push(box)
    assert ref in box.refs() and not git(second, "for-each-ref")
    assert ok, why

def test_a_push_without_the_bare_repository_is_a_failure(box, monkeypatch):
    monkeypatch.setattr(pg.lane, "_git", lambda *a, **k: subprocess.CompletedProcess(a, 1, "", ""))
    done = pg.push_read(box.wt, ["u", "HEAD:refs/heads/b"], timeout=1)
    assert (done.returncode, done.stderr) == (1, "git_common_dir_unresolved")

def test_a_tracking_ref_that_is_not_updated_is_said(box, caplog):
    pg.record_push(box.wt, ["u", f"no-such-commit:refs/heads/{BRANCH}"])
    assert "tracking ref of origin was not updated" in caplog.text

def test_the_remote_main_decides_the_range(box):
    other = box.repo.parent / "other"
    subprocess.run(["git", "clone", "-q", str(box.bare), str(other)], check=True)
    commit(other, "c.txt", f"{NAME}\n"), git(other, "push", "-q", "origin", "main")  # this machine did not fetch it
    commit(box.wt, "b.txt", "x\n")
    assert _enforce(box, box.wt) == (True, None)
    git(box.bare, "update-ref", "-d", "refs/heads/main"), commit(box.wt, "b.txt", "y\n")
    ok, why = _enforce(box, box.wt)
    assert not ok and "publication_range_unknown" in why

def test_a_secret_in_a_path_with_a_name_shows_only_the_kind(box):
    commit(box.wt, f"{NAME}.txt", CANARY)
    ok, why = _enforce(box, box.wt)
    assert not ok and why.endswith(f"{SECRET}: github_token")

@pytest.mark.parametrize("main_known", [True, False])
def test_a_refused_rescue_keeps_the_worktree_also_the_second_time(box, main_known):
    (box.wt / "only-here.txt").write_text(CANARY)
    git(box.repo, "worktree", "lock", str(box.wt))
    if not main_known:
        git(box.bare, "update-ref", "-d", "refs/heads/main"), git(box.repo, "update-ref", "-d", "refs/remotes/origin/main")
    for _ in range(2):
        entry, = wr.release_locked_worktrees(repo_root=box.repo, dry_run=False).entries
        assert (SECRET if main_known else "publication_range_unknown") in entry.error and not entry.removed, entry
        assert (box.wt / "only-here.txt").read_text() == CANARY and box.refs() == ({"main"} if main_known else set())

def test_a_head_that_cannot_be_read_after_the_push_fails_the_rescue(box, monkeypatch):
    run = wr._run
    monkeypatch.setattr(wr, "_run", lambda argv, **kw: subprocess.CompletedProcess(argv, 128, "", "")
                        if argv[-2:] == ["rev-parse", "HEAD"] else run(argv, **kw))
    commit(box.wt, "b.txt", "x\n")
    ok, why = _rescue(box, "unpushed_commits")
    assert not ok and "head_moved_during_push" in why

def test_a_rescue_push_that_times_out_does_not_show_the_command(box, monkeypatch):
    def slow(*_args, **_kwargs):
        raise subprocess.TimeoutExpired(["git", "push", "address"], 1)
    monkeypatch.setattr(wr, "push_read", slow)
    commit(box.wt, "b.txt", "x\n")
    assert _rescue(box, "unpushed_commits") == (False, "git push failed: push_timed_out")

@pytest.mark.parametrize("status_fails", [False, True], ids=["written", "unreadable"])
def test_a_tree_that_changed_during_the_rescue_stays_locked(box, monkeypatch, status_fails):
    reading, run = pg.lane._find_published_names, wr._run

    def read_then_write(*args):
        verdict = reading(*args)
        (box.wt / "after.txt").write_text("after\n")
        return verdict

    if status_fails:
        monkeypatch.setattr(wr, "_run", lambda argv, **kw: subprocess.CompletedProcess(argv, 128, "", "")
                            if "--ignore-submodules=dirty" in argv else run(argv, **kw))
    else:
        monkeypatch.setattr(pg.lane, "_find_published_names", read_then_write)
    (box.wt / "work.txt").write_text("work\n")
    git(box.repo, "worktree", "lock", str(box.wt))
    entry, = wr.release_locked_worktrees(repo_root=box.repo, dry_run=False).entries
    assert entry.error == "changed_during_rescue" and not entry.removed, entry
    assert box.wt.is_dir() and "\nlocked" in git(box.repo, "worktree", "list", "--porcelain")

def test_an_exception_in_the_reading_refuses(box, monkeypatch, caplog):
    def fail(*_args, **_kwargs):
        raise RuntimeError("unreadable-detail")
    monkeypatch.setattr(pg.lane, "find_published_secrets", fail)
    assert pg.push_refusal(box.wt, BRANCH) == ("publication_check_failed", "RuntimeError", None)
    assert "publication_check_failed" in caplog.text and "unreadable-detail" not in caplog.text

def test_an_origin_with_two_push_addresses_refuses_the_push(box):
    second = box.repo.parent / "second.git"
    subprocess.run(["git", "init", "-q", "--bare", str(second)], check=True)
    for url in (box.bare, second):
        git(box.repo, "remote", "set-url", "--add", "--push", "origin", str(url))
    commit(box.wt, "b.txt", "x\n")
    ok, why = _enforce(box, box.wt)
    assert not ok and why.endswith("publication_range_unknown: push_url_unresolved"), why
    assert box.refs() == {"main"} and not git(second, "for-each-ref")
