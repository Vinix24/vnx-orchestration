"""OI-3326: commits the remote main already holds are public, so publication does not scan them again.

The signature block is built from parts at runtime, so this file holds no matching value.
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts" / "lib"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import lane_publication as lp
from test_lane_publication_followups import commit_files, publish
from test_lane_trusted_publication import DID, env, git, ok_pr  # noqa: F401  (fixture)

BEGIN, END = ("-----" + word + " PGP SIGNA" + "TURE-----" for word in ("BEGIN", "END"))
REF = f"dispatch/{DID}"


def signed_main(env, files=None):
    """Put a commit with a ``gpgsig`` header on the remote main; the claim base stays its parent."""
    repo = env["repo"]
    for name, content in (files or {"main.txt": "from main\n"}).items():
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
        git(repo, "add", "-f", name)
    who = "t <t@example.com> 1700000000 +0000"
    raw = (f"tree {git(repo, 'write-tree')}\nparent {env['base']}\nauthor {who}\ncommitter {who}\n"
           f"gpgsig {BEGIN}\n \n abc\n {END}\n\nsquash on main\n")
    head = subprocess.run(["git", "hash-object", "-t", "commit", "-w", "--stdin"], cwd=repo, input=raw,
                          check=True, capture_output=True, text=True).stdout.strip()
    git(repo, "reset", "-q", "--hard", head)
    git(repo, "push", "-q", "origin", f"{head}:refs/heads/main")
    return head


def built_on_signed_main(env, files=None):
    head = signed_main(env)
    git(env["wt"], "reset", "-q", "--hard", head)
    commit_files(env, files or {"work.txt": "clean work\n"})
    return git(env["wt"], "rev-parse", "HEAD")


def scan(env, sha, url=None):
    url = url or str(env["origin"])
    return (lp.check_pushed_range(env["wt"], env["base"], sha, url),
            lp.find_published_secrets(env["wt"], env["base"], sha, "t", "b", REF, url))


def published(env):
    with patch("lane_publication.ensure_pr", side_effect=ok_pr):
        return publish(env)


def test_a_clean_refire_after_main_moved_publishes(env):
    built_on_signed_main(env)
    out = published(env)
    assert out.ok and out.detail == "", out


def test_both_scans_return_no_refusal_for_that_range(env):
    sha = built_on_signed_main(env)
    assert scan(env, sha) == ((None, ""), (None, ""))


def test_a_head_the_remote_main_already_holds_publishes_nothing_secret(env):
    head = signed_main(env)
    assert scan(env, head) == ((None, ""), (None, ""))


def test_a_builder_pem_block_is_still_refused(env):
    sha = built_on_signed_main(env, {"k.txt": f"{BEGIN}\nabc\n{END}\n"})
    assert scan(env, sha)[1] == ("secret_in_publication", "k.txt: pem_block")


@pytest.mark.parametrize("own,expected", [
    (None, (None, "")),
    (f"{BEGIN}\nabc\n{END}\n", ("secret_in_publication", "own.txt: pem_block")),
], ids=["clean", "secret_in_the_merge"])
def test_a_merge_of_main_is_scanned_for_its_own_lines_only(env, own, expected):
    head = signed_main(env)
    git(env["wt"], "merge", "-q", "--no-ff", "--no-commit", head)
    if own:
        (env["wt"] / "own.txt").write_text(own)
        git(env["wt"], "add", "own.txt")
    git(env["wt"], "commit", "-qm", "merge main")
    assert scan(env, git(env["wt"], "rev-parse", "HEAD"))[1] == expected


def assert_refused_range(env, sha, url, why):
    """All three readers refuse a range that cannot be proven, and name the cause."""
    pushed, secrets = scan(env, sha, url)
    assert pushed[0] == "pushed_range_unknown" and why in pushed[1], pushed
    assert secrets[0] == "secret_scan_failed" and why in secrets[1], secrets
    with pytest.raises(lp._ScanRefused, match=why):
        lp._changed_paths(env["wt"], env["base"], sha, url)


def test_an_unreachable_remote_refuses(env):
    assert_refused_range(env, built_on_signed_main(env), str(env["tmp"] / "gone.git"), "ls_remote_failed")


def test_an_option_like_remote_url_refuses(env):
    assert_refused_range(env, built_on_signed_main(env), "--upload-pack=x", "remote_url_unresolved")


def test_a_remote_without_main_refuses(env):
    sha = built_on_signed_main(env)
    empty = env["tmp"] / "empty.git"
    git(env["tmp"], "init", "--bare", "-q", str(empty))
    assert_refused_range(env, sha, str(empty), "ls_remote_no_main")


def test_a_branch_whose_name_only_ends_in_main_is_not_main(env):
    sha = built_on_signed_main(env)
    other = env["tmp"] / "other.git"
    git(env["tmp"], "init", "--bare", "-q", str(other))
    git(env["repo"], "push", "-q", str(other), f"{sha}:refs/x/refs/heads/main")
    assert_refused_range(env, sha, str(other), "ls_remote_no_main")


def test_a_hanging_remote_refuses(env, monkeypatch):
    sha = built_on_signed_main(env)
    monkeypatch.setenv("GIT_SSH_COMMAND", "sleep 2 #")
    monkeypatch.setattr(lp, "LS_REMOTE_TIMEOUT_S", 0.2)
    assert_refused_range(env, sha, "ssh://host.invalid/r.git", "ls_remote_timeout")


def move_remote(env, branch="main"):
    """Move *branch* on the origin from a clone, so the lane's object store does not hold the new commit."""
    clone = env["tmp"] / "clone"
    git(env["tmp"], "clone", "-q", str(env["origin"]), str(clone))
    git(clone, "-c", "user.name=u", "-c", "user.email=u@example.com", "commit", "-q",
        "--allow-empty", "-m", "elsewhere")
    git(clone, "push", "-q", "origin", f"HEAD:{branch}")


