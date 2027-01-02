"""Every push and text of VNX to GitHub is read for secrets and private names first (ADR-100 A2). Every name is invented."""
import json, re, shutil, subprocess, sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts" / "lib"))

import chain_origin_anchor as coa
import forge_check_run as fcr
import gate_recorder
import gate_request_handler as grh
import gh_pr_ensure as ghe
import pr_enforcement as pe
import publication_guard as pg
import review_cap_aftermath as rca
import review_cap_verdicts as rcv
import worktree_release as wr

NAME, CANARY, BRANCH, SEAL = "Acme Example", "ghp_" + "Ca7" * 10, "dispatch/dlv-1", "chain-origin-seal/t/epoch-1"
FOUND, SECRET, REAL_RUN = "private_name_in_publication", "secret_in_publication", subprocess.run

def git(cwd, *args):
    return REAL_RUN(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True).stdout.strip()

def commit(cwd, name, text, message="work"):
    (Path(cwd) / name).write_text(text)
    git(cwd, "add", "-A"), git(cwd, "commit", "-qm", message)

@pytest.fixture
def box(tmp_path, monkeypatch):
    home, bare, repo = tmp_path / "home", tmp_path / "origin.git", tmp_path / "repo"
    names = home / ".config/vnx/private-names.txt"
    names.parent.mkdir(parents=True), names.write_text(f"{NAME}\n")
    for key, value in {"HOME": home, "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1", fcr.TEST_POST_OPT_IN_ENV: "1",
                       **{f"GIT_{who}_{what}": "t@example.com" for who in ("AUTHOR", "COMMITTER") for what in ("NAME", "EMAIL")}}.items():
        monkeypatch.setenv(key, str(value))
    for key in ("VNX_PRIVATE_NAMES_FILE", "VNX_PUBLICATION_NAME_CHECK", "VNX_DISPATCH_ID"):
        monkeypatch.delenv(key, raising=False)
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(bare)], check=True)
    subprocess.run(["git", "clone", "-q", str(bare), str(repo)], check=True, capture_output=True)
    git(repo, "checkout", "-qB", "main"), commit(repo, "a.txt", "a\n"), git(repo, "push", "-q", "-u", "origin", "main")
    wt = repo / ".vnx-data" / "worktrees" / "wt"
    git(repo, "worktree", "add", "-q", "-b", BRANCH, str(wt), "origin/main")
    said = SimpleNamespace(bare=bare, repo=repo, wt=wt, names=names, calls=[], private="false")

    def run(cmd, *args, **kw):
        if cmd[0] != "gh":
            return REAL_RUN(cmd, *args, **kw)
        said.calls.append(cmd)
        out = {"-i": "HTTP/2 200\n\n[]", "--hostname": f'{{"private": {said.private}}}'}.get(cmd[2], "https://github.com/acme/tool/pull/7")
        return subprocess.CompletedProcess(cmd, 0, out, "")

    def api(method, url, *, headers, payload=None, **_kw):
        said.calls.append([method, payload])
        return 200, '{"id": 1}'
    monkeypatch.setattr(subprocess, "run", run), monkeypatch.setattr(fcr, "_api_request", api)
    monkeypatch.setattr(shutil, "which", lambda name, *a, **k: name), monkeypatch.delenv("GH_REPO", raising=False)
    monkeypatch.setattr(fcr, "_installation_token_with_freshness", lambda **_kw: ("t", True))
    said.asked = lambda: sum("--hostname" in call for call in said.calls)
    said.on_github = lambda: (git(repo, "remote", "set-url", "origin", "https://github.com/acme/tool.git"), monkeypatch.chdir(repo))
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

def test_a_rescue_push_that_fails_keeps_the_locked_worktree(box, monkeypatch):
    monkeypatch.setattr(wr, "push_read", lambda *a, **k: subprocess.CompletedProcess([], 1, "", "rejected"))
    (box.wt / "work.txt").write_text("work\n")
    git(box.repo, "worktree", "lock", str(box.wt))
    entry, = wr.release_locked_worktrees(repo_root=box.repo, dry_run=False).entries
    assert "rejected" in entry.error and not entry.removed, entry
    assert (box.wt / "work.txt").read_text() == "work\n" and "\nlocked" in git(box.repo, "worktree", "list", "--porcelain")

