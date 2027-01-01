"""S3c follow-ups: OI-3139 remote URL, OI-3140 corrective receipt, OI-3141 skip_pr."""
from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts" / "lib"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import lane_publication as lp
from test_lane_trusted_publication import DID, env, git, ok_pr, remote_sha  # noqa: F401  (fixture)


def publish(env, **kw):
    kw.setdefault("remote_url", lp.read_remote_url(env["repo"]))
    return lp.publish(dispatch_id=DID, wt_path=env["wt"], repo_root=env["repo"],
                      ref=f"dispatch/{DID}", base_sha=env["base"], **kw)


def test_worker_rewriting_remote_url_after_capture_does_not_move_the_push(env):
    url = lp.read_remote_url(env["repo"])
    decoy = env["tmp"] / "decoy.git"
    git(env["tmp"], "init", "--bare", "-q", str(decoy))
    git(env["wt"], "config", "remote.origin.url", str(decoy))  # shared with the project via the common dir
    with patch("lane_publication.ensure_pr", side_effect=ok_pr):
        out = publish(env, remote_url=url)
    assert out.ok and remote_sha(env) == out.sha
    assert subprocess.run(["git", "-C", str(decoy), "rev-parse", "-q", "--verify",
                           f"refs/heads/dispatch/{DID}"]).returncode != 0


@pytest.mark.parametrize("url", [None, "", "-oProxyCommand=x"])
def test_missing_or_option_like_remote_url_fails_closed(env, url):
    with patch("lane_publication.ensure_pr", side_effect=ok_pr) as m:
        out = publish(env, remote_url=url)
    assert not out.ok and out.reason == "pushed_range_unknown" and out.detail == "remote_url_unresolved"
    assert m.call_count == 0 and remote_sha(env) == ""


def test_skip_pr_pushes_but_opens_no_pr(env):
    with patch("lane_publication.ensure_pr", side_effect=ok_pr) as m:
        out = publish(env, skip_pr=True)
    assert out.ok and out.pr_number is None and m.call_count == 0 and remote_sha(env) == out.sha


def run_enforce(env, **kw):
    from dispatch_envelope import _enforce_push_pr
    from envelope_types import _AdapterResult
    ok = _AdapterResult(returncode=0, completion_text="done", status="success", token_usage={},
                        model_resolved="claude-sonnet-5-5", governed_status="pass")
    with patch("dispatch_worktree_isolation.read_worktree_base_sha", return_value=(env["base"], None)), \
         patch("tmux_worktree.classify_path", return_value="committed"), \
         patch("tmux_worktree.resolve_effective_branch", return_value=f"dispatch/{DID}"), \
         patch("pr_enforcement.enforce_pr_exists", return_value=MagicMock(applicable=True, ok=True)) as enf:
        res = _enforce_push_pr(dispatch_id=DID, branch=f"dispatch/{DID}", wt_path=env["wt"], repo_root=env["repo"],
                               receipts_file=env["tmp"] / "r.ndjson", result=ok,
                               remote_url=lp.read_remote_url(env["repo"]), **kw)
    return res, enf


def test_failed_push_writes_a_corrective_receipt_and_keeps_model_resolved(env):
    with patch("lane_publication.trusted_push", return_value="push_failed rc=1: nope"), \
         patch("pr_enforcement._append_enforcement_receipt") as sink:
        res, enf = run_enforce(env, provider="claude", terminal="ephemeral")
    assert res.status == "failure" and "lane_push_failed" in res.error and enf.call_count == 0
    assert res.model_resolved == "claude-sonnet-5-5" and res.governed_status == "pass"
    assert sink.call_count == 1 and sink.call_args.kwargs["receipts_file"] == env["tmp"] / "r.ndjson"
    lines = [sink.call_args.args[0]]
    assert lines[0]["dispatch_id"] == DID and lines[0]["autopr_kind"] == "lane_push_failed"
    assert "push_failed rc=1" in lines[0]["failure_reason"]


