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
    REAL_RUN(["git", "init", "-q", "--bare", "-b", "main", str(bare)], check=True)
    REAL_RUN(["git", "clone", "-q", str(bare), str(repo)], check=True, capture_output=True)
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
    monkeypatch.setattr(shutil, "which", lambda name, *a, **k: name)
    monkeypatch.setattr(fcr, "_installation_token_with_freshness", lambda **_kw: ("t", True))
    if cached := getattr(sys.modules.get("publication_names"), "_says_private", None):
        cached.cache_clear()
    said.refs = lambda: set(git(bare, "for-each-ref", "--format=%(refname:lstrip=2)").split())
    said.asked = lambda: sum("--hostname" in call for call in said.calls)
    said.on_github = lambda: (git(repo, "remote", "set-url", "origin", "https://github.com/acme/tool.git"), monkeypatch.chdir(repo))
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

def test_the_remote_main_decides_the_range(box):
    other = box.repo.parent / "other"
    REAL_RUN(["git", "clone", "-q", str(box.bare), str(other)], check=True)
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

@pytest.mark.parametrize("title, body, reason", [(f"fix {NAME}", "b", FOUND), ("fix", f"for {NAME}", FOUND), ("fix", CANARY, SECRET)])
def test_no_pull_request_with_a_refused_text(box, title, body, reason):
    box.on_github()
    assert ghe.ensure_pr(BRANCH, box.repo, title=title, body=body) == {"pr_number": None, "created": False, "reason": reason}
    assert not [call for call in box.calls if "create" in call]
    assert ghe.ensure_pr(BRANCH, box.repo, title="fix", body="b")["pr_number"] == 7

def test_a_pull_request_is_closed_without_a_refused_comment(box, caplog):
    closed, why = gate_recorder.close_pr(7, f"back for {NAME}", repo="acme/tool")
    assert closed and FOUND in why and FOUND in caplog.text and NAME not in f"{why}{caplog.text}{box.calls}"
    assert box.calls[-1] == ["gh", "pr", "close", "7", "--repo", "acme/tool"]
    assert gate_recorder.close_pr(7, "back", repo="acme/tool") == (True, "") and box.calls[-1][-2:] == ["--comment", "back"]

def test_the_marker_of_a_review_cap_verdict_is_posted(box):
    comment = f"closed\n<!-- vnx-review-cap-verdict: {rcv.verdict_id_for(7, 'a' * 40)} -->"
    assert gate_recorder.close_pr(7, comment, repo="acme/tool") == (True, "") and box.calls[-1][-2:] == ["--comment", comment]

@pytest.mark.parametrize("reading, read", [
    ("find_published_secrets", lambda box: pg.push_refusal(box.wt, BRANCH)),
    ("_hit_names", lambda box: pg.text_refusal((("pr_comment", "fine"),), pg.origin_push_url(box.wt)))], ids=["push", "text"])
def test_an_exception_in_the_reading_refuses(box, monkeypatch, caplog, reading, read):
    def fail(*_args, **_kwargs):
        raise RuntimeError("unreadable-detail")
    monkeypatch.setattr(pg.lane, reading, fail)
    assert read(box) == ("publication_check_failed", "RuntimeError")
    assert "publication_check_failed" in caplog.text and "unreadable-detail" not in caplog.text

def test_a_refused_review_comment_blocks_the_gate(box, monkeypatch):
    box.on_github()
    handler, payload = grh.GateRequestHandlerMixin, {}
    assert handler._trigger_github_comment(None, 7, f"@claude {NAME}")[:2] == (grh.STATE_BLOCKED, FOUND)
    monkeypatch.setenv("VNX_CLAUDE_GITHUB_REVIEW_TRIGGER", "1"), monkeypatch.setenv("VNX_CLAUDE_GITHUB_REVIEW_COMMENT", f"@claude {NAME}")
    handler._apply_claude_github_configured_state(None, payload, 7)
    assert (payload["status"], payload["reason"]) == ("blocked", FOUND) and NAME not in f"{payload}{box.calls}"
    assert not [call for call in box.calls if "comment" in call]

@pytest.mark.parametrize("conclusion", ["success", "failure"])
def test_a_check_keeps_its_conclusion_and_loses_only_its_text(box, conclusion):
    box.on_github()
    for text in ("fine", NAME, CANARY):
        fcr.publish_check_run("a1", "vnx-gate/x", conclusion, text, project_root=box.repo)
        fcr.patch_check_run(1, conclusion, text, text, name="vnx-gate/x", project_root=box.repo)
    sent = [json.loads(call[1]) for call in box.calls if call[0] in ("POST", "PATCH")]
    assert [run["conclusion"] for run in sent] == [conclusion] * 6 and NAME not in str(box.calls) and CANARY not in str(box.calls)
    assert [run["output"]["summary"] for run in sent] == ["fine"] * 2 + [
        f"The summary is withheld: {reason}." for reason in (FOUND, FOUND, SECRET, SECRET)]

@pytest.mark.parametrize("case, asked, posted", [("public", 1, 0), ("private", 1, 2), ("off", 0, 2), ("no list", 0, 2)])
def test_the_visibility_is_asked_once_and_only_when_it_decides(box, monkeypatch, case, asked, posted):
    box.private = "true" if case == "private" else "false"
    monkeypatch.setenv("VNX_PUBLICATION_NAME_CHECK", "off") if case == "off" else None
    box.names.unlink() if case == "no list" else None
    for text in (f"one {NAME}", f"two {NAME}"):
        gate_recorder.close_pr(7, text, repo="acme/tool")
    assert (box.asked(), sum("--comment" in call for call in box.calls)) == (asked, posted)

WRITES = re.compile(r"""["']git["'], [^_]*["']push["']|rescue_argv\([^,]+, ["']push["']|["']push["'], ["'](?:-u["'], ["']origin|--no-verify|origin)|["'](?:--method|-X)["']"""
                    r"""|["'](?:pr|issue|release|run|workflow)["'], ["'](?:create|comment|close|merge|edit|ready|review|reopen|rerun|run)["']"""
                    r"""|def _api_request|^\s*(?:git (?:-C \S+ )?push|gh (?:pr|issue) (?:create|comment|close|merge|edit))\b|gh api -X""", re.M)
GUARDED = {f"scripts/lib/{name}.py" for name in ("chain_origin_anchor", "forge_check_run", "gate_recorder", "gate_request_handler",
                                                 "gh_pr_ensure", "lane_publication", "pr_enforcement", "worktree_release")}
NO_FREE_TEXT = {"scripts/commands/protect_branch.sh", "scripts/forge/apply_branch_protection.py", "scripts/lib/daily_metrics/github_fetch.py",
                "scripts/pr_merge.py", "scripts/probes/builder_sandbox_live.py"}

def test_the_files_that_write_to_github_are_known():
    """A new file here either reads its text with ``publication_guard`` first or sends no free text: say which."""
    root = Path(__file__).resolve().parent.parent
    files = git(root, "ls-files", "scripts", "vnx_cli", "bin", "hooks").splitlines()
    found = {name for name in files if name.endswith((".py", ".sh")) or name.startswith(("bin/", "hooks/"))
             if any(WRITES.search(line) and '"stash"' not in line and "echo " not in line
                    for line in (root / name).read_text(encoding="utf-8", errors="replace").splitlines())}
    assert found == GUARDED | NO_FREE_TEXT
    for name in GUARDED - {"scripts/lib/lane_publication.py"}:
        assert re.search(r"(?:push|text)_refusal\(", (root / name).read_text(encoding="utf-8")), name