def test_a_seal_push_that_times_out_does_not_show_the_command(box, monkeypatch):
    def slow(*_args, **_kwargs):
        raise subprocess.TimeoutExpired(["git", "push", "address"], 1)
    monkeypatch.setattr(coa, "push_read", slow)
    git(box.wt, "branch", SEAL)
    with pytest.raises(RuntimeError, match="push_timed_out$") as caught:
        coa._push_seal_branch(box.wt, SEAL)
    assert "address" not in str(caught.value)

@pytest.mark.parametrize("status_fails", [False, True], ids=["written", "unreadable"])
def test_a_tree_that_changed_during_the_rescue_stays_locked(box, monkeypatch, status_fails):
    reading, run = pg.lane._find_published_names, wr._run

    def read_then_write(*args):
        verdict = reading(*args)
        (box.wt / "after.txt").write_text("after\n")
        return verdict

    if status_fails:
        monkeypatch.setattr(wr, "_run", lambda argv, **kw: subprocess.CompletedProcess(argv, 128, "", "")
                            if "--untracked-files=normal" in argv else run(argv, **kw))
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
    monkeypatch.setattr(pg.lane, "find_published_secrets", fail), monkeypatch.setattr(pg.lane, "_hit_names", fail)
    assert pg.push_refusal(box.wt, BRANCH) == ("publication_check_failed", "RuntimeError", None)
    assert pg.text_refusal((("pr_comment", "fine"),), str) == ("publication_check_failed", "RuntimeError")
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

@pytest.mark.parametrize("title, body, reason", [(f"fix {NAME}", "b", FOUND), ("fix", f"for {NAME}", FOUND), ("fix", CANARY, SECRET)])
def test_no_pull_request_with_a_refused_text(box, title, body, reason):
    box.on_github()
    assert ghe.ensure_pr(BRANCH, box.repo, title=title, body=body) == {"pr_number": None, "created": False, "reason": reason}
    assert not [call for call in box.calls if "create" in call]
    assert ghe.ensure_pr(BRANCH, box.repo, title="fix", body="b")["pr_number"] == 7

def test_no_pull_request_for_a_refused_branch_name(box):
    box.on_github()
    assert ghe.ensure_pr(f"fix/{NAME}", box.repo, title="fix", body="b")["reason"] == FOUND
    assert not [call for call in box.calls if "create" in call]

def test_a_refused_title_with_a_clean_summary_is_not_sent(box):
    box.on_github()
    fcr.patch_check_run(1, "success", NAME, "fine", name="vnx-gate/x", project_root=box.repo)
    sent, = [json.loads(call[1])["output"] for call in box.calls if call[0] == "PATCH"]
    assert sent["title"] == "VNX check" and NAME not in str(box.calls)

def test_a_pull_request_is_closed_without_a_refused_comment(box, caplog):
    closed, why = gate_recorder.close_pr(7, f"back for {NAME}", repo="acme/tool")
    assert closed and FOUND in why and FOUND in caplog.text and NAME not in f"{why}{caplog.text}{box.calls}"
    assert box.calls[-1] == ["gh", "pr", "close", "7", "--repo", "acme/tool"]
    assert gate_recorder.close_pr(7, "back", repo="acme/tool") == (True, "") and box.calls[-1][-2:] == ["--comment", "back"]

def test_a_withheld_close_comment_is_not_booked_as_posted(box, monkeypatch):
    monkeypatch.setattr(gate_recorder, "get_pr_comment_bodies", lambda *a, **k: [])
    monkeypatch.setattr(rca, "close_comment", lambda *a: f"back for {NAME}")
    assert rca._close(SimpleNamespace(pr_number=7, verdict_id="v"), None, "acme/tool").fields["comment"] == "withheld"

def test_the_marker_of_a_review_cap_verdict_is_posted(box):
    comment = f"closed\n<!-- vnx-review-cap-verdict: {rcv.verdict_id_for(7, 'a' * 40)} -->"
    assert gate_recorder.close_pr(7, comment, repo="acme/tool") == (True, "") and box.calls[-1][-2:] == ["--comment", comment]