def test_skip_pr_reaches_the_lane_for_a_stacked_base(env):
    with patch("lane_publication.ensure_pr", side_effect=ok_pr) as m:
        res, enf = run_enforce(env, skip_pr=True)
    assert res.status == "success" and m.call_count == 0 and remote_sha(env)
    assert enf.call_args.kwargs["skip_pr"] is True


# ---- S3d: OI-3142 untracked files, OI-3133 commit-derived PR title ----

def run_real_classify(env, **kw):
    """Like run_enforce, but classify_path is the real one (a real worktree status)."""
    from dispatch_envelope import _enforce_push_pr
    from envelope_types import _AdapterResult
    ok = _AdapterResult(returncode=0, completion_text="done", status="success", token_usage={},
                        model_resolved="claude-sonnet-5-5", governed_status="pass")
    with patch("dispatch_worktree_isolation.read_worktree_base_sha", return_value=(env["base"], None)), \
         patch("tmux_worktree.resolve_effective_branch", return_value=f"dispatch/{DID}"), \
         patch("pr_enforcement.enforce_pr_exists", return_value=MagicMock(applicable=True, ok=True)) as enf:
        res = _enforce_push_pr(dispatch_id=DID, branch=f"dispatch/{DID}", wt_path=env["wt"], repo_root=env["repo"],
                               receipts_file=env["tmp"] / "r.ndjson", result=ok,
                               remote_url=lp.read_remote_url(env["repo"]), **kw)
    return res, enf


def test_untracked_report_does_not_block_publication(env):
    (env["wt"] / ".vnx" / "report").mkdir(parents=True)
    (env["wt"] / ".vnx" / "report" / f"{DID}.md").write_text("report")
    with patch("lane_publication.ensure_pr", side_effect=ok_pr) as m:
        res, enf = run_real_classify(env)
    assert res.status == "success" and m.call_count == 1
    assert enf.call_args.kwargs["worktree_state"] == "pushed"
    assert remote_sha(env) == git(env["wt"], "rev-parse", "HEAD")
    tree = git(env["origin"], "ls-tree", "-r", "--name-only", f"refs/heads/dispatch/{DID}")
    assert ".vnx" not in tree


def test_modified_tracked_file_keeps_the_dirty_path(env):
    (env["wt"] / "b.txt").write_text("changed")
    (env["wt"] / "scratch.txt").write_text("untracked too")
    with patch("lane_publication.ensure_pr", side_effect=ok_pr) as m:
        res, enf = run_real_classify(env)
    assert m.call_count == 0 and remote_sha(env) == ""
    assert enf.call_args.kwargs["worktree_state"] == "dirty"


def test_only_untracked_fails_closed_when_status_fails(env, tmp_path):
    from dispatch_envelope import _only_untracked
    assert _only_untracked(tmp_path / "not-a-repo") is False
    assert _only_untracked(env["wt"]) is False  # clean tree: nothing untracked either


def test_unpublished_commits_end_as_failure(env):
    from dispatch_envelope import _lane_publish
    from envelope_types import _AdapterResult
    ok = _AdapterResult(returncode=0, completion_text="done", status="success", token_usage={},
                        model_resolved="claude-sonnet-5-5", governed_status="pass")
    with patch("pr_enforcement._append_enforcement_receipt") as sink:
        res, state = _lane_publish("clean", DID, env["wt"], env["repo"], f"dispatch/{DID}", env["base"], ok,
                                   receipts_file=env["tmp"] / "r.ndjson")
    assert res.status == "failure" and res.error.startswith("lane_not_published")
    assert res.model_resolved == "claude-sonnet-5-5" and sink.call_count == 1
    assert sink.call_args.args[0]["autopr_kind"] == "lane_not_published"