def assert_published(env):
    out = published(env)
    assert out.ok and out.detail == "", out


def test_a_main_that_moved_on_is_fetched(env):
    built_on_signed_main(env)
    move_remote(env)
    assert_published(env)


def test_a_remote_with_only_master_is_read_through_head(env):
    git(env["origin"], "branch", "-m", "main", "master")
    git(env["origin"], "symbolic-ref", "HEAD", "refs/heads/master")
    move_remote(env, "master")
    assert_published(env)


def commit_base(env, files):
    """Commit *files* in the worktree, make that commit the dispatch base, and build on it."""
    commit_files(env, files)
    env["base"] = git(env["wt"], "rev-parse", "HEAD")
    commit_files(env, {"later.txt": "clean work\n"})
    return git(env["wt"], "rev-parse", "HEAD")


def nothing_pushed(env):
    return git(env["repo"], "ls-remote", str(env["origin"]), f"refs/heads/{REF}") == ""


def test_a_base_the_remote_does_not_hold_is_read_too(env, monkeypatch):
    monkeypatch.setenv("VNX_PUBLICATION_NAME_CHECK", "refuse")
    monkeypatch.setenv("VNX_PUBLICATION_FORBIDDEN_PATHS", "private/notes/")
    sha = commit_base(env, {"private/notes/k.txt": f"{BEGIN}\nabc\n{END}\n"})
    url = str(env["origin"])
    assert scan(env, sha)[1] == ("secret_in_publication", "private/notes/k.txt: pem_block")
    assert lp._find_published_names(env["wt"], env["base"], sha, "t", "b", REF, url)[0] == \
        "forbidden_path_in_publication"
    assert not published(env).ok and nothing_pushed(env)


def test_no_common_history_refuses_even_clean_commits(env):
    other = env["tmp"] / "other.git"
    git(env["tmp"], "init", "--bare", "-q", "-b", "main", str(other))
    git(env["repo"], "checkout", "-q", "--orphan", "unrelated")
    git(env["repo"], "commit", "-qm", "unrelated")
    git(env["repo"], "push", "-q", str(other), "HEAD:main")
    with patch("lane_publication.ensure_pr", side_effect=ok_pr):
        out = publish(env, remote_url=str(other))
    assert out.reason == "pushed_range_unknown" and out.detail == "no_common_history", out
    assert git(env["repo"], "ls-remote", str(other), f"refs/heads/{REF}") == ""