def test_a_refused_review_comment_blocks_the_gate(box, monkeypatch):
    box.on_github()
    handler, payload = grh.GateRequestHandlerMixin, {}
    assert handler._trigger_github_comment(None, 7, f"@claude {NAME}")[:2] == (grh.STATE_BLOCKED, FOUND)
    monkeypatch.setenv("VNX_CLAUDE_GITHUB_REVIEW_TRIGGER", "1"), monkeypatch.setenv("VNX_CLAUDE_GITHUB_REVIEW_COMMENT", f"@claude {NAME}")
    handler._apply_claude_github_configured_state(None, payload, 7)
    assert (payload["status"], payload["reason"]) == ("blocked", FOUND) and NAME not in f"{payload}{box.calls}"
    assert not [call for call in box.calls if "comment" in call]
    box.private = "true"  # of origin; with GH_REPO set, gh posts somewhere else
    ELSEWHERE["GH_REPO"](box, monkeypatch)
    assert handler._trigger_github_comment(None, 7, f"@claude {NAME}")[:2] == (grh.STATE_BLOCKED, FOUND)

@pytest.mark.parametrize("conclusion", ["success", "failure"])
def test_a_check_keeps_its_conclusion_and_loses_only_its_text(box, conclusion):
    box.on_github()
    for text in ("fine", NAME, CANARY):
        fcr.publish_check_run("a1", "vnx-gate/x", conclusion, text, project_root=box.repo)
        fcr.patch_check_run(1, conclusion, text, text, name="vnx-gate/x", project_root=box.repo)
    sent = [json.loads(call[1]) for call in box.calls if call[0] in ("POST", "PATCH")]
    assert [run["output"]["title"] for run in sent[2:]] == ["VNX check"] * 4
    assert [run["conclusion"] for run in sent] == [conclusion] * 6 and NAME not in str(box.calls) and CANARY not in str(box.calls)
    assert [run["output"]["summary"] for run in sent] == ["fine"] * 2 + [
        f"The summary is withheld: {reason}." for reason in (FOUND, FOUND, SECRET, SECRET)]

@pytest.mark.parametrize("case, asked, posted", [("public", 2, 0), ("private", 2, 2), ("off", 0, 2), ("no list", 0, 2)])
def test_the_visibility_is_asked_once_per_publication_and_only_when_it_decides(box, monkeypatch, case, asked, posted):
    box.private = "true" if case == "private" else "false"
    monkeypatch.setenv("VNX_PUBLICATION_NAME_CHECK", "off") if case == "off" else None
    box.names.unlink() if case == "no list" else None
    for text in (f"one {NAME}", f"two {NAME}"):
        gate_recorder.close_pr(7, text, repo="acme/tool")
    assert (box.asked(), sum("--comment" in call for call in box.calls)) == (asked, posted)

def test_a_repository_that_became_public_is_read_again(box):
    box.private = "true"
    gate_recorder.close_pr(7, f"one {NAME}", repo="acme/tool")
    box.private = "false"
    gate_recorder.close_pr(7, f"two {NAME}", repo="acme/tool")
    assert [call[-1] for call in box.calls if "--comment" in call] == [f"one {NAME}"]

WRITES = re.compile(r"""["']git["'], [^_]*["']push["']|rescue_argv\([^,]+, ["']push["']|["']push["'], ["'](?:-u["'], ["']origin|--no-verify|origin)|["'](?:--method|-X)["']"""
                    r"""|["'](?:pr|issue|release|run|workflow)["'], ["'](?:create|comment|close|merge|edit|ready|review|reopen|rerun|run)["']"""
                    r"""|def _api_request|\bpush_read\(|^\s*(?:git (?:-C \S+ )?push|gh (?:pr|issue) (?:create|comment|close|merge|edit))\b|gh api -X"""
                    r"""|\b(?:comment_on_change|close_change|open_change)\b""", re.M)  # free text that goes out through forge.py
GUARDED = {f"scripts/lib/{name}.py" for name in ("chain_origin_anchor", "forge_check_run", "gate_recorder", "gate_request_handler",
                                                 "gh_pr_ensure", "lane_publication", "pr_enforcement", "publication_guard", "worktree_release")}