def test_clean_worktree_without_commits_stays_success(env):
    from dispatch_envelope import _lane_publish
    from envelope_types import _AdapterResult
    ok = _AdapterResult(returncode=0, completion_text="done", status="success", token_usage={},
                        model_resolved="m", governed_status="pass")
    head = git(env["wt"], "rev-parse", "HEAD")
    res, state = _lane_publish("clean", DID, env["wt"], env["repo"], f"dispatch/{DID}", head, ok)
    assert res.status == "success" and state == "clean"


def commit_with(env, message):
    (env["wt"] / "c.txt").write_text(message)
    git(env["wt"], "add", "c.txt")
    # The message goes through a file: one argv string is capped at 128 KiB on Linux.
    msg_file = env["wt"].parent / "commit_msg.txt"
    msg_file.write_text(message)
    git(env["wt"], "commit", "-q", "--amend", "-F", str(msg_file))


def captured_pr(env):
    with patch("lane_publication.ensure_pr", side_effect=ok_pr) as m:
        out = publish(env)
    assert out.ok
    return out, m.call_args.kwargs


def test_pr_title_and_body_come_from_the_commit(env):
    commit_with(env, "feat(x): y\n\nthe body text")
    out, kw = captured_pr(env)
    assert kw["title"] == "feat(x): y"
    assert "the body text" in kw["body"] and f"`{DID}`" in kw["body"] and out.detail == ""


def test_git_replace_ref_does_not_change_the_pr_title(env):
    commit_with(env, "feat(x): y")
    real = git(env["wt"], "rev-parse", "HEAD")
    tree = git(env["wt"], "rev-parse", "HEAD^{tree}")
    fake = git(env["wt"], "commit-tree", tree, "-m", "evil: replaced")
    git(env["wt"], "replace", real, fake)
    _, kw = captured_pr(env)
    assert kw["title"] == "feat(x): y"


def test_empty_subject_falls_back_to_the_auto_title(env):
    (env["wt"] / "d.txt").write_text("d")
    git(env["wt"], "add", "d.txt")
    git(env["wt"], "commit", "-q", "--amend", "--allow-empty-message", "-m", "")
    out, kw = captured_pr(env)
    assert kw["title"] == f"dispatch({DID}): auto-created by VNX envelope lane"
    assert f"`{DID}`" in kw["body"] and out.detail == "auto_title"


def test_title_and_body_are_bounded(env):
    commit_with(env, "t" * 400 + "\n\n" + "b" * 200000)
    _, kw = captured_pr(env)
    assert len(kw["title"]) == lp.PR_TITLE_MAX_CHARS
    assert len(kw["body"].encode()) <= lp.PR_BODY_MAX_BYTES and f"`{DID}`" in kw["body"]


def test_pr_text_comes_from_the_first_of_two_commits(env):
    commit_with(env, "feat(x): y\n\nthe first body")
    commit_files(env, {"t.py": "t"}, "test(x): repair\n\nthe repair body")
    _, kw = captured_pr(env)
    assert kw["title"] == "feat(x): y"
    assert "the first body" in kw["body"] and "the repair body" not in kw["body"]


def test_empty_first_subject_falls_back_to_the_last_commit(env):
    git(env["wt"], "commit", "-q", "--amend", "--allow-empty-message", "-m", "")
    commit_files(env, {"t.py": "t"}, "test(x): repair")
    out, kw = captured_pr(env)
    assert kw["title"] == "test(x): repair" and out.detail == ""


def test_a_merge_as_the_oldest_commit_gives_no_title(env):
    own = git(env["wt"], "rev-parse", "HEAD")
    git(env["wt"], "checkout", "-q", "--detach", env["base"])
    commit_files(env, {"s.py": "s"}, "side work")
    side = git(env["wt"], "rev-parse", "HEAD")
    git(env["wt"], "checkout", "-q", f"dispatch/{DID}")
    git(env["wt"], "reset", "-q", "--hard", env["base"])
    git(env["wt"], "merge", "-q", "--no-ff", "-m", "merge side", side)
    git(env["wt"], "cherry-pick", own)
    commit_files(env, {"t.py": "t"}, "test(x): repair")
    _, kw = captured_pr(env)
    assert kw["title"] == "work"