def test_a_stacked_base_on_another_branch_publishes(env):
    commit_base(env, {"first.txt": "predecessor\n"})
    git(env["wt"], "push", "-q", "origin", f"{env['base']}:refs/heads/predecessor")
    assert_published(env)


def test_a_stacked_base_that_was_squashed_into_main_publishes(env):
    commit_base(env, {"first.txt": "predecessor\n"})
    squash = git(env["wt"], "commit-tree", f"{env['base']}^{{tree}}", "-p", f"{env['base']}^", "-m", "squash")
    git(env["wt"], "push", "-q", "origin", f"{squash}:refs/heads/main")
    assert_published(env)


@pytest.mark.parametrize("failures,ok", [(1, True), (2, False)])
def test_ls_remote_gets_one_more_try(env, monkeypatch, failures, ok):
    real, left = subprocess.run, [failures]

    def run(cmd, *args, **kwargs):
        if "ls-remote" in cmd and "--symref" in cmd and left[0]:
            left[0] -= 1
            return subprocess.CompletedProcess(cmd, 128, "", "")
        return real(cmd, *args, **kwargs)

    monkeypatch.setattr(lp.subprocess, "run", run)
    out = published(env)
    assert out.ok is ok and nothing_pushed(env) is not ok, out
    assert ok or (out.reason == "pushed_range_unknown" and "ls_remote_failed" in out.detail), out


def test_an_ancestor_question_that_fails_refuses(env):
    sha, missing = built_on_signed_main(env), "1" * 40
    reason, detail = lp.find_published_secrets(env["wt"], missing, sha, "t", "b", REF, str(env["origin"]))
    assert (reason, detail) == ("secret_scan_failed", "ancestry_unknown")


def test_a_successful_publication_names_the_fallback(env):
    git(env["origin"], "update-ref", "refs/heads/keep", env["base"])
    git(env["origin"], "update-ref", "-d", "refs/heads/main")
    out = published(env)
    assert out.ok and "published_range_fallback: ls_remote_no_main" in out.detail, out


def test_a_builder_commit_touching_a_lane_path_is_refused(env):
    sha = built_on_signed_main(env, {".vnx/pr/title": "x\n"})
    assert scan(env, sha)[0] == ("pr_metadata_in_commit", "a pushed commit touches .vnx/pr/title")


def test_a_main_commit_touching_a_lane_path_passes(env):
    git(env["wt"], "reset", "-q", "--hard", signed_main(env, {".vnx/pr/title": "from main\n"}))
    commit_files(env, {"work.txt": "clean work\n"})
    assert scan(env, git(env["wt"], "rev-parse", "HEAD"))[0] == (None, "")


@pytest.mark.parametrize("config,why", [
    ('[url "{second}"]\npushInsteadOf = {first}\n', "push_url_differs"),
    ('[remote "{first}"]\npushurl = {second}\n', "push_url_unresolved"),
    ('[url "{second}"]\npushInsteadOf = {first}\n[remote "vnxpub"]\npushurl = {first}\n', "push_url_unresolved"),
])
def test_a_push_that_lands_elsewhere_exempts_nothing(env, monkeypatch, config, why):
    git(env["wt"], "reset", "-q", "--hard", signed_main(env, {"k.txt": f"{BEGIN}\nabc\n{END}\n"}))
    commit_files(env, {"work.txt": "clean work\n"})
    second = env["tmp"] / "second.git"
    git(env["tmp"], "init", "--bare", "-q", str(second))
    (env["tmp"] / ".gitconfig").write_text(config.format(first=env["origin"], second=second))
    monkeypatch.setenv("HOME", str(env["tmp"]))  # the trusted bare drops GIT_CONFIG_GLOBAL
    out = published(env)
    assert out.reason == "pushed_range_unknown" and out.detail == why, out
    assert git(second, "for-each-ref") == ""
