"""SV-3d (OI-3335): one unusable claim file no longer stops discovery, and its worktree stays."""
import json
import os
import subprocess
import sys
import threading
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
for _p in (REPO_ROOT / "scripts", REPO_ROOT / "scripts" / "lib"):
    sys.path.insert(0, str(_p))

import cleanup_reviewed_worktrees as crw
import dispatch_worktree_isolation as dwi
import orphan_sweep as osweep
import worktree_discovery as wd
import worktree_location as wl
import worktree_release

PROJECT = "sv3dproj"
BAD_CONTENTS = {"empty": "", "truncated": '{"worktree_path": "/tm', "not_object": "[1, 2]",
                "relative_path": json.dumps({"worktree_path": "rel/dir"})}


def _git(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True,
                          text=True).stdout.strip()


@pytest.fixture()
def proj(tmp_path, monkeypatch):
    bare = tmp_path / "origin.git"
    _git(tmp_path, "init", "-q", "--bare", "-b", "main", str(bare))
    repo = tmp_path / "repo"
    _git(tmp_path, "clone", "-q", str(bare), str(repo))
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "tester")
    (repo / ".vnx-project-id").write_text(PROJECT + "\n", encoding="utf-8")
    (repo / ".gitignore").write_text(".vnx-data/\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "init")
    _git(repo, "push", "-q", "-u", "origin", "main")
    store = tmp_path / "store"
    (store / "state").mkdir(parents=True)
    for name in ("VNX_BENCH_WORKTREE_ROOT", "VNX_PROJECT_ID", "VNX_WORKTREE_ROOT"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("VNX_DATA_DIR", str(store))
    monkeypatch.setenv("VNX_DATA_DIR_EXPLICIT", "1")
    return {"repo": repo, "store": store, "tmp": tmp_path}


def _claims(proj) -> Path:
    return dwi.claims_dir_for_state_dir(proj["store"] / "state")


def _good_claim(proj, wid, where: Path) -> None:
    dwi._write_claim_atomic(wid, worktree_path=where / f"dispatch-{wid}", project_root=proj["repo"])


def _bad_claim(proj, wid, content) -> Path:
    path = _claims(proj) / f"{wid}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


@pytest.mark.parametrize("case", sorted(BAD_CONTENTS))
def test_one_unusable_claim_keeps_discovery_going(proj, case):
    a, b = proj["tmp"] / "rootA", proj["tmp"] / "rootB"
    _good_claim(proj, "good1", a)
    _good_claim(proj, "good2", b)
    bad = _bad_claim(proj, "bad1", BAD_CONTENTS[case])
    loc = wl.resolve_worktree_location(PROJECT, proj["repo"])
    roots = {r.resolve() for r in loc.discovery_roots}
    assert {a.resolve(), b.resolve()} <= roots
    assert [c.file for c in loc.unusable_claims] == [bad]
    assert loc.unusable_claims[0].safe_id == "bad1" and loc.unusable_claims[0].reason


def test_unlistable_registry_still_refuses(proj):
    (proj["store"] / "state" / "dispatch_worktree_claims").write_text("a file, not a dir", encoding="utf-8")
    with pytest.raises(wl.WorktreeLocationError) as exc:
        wl.resolve_worktree_location(PROJECT, proj["repo"])
    assert exc.value.reason == wl.REASON_UNREADABLE


def test_good_claims_alone_report_nothing_unusable(proj):
    _good_claim(proj, "good1", proj["tmp"] / "rootA")
    assert wl.resolve_worktree_location(PROJECT, proj["repo"]).unusable_claims == ()


def _worktree(proj, wid) -> Path:
    path = proj["repo"] / ".vnx-data" / "worktrees" / f"dispatch-{wid}"
    path.parent.mkdir(parents=True, exist_ok=True)
    _git(proj["repo"], "worktree", "add", "-q", "-b", f"dispatch/{wid}", str(path), "origin/main")
    return path


def test_delete_refusal_keeps_worktree_of_unusable_claim(proj):
    kept, other = _worktree(proj, "bad2"), _worktree(proj, "free2")
    _bad_claim(proj, "bad2", "")
    refusal = wd.delete_refusal(kept, proj["repo"])
    assert refusal.startswith(wd.REASON_UNUSABLE_CLAIM)
    assert wd.delete_refusal(other, proj["repo"]) == ""


@pytest.mark.parametrize("cleaner", ["orphan_sweep", "cleanup_reviewed_worktrees", "worktree_release"])
def test_cleaners_keep_worktree_of_unusable_claim(proj, cleaner):
    wt = _worktree(proj, "bad3")
    _bad_claim(proj, "bad3", '{"worktree_path"')
    if cleaner == "orphan_sweep":
        osweep.sweep(project_id=PROJECT, repo_root=proj["repo"], data_dir=proj["store"])
    elif cleaner == "cleanup_reviewed_worktrees":
        head = _git(proj["repo"], "rev-parse", "HEAD")
        cand = crw.Candidate(path=wt, dispatch_dir_id="bad3", branch="dispatch/bad3", head_sha=head,
                             lock_reason=None, kind="dispatch")
        crw.remove_candidate(proj["repo"], cand, expected_head=head, delete_branch=False, dry_run=False)
    else:
        subprocess.run(["git", "-C", str(proj["repo"]), "worktree", "lock", "--reason", "vnx preserve",
                        str(wt.resolve())], check=True, capture_output=True)
        worktree_release.release_locked_worktrees(repo_root=proj["repo"], dry_run=False)
    assert wt.is_dir()
    assert str(wt.resolve()) in _git(proj["repo"], "worktree", "list", "--porcelain")


def test_doctor_names_the_unusable_claim(proj):
    import vnx_doctor
    bad = _bad_claim(proj, "bad4", "[]")
    (result,) = vnx_doctor.check_unusable_claims({"PROJECT_ROOT": str(proj["repo"])})
    assert result.status == vnx_doctor.WARN and any(str(bad) in d for d in result.details)


def test_doctor_passes_without_unusable_claims(proj):
    import vnx_doctor
    (result,) = vnx_doctor.check_unusable_claims({"PROJECT_ROOT": str(proj["repo"])})
    assert result.status == vnx_doctor.PASS


def test_claim_is_never_visible_partial_and_stays_exclusive(proj, monkeypatch):
    path = _claims(proj) / "w1.json"
    seen, real_link = [], os.link

    def spying_link(src, dst, *a, **k):
        seen.append(json.loads(Path(src).read_text(encoding="utf-8")))  # complete before it is published
        return real_link(src, dst, *a, **k)

    monkeypatch.setattr(os, "link", spying_link)
    dwi._write_claim_atomic("w1", worktree_path=proj["tmp"] / "x", project_root=proj["repo"])
    assert seen and json.loads(path.read_text(encoding="utf-8")) == seen[0]
    assert sorted(p.name for p in path.parent.iterdir()) == ["w1.json"]  # temp file removed
    with pytest.raises(dwi.WorktreeClaimError):
        dwi._write_claim_atomic("w1", worktree_path=proj["tmp"] / "y", project_root=proj["repo"])
    assert sorted(p.name for p in path.parent.iterdir()) == ["w1.json"]


def test_concurrent_claims_have_one_winner(proj):
    wins, errors = [], []

    def go(n):
        try:
            dwi._write_claim_atomic("race", worktree_path=proj["tmp"] / f"w{n}", project_root=proj["repo"])
            wins.append(n)
        except dwi.WorktreeClaimError:
            errors.append(n)

    threads = [threading.Thread(target=go, args=(n,)) for n in range(8)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert len(wins) == 1 and len(errors) == 7