NO_FREE_TEXT = {"scripts/commands/protect_branch.sh", "scripts/forge/apply_branch_protection.py", "scripts/lib/daily_metrics/github_fetch.py",
                "scripts/probes/builder_sandbox_live.py"}
# It sends free text and holds no ``text_refusal``: the caller checks the text, because the caller needs the reason.
CHECKED_BY_THE_CALLER = {"scripts/lib/forge.py"}

def _writers(texts):
    return {name for name, text in texts.items()
            if any(WRITES.search(line) and '"stash"' not in line and "echo " not in line for line in text.splitlines())}

def _without_a_check(texts):
    return {name for name in _writers(texts) - NO_FREE_TEXT - CHECKED_BY_THE_CALLER
            if not re.search(r"(?:push|text)_refusal\(", texts[name])}

def test_the_files_that_write_to_github_are_known():
    """A new file here either reads its text with ``publication_guard`` first or sends no free text: say which."""
    root = Path(__file__).resolve().parent.parent
    files = git(root, "ls-files", "scripts", "vnx_cli", "bin", "hooks").splitlines()
    texts = {name: (root / name).read_text(encoding="utf-8", errors="replace") for name in files
             if name.endswith((".py", ".sh")) or name.startswith(("bin/", "hooks/"))}
    assert _writers(texts) == GUARDED | NO_FREE_TEXT | CHECKED_BY_THE_CALLER
    assert _without_a_check(texts) == {"scripts/lib/lane_publication.py"}  # it holds the check itself

@pytest.mark.parametrize("line", ["forge.comment_on_change(7, text)", "    done = forge.close_change(7, text, repo=repo)",
                                  "from forge import close_change as shut", "forge.open_change(branch, title=title)"])
def test_a_new_file_that_sends_text_through_forge_is_found(line):
    new = "scripts/lib/invented.py"
    assert _writers({new: line}) == _without_a_check({new: line}) == {new}
    assert _without_a_check({new: f"refused, why = text_refusal(parts, url)\n{line}"}) == set()
    assert _writers({new: "forge.change(7, 'state')"}) == set()

@pytest.mark.parametrize("name, reason", [(f"vnx-gate/{NAME}", FOUND), (f"vnx-gate/{CANARY}", SECRET)])
def test_a_check_with_a_refused_name_is_not_sent(box, name, reason):
    box.on_github()
    with pytest.raises(fcr.ForgeCheckRunError, match=reason) as caught:
        fcr.publish_check_run("a1", name, "success", "fine", project_root=box.repo)
    assert NAME not in str(caught.value) and CANARY not in str(caught.value)
    assert not [call for call in box.calls if call[0] == "POST"]

ELSEWHERE = {
    "GH_REPO": lambda box, mp: mp.setenv("GH_REPO", "acme/other"),
    "a second remote": lambda box, mp: git(box.repo, "remote", "add", "upstream", "https://github.com/acme/other.git"),
    "a default of gh": lambda box, mp: git(box.repo, "config", "remote.origin.gh-resolved", "acme/other"),
    "two fetch addresses": lambda box, mp: git(box.repo, "remote", "set-url", "--add", "origin", "https://github.com/acme/other.git"),
    "another push address": lambda box, mp: git(box.repo, "remote", "set-url", "--push", "origin", "https://github.com/acme/other.git"),
}

@pytest.mark.parametrize("case", ELSEWHERE)
def test_a_private_origin_does_not_open_a_pull_request_that_gh_may_send_elsewhere(box, monkeypatch, case):
    box.on_github()
    box.private = "true"
    ELSEWHERE[case](box, monkeypatch)
    out = ghe.ensure_pr(BRANCH, box.repo, title=f"fix {NAME}", body="b")
    assert out["reason"] == FOUND and not [call for call in box.calls if "create" in call]

@pytest.mark.parametrize("resolved", [None, "base"])
def test_a_pull_request_to_a_private_origin_is_made(box, resolved):
    box.on_github()
    box.private = "true"
    git(box.repo, "config", "remote.origin.gh-resolved", resolved) if resolved else None
    assert ghe.ensure_pr(BRANCH, box.repo, title=f"fix {NAME}", body="b")["pr_number"] == 7