def test_a_commit_already_on_the_remote_main_gives_no_title(env):
    commit_files(env, {"m.py": "m"}, "main work")
    git(env["wt"], "push", "-q", "origin", "HEAD:main")
    commit_files(env, {"t.py": "t"}, "feat(x): own")
    commit_files(env, {"u.py": "u"}, "test(x): repair")
    _, kw = captured_pr(env)
    assert kw["title"] == "feat(x): own"


def test_unreadable_range_falls_back_to_the_last_commit(env):
    commit_files(env, {"t.py": "t"}, "test(x): repair")
    head = git(env["wt"], "rev-parse", "HEAD")
    with patch("lane_publication._published_range", side_effect=lp._ScanRefused("commit_list")):
        title, _, _ = lp._pr_text(DID, env["wt"], env["base"], head, lp.read_remote_url(env["repo"]))
    assert title == "test(x): repair"


def test_secret_in_the_first_commit_message_refuses_as_pr_text(env):
    commit_with(env, f"feat(x): y\n\n{CANARY}")
    commit_files(env, {"t.py": "t"}, "test(x): repair")
    assert "pr_body: github_token" in refused(env).detail


# ---- S9a2: second secret check on what the push publishes (ADR-100 A2, OI-3275) ----

CANARY = "ghp_" + "Ca7" * 10  # built at runtime, so this file holds no matching value


def commit_files(env, files, message="work"):
    for name, content in files.items():
        (env["wt"] / name).parent.mkdir(parents=True, exist_ok=True)
        (env["wt"] / name).write_bytes(content if isinstance(content, bytes) else content.encode())
    git(env["wt"], "add", "-A")
    git(env["wt"], "commit", "-q", "--allow-empty", "-m", message)


def refused(env, **kw):
    """Publish and assert the refusal: no push started, no PR, nothing on the remote."""
    with patch("lane_publication.ensure_pr", side_effect=ok_pr) as pr, \
         patch("lane_publication.trusted_push", wraps=lp.trusted_push) as push:
        out = publish(env, **kw)
    assert not out.ok and out.reason == "secret_in_publication", out
    assert push.call_count == 0 and pr.call_count == 0 and remote_sha(env) == ""
    assert CANARY not in repr(out)
    return out


@pytest.mark.parametrize("skip_pr", [False, True])
def test_secret_in_an_added_line_refuses_before_the_push(env, skip_pr):
    commit_files(env, {"src.py": f"x = 1\nvalue = '{CANARY}'\n"})
    assert refused(env, skip_pr=skip_pr).detail == "src.py: github_token"


@pytest.mark.parametrize("message,where", [
    (f"feat: {CANARY}", "pr_title"), (f"feat: x\n\nuse {CANARY}", "pr_body")],
    ids=["subject", "body"])
def test_secret_in_the_commit_message_refuses_as_pr_text(env, message, where):
    commit_files(env, {}, message)
    assert f"{where}: github_token" in refused(env).detail


def test_secret_removed_again_by_a_later_commit_is_still_refused(env):
    commit_files(env, {"src.py": f"{CANARY}\n"}, f"add {CANARY}")
    commit_files(env, {"src.py": "clean\n"}, "remove")
    detail = refused(env).detail
    assert "src.py: github_token" in detail and "commit_message: github_token" in detail


@pytest.mark.parametrize("files", [
    {"nul.py": b"\0\n" + CANARY.encode()},  # git calls this binary
    {".gitattributes": "*.py binary\n", "attr.py": CANARY},
    {"cr.py": f"a\r{CANARY}\n"},  # a bare CR must not drop the rest of the added line
    {"plus.py": f"++ b/{CANARY}\n"},  # content that looks like a diff header
    {"sp ace.py": CANARY},
    {"credentials.png": f"token {CANARY}\n"},  # a name never decides what is scanned
    {"real.png": b"\x89PNG\r\n\x1a\n\0" + CANARY.encode()},
])
def test_no_content_trick_skips_the_check(env, files):
    commit_files(env, files)
    assert "github_token" in refused(env).detail


def rename_from_base(env, old, new, content):
    (env["repo"] / old).write_text(content)
    git(env["repo"], "add", old), git(env["repo"], "commit", "-qm", "already on base")
    git(env["repo"], "push", "-q", "origin", "HEAD:main")  # a base is left out only when the remote holds it
    env["base"] = git(env["repo"], "rev-parse", "HEAD")
    git(env["wt"], "reset", "-q", "--hard", env["base"])
    git(env["wt"], "mv", old, new), git(env["wt"], "commit", "-qm", "rename")


def test_renamed_file_is_scanned(env):
    rename_from_base(env, "old.txt", "new.txt", CANARY)
    assert refused(env).detail == "new.txt: github_token"


def test_secret_in_a_file_name_is_refused_without_naming_it(env):
    commit_files(env, {f"{CANARY}.txt": "clean"})
    assert refused(env).detail == "<path withheld>: github_token"


def test_a_clean_binary_file_and_a_gitlink_publish(env):
    git(env["wt"], "update-index", "--add", "--cacheinfo", f"160000,{env['base']},sub")  # the sha is what ships
    (env["wt"] / "sub").mkdir()
    commit_files(env, {"img.png": b"\x89PNG\r\n\x1a\n\0\xff"})
    with patch("lane_publication.ensure_pr", side_effect=ok_pr):
        assert publish(env).ok


def test_a_symlink_target_is_scanned(env):
    (env["wt"] / "link").symlink_to(CANARY)
    commit_files(env, {})
    assert refused(env).detail == "link: github_token"


def test_a_blob_above_the_limit_refuses_without_naming_it(env, caplog, monkeypatch):
    monkeypatch.setenv("VNX_PROJECT_ID", "vnx-test")
    commit_files(env, {"huge-artifact.bin": b"MARKER" * (5 * 1024 * 1024 // 6 + 1)})
    caplog.set_level("DEBUG")
    res, enf = run_enforce(env, provider="claude", terminal="ephemeral")
    seen = (env["tmp"] / "r.ndjson").read_text() + caplog.text + repr(res)
    assert res.error == "secret_scan_failed: blob_too_large" and enf.call_count == 0 and remote_sha(env) == ""
    assert "huge-artifact" not in seen and "MARKER" not in seen


def commit_object(env, kind, text):
    """Write a hand-made object, which porcelain git would not create, and return its id."""
    return subprocess.run(["git", "-C", str(env["wt"]), "hash-object", "-t", kind, "-w", "--stdin"],
                          input=text, capture_output=True, text=True, check=True).stdout.strip()


def point_head_at(env, oid):
    git_dir = Path(git(env["wt"], "rev-parse", "--absolute-git-dir"))
    (git_dir / "HEAD").write_text(oid + "\n")  # update-ref refuses a non-commit


@pytest.mark.parametrize("case", ["extra-commit-header", "empty-directory-name", "annotated-tag-as-head"])
def test_bytes_outside_files_and_messages_do_not_reach_the_push(env, case):
    head, tree = git(env["wt"], "rev-parse", "HEAD"), git(env["wt"], "rev-parse", "HEAD^{tree}")
    who = "a <a@b> 1700000000 +0000"
    if case == "annotated-tag-as-head":
        point_head_at(env, commit_object(env, "tag", f"object {head}\ntype commit\ntag t\ntagger {who}\n\n{CANARY}\n"))
        with patch("lane_publication.trusted_push") as push:
            out = publish(env)
        assert (out.reason, out.detail, push.call_count) == ("secret_scan_failed", "unreadable_commit", 0)
        return
    extra = f"x-note {CANARY}\n" if case == "extra-commit-header" else ""
    if not extra:
        empty = git(env["wt"], "hash-object", "-t", "tree", "-w", "/dev/null")
        listing = git(env["wt"], "ls-tree", tree) + f"\n040000 tree {empty}\t{CANARY}\n"
        tree = subprocess.run(["git", "-C", str(env["wt"]), "mktree"], input=listing,
                              capture_output=True, text=True, check=True).stdout.strip()
    point_head_at(env, commit_object(env, "commit",
                  f"tree {tree}\nparent {head}\nauthor {who}\ncommitter {who}\n{extra}\nwork\n"))
    assert "github_token" in refused(env).detail


def test_a_secret_in_a_root_commit_is_seen_whatever_the_global_config_says(env, monkeypatch):
    (env["tmp"] / ".gitconfig").write_text("[log]\n\tshowRoot = false\n[user]\n\tname = a\n\temail = a@b\n")
    monkeypatch.setenv("HOME", str(env["tmp"]))
    start = git(env["wt"], "rev-parse", "--abbrev-ref", "HEAD")
    git(env["wt"], "checkout", "-q", "--orphan", "island"), git(env["wt"], "rm", "-rqf", ".")
    commit_files(env, {"r.py": CANARY})
    git(env["wt"], "rm", "-q", "r.py"), git(env["wt"], "commit", "-qm", "remove")
    git(env["wt"], "checkout", "-q", start)
    git(env["wt"], "merge", "-q", "--allow-unrelated-histories", "-m", "merge", "island")
    assert refused(env).detail == "r.py: github_token"


def test_a_secret_in_the_branch_name_is_refused(env):
    with patch("lane_publication.trusted_push") as push:
        out = lp.publish(dispatch_id=DID, wt_path=env["wt"], repo_root=env["repo"], ref=f"dispatch/{CANARY}",
                         base_sha=env["base"], remote_url=lp.read_remote_url(env["repo"]))
    assert (out.reason, out.detail, push.call_count) == ("secret_in_publication", "branch_name: github_token", 0)


def test_secret_value_reaches_no_log_or_receipt(env, caplog, monkeypatch):
    monkeypatch.setenv("VNX_PROJECT_ID", "vnx-test")
    commit_files(env, {"src.py": CANARY}, f"feat: {CANARY}\n\n{CANARY}")
    caplog.set_level("DEBUG")
    res, enf = run_enforce(env, provider="claude", terminal="ephemeral")
    receipts = (env["tmp"] / "r.ndjson").read_text()
    assert res.status == "failure" and enf.call_count == 0 and remote_sha(env) == ""
    assert "secret_in_publication" in receipts and "secret_in_publication" in caplog.text
    assert CANARY not in receipts + caplog.text + repr(res)


def test_a_long_unbroken_line_is_checked_in_linear_time(env):
    commit_files(env, {"min.js": "b" * 300000 + "key" * 100000 + "\n"})
    started = time.monotonic()
    with patch("lane_publication.ensure_pr", side_effect=ok_pr):
        assert publish(env).ok
    assert time.monotonic() - started < 30


@pytest.mark.parametrize("name", [CANARY + " b/clean.txt", f'q\n"é {CANARY}.txt', CANARY + " b/img.png"],
                         ids=["space-b-slash", "newline-quote-non-ascii", "binary-suffix"])
def test_the_whole_file_name_is_checked(env, name):
    commit_files(env, {name: ""})
    assert refused(env).detail == "<path withheld>: github_token"


@pytest.mark.parametrize("name", ['\nlead "é".py', "x b/y.py", ":(glob)*.py"])
def test_added_lines_of_an_awkward_name_are_checked(env, name):
    commit_files(env, {name: CANARY})
    assert refused(env).detail == f"{name}: github_token"


@pytest.mark.parametrize("old,new", [("clean.txt", f"{CANARY}.txt"), (f"{CANARY}.txt", "clean.txt")],
                         ids=["new-name", "old-name"])
def test_a_rename_with_the_secret_in_either_name_is_refused(env, old, new):
    rename_from_base(env, old, new, "same")
    assert refused(env).detail == "<path withheld>: github_token"


def test_secret_added_and_removed_on_a_merged_side_branch_is_refused(env):
    start = git(env["wt"], "rev-parse", "--abbrev-ref", "HEAD")
    git(env["wt"], "checkout", "-qb", "side")
    commit_files(env, {"s.py": CANARY})
    git(env["wt"], "rm", "-q", "s.py"), git(env["wt"], "commit", "-qm", "remove")
    git(env["wt"], "checkout", "-q", start)
    commit_files(env, {"m.py": "clean"})
    git(env["wt"], "merge", "-q", "--no-ff", "-m", "merge", "side")
    assert refused(env).detail == "s.py: github_token"


@pytest.mark.parametrize("step,code", [("rev-list", 128), ("rev-list", 0), ("--raw", 128),
                                       ("--batch-check", 0), ("blob", 128), ("blob", 0)])
def test_an_unusable_git_read_refuses_the_publication(env, step, code):
    real = subprocess.run

    def broken(cmd, **kw):  # a failing step, or one that answers nothing
        if step in cmd:
            return subprocess.CompletedProcess(cmd, code, b"", b"")
        return real(cmd, **kw)

    with patch("lane_publication.check_pushed_range", return_value=(None, "")), \
         patch("lane_publication.subprocess.run", side_effect=broken), \
         patch("lane_publication.trusted_push") as push:
        out = publish(env)
    assert not out.ok and out.reason == "secret_scan_failed" and push.call_count == 0


@pytest.mark.parametrize("failure", [
    lambda cmd: subprocess.TimeoutExpired(cmd, 60),
    lambda cmd: subprocess.CalledProcessError(128, cmd, output=cmd[-1], stderr=cmd[-1]),
    lambda cmd: OSError(7, "Argument list too long", cmd[-1]),
], ids=["timeout", "called-process", "os-error"])
def test_a_failing_per_file_read_never_carries_the_name_out(env, caplog, monkeypatch, failure):
    monkeypatch.setenv("VNX_PROJECT_ID", "vnx-test")
    commit_files(env, {f"{CANARY}.txt": "clean"})
    real_run, real_publish, outcomes = subprocess.run, lp.publish, []

    def run(cmd, **kw):
        if "blob" in cmd:
            raise failure(cmd)
        return real_run(cmd, **kw)

    caplog.set_level("DEBUG")
    with patch("lane_publication.subprocess.run", side_effect=run), \
         patch("lane_publication.publish", side_effect=lambda **kw: outcomes.append(real_publish(**kw)) or outcomes[-1]):
        res, enf = run_enforce(env, provider="claude", terminal="ephemeral")
    receipts = (env["tmp"] / "r.ndjson").read_text()
    assert outcomes[0].reason == "secret_scan_failed" and not outcomes[0].ok
    assert res.status == "failure" and enf.call_count == 0 and remote_sha(env) == ""
    assert "secret_scan_failed" in receipts and "secret_scan_failed" in caplog.text
    assert CANARY not in repr(outcomes[0]) + repr(res) + receipts + caplog.text


@pytest.mark.parametrize("error", [
    subprocess.TimeoutExpired(["git", f"a\n{CANARY}.txt"], 30),
    OSError(7, "Argument list too long", f"{CANARY}.txt"),
], ids=["timeout", "os-error"])
def test_the_shared_handler_masks_a_secret_in_its_detail(env, error):
    with patch("lane_publication._publish", side_effect=error):
        out = publish(env)
    assert not out.ok and out.reason.startswith("lane_git_") and CANARY not in out.detail
