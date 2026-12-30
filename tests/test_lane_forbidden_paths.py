"""Paths a project never publishes are refused before the push (ADR-100 A2). Every path and name is invented."""
import os
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import patch

import pytest

import lane_publication as lp
from test_lane_publication_followups import CANARY, commit_files
from test_lane_trusted_publication import DID, env, gh_only, git, ok_pr, remote_sha  # noqa: F401  (fixture)

SETTING, MODE = "VNX_PUBLICATION_FORBIDDEN_PATHS", "VNX_PUBLICATION_NAME_CHECK"
FOUND, UNUSABLE = "forbidden_path_in_publication", "forbidden_paths_unavailable"
LISTED, NAME = "private/notes", "Acmecorp"
ANSWERS = {"public": (0, '{"private": false}'), "private": (0, '{"private": true}'), "unknown": (1, "")}


@pytest.fixture
def lane(env, tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    said = SimpleNamespace(answer="public", asked=0, home=home)
    monkeypatch.setenv("HOME", str(home))
    for key in ("VNX_PRIVATE_NAMES_FILE", MODE):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv(SETTING, f"zzz/*,{LISTED}/")

    def gh(cmd):
        said.asked += 1
        return subprocess.CompletedProcess(cmd, *ANSWERS[said.answer], "")
    monkeypatch.setattr(subprocess, "run", gh_only(gh))
    if module := sys.modules.get("publication_names"):
        module._says_private.cache_clear()

    def go():
        said.asked = 0
        with patch("lane_publication.ensure_pr", side_effect=ok_pr), \
                patch("lane_publication._push_destination", return_value="https://github.com/acme/tool.git"):
            return lp.publish(dispatch_id=DID, wt_path=env["wt"], repo_root=env["repo"], ref=f"dispatch/{DID}",
                              base_sha=env["base"], remote_url=str(env["origin"]))
    said.go = go
    return said


def on_main(env, files):
    commit_files(env, files)
    git(env["wt"], "push", "-q", "origin", "HEAD:main")


def move(env, old, new):
    (env["wt"] / new).parent.mkdir(parents=True, exist_ok=True)
    git(env["wt"], "mv", old, new)
    commit_files(env, {})


def link(env):
    (env["wt"] / "private").mkdir()
    os.symlink("../a.txt", env["wt"] / LISTED)
    commit_files(env, {})


def mode_only(env):
    on_main(env, {f"{LISTED}/a.sh": "x"})
    (env["wt"] / LISTED / "a.sh").chmod(0o755)
    commit_files(env, {})


def nested_repository(env):
    # the trusted read drops every GIT_ variable, so only the file in HOME reaches it
    git(env["repo"], "config", "--file", os.path.expanduser("~/.gitconfig"), "diff.ignoreSubmodules", "all")
    git(env["wt"], "update-index", "--add", "--cacheinfo", f"160000,{env['base']},{LISTED}/tool")
    git(env["wt"], "commit", "-qm", "work")


def merge_commit_only(env):
    git(env["wt"], "checkout", "-qb", "side")
    commit_files(env, {"side.md": "x"})
    git(env["wt"], "checkout", "-q", f"dispatch/{DID}")
    git(env["wt"], "merge", "-q", "--no-ff", "--no-commit", "side")
    commit_files(env, {f"{LISTED}/a.md": "x"})


REFUSED = {
    "added": lambda env: commit_files(env, {f"{LISTED}/a.md": "x"}),
    "other case": lambda env: commit_files(env, {"Private/Notes/a.md": "x"}),
    "changed": lambda env: (on_main(env, {f"{LISTED}/a.md": "x"}), commit_files(env, {f"{LISTED}/a.md": "y"})),
    "binary": lambda env: commit_files(env, {f"{LISTED}/a.bin": b"\0\xff\1"}),
    "symlink": link,
    "mode only": mode_only,
    "nested repository": nested_repository,
    "merge commit only": merge_commit_only,
    "added and removed": lambda env: (commit_files(env, {f"{LISTED}/a.md": "x"}), git(env["wt"], "rm", "-q", f"{LISTED}/a.md"),
                                      commit_files(env, {})),
    "renamed to": lambda env: (on_main(env, {"open/a.md": "x"}), move(env, "open/a.md", f"{LISTED}/a.md")),
}
PUBLISHED = {
    "deleted": lambda env: (on_main(env, {f"{LISTED}/a.md": "x"}), git(env["wt"], "rm", "-q", f"{LISTED}/a.md"),
                            commit_files(env, {})),
    "renamed away": lambda env: (on_main(env, {f"{LISTED}/a.md": "x"}), move(env, f"{LISTED}/a.md", "open/a.md")),
    "same letters": lambda env: commit_files(env, {f"{LISTED}2/a.md": "x", "old/private/notes/a.md": "x"}),
    "unchanged on main": lambda env: (on_main(env, {f"{LISTED}/a.md": "x"}), commit_files(env, {"open.md": "x"})),
}


@pytest.mark.parametrize("case", REFUSED)
def test_a_published_change_of_a_listed_path_is_refused_and_not_named(env, lane, caplog, capsys, case):
    REFUSED[case](env)
    out = lane.go()
    assert (out.reason, out.detail, remote_sha(env)) == (FOUND, "forbidden path #1, paths=1", ""), out
    assert LISTED not in f"{out!r}{caplog.text}{capsys.readouterr()}".lower()


@pytest.mark.parametrize("case", PUBLISHED)
def test_what_publishes_no_listed_path_passes(env, lane, case):
    PUBLISHED[case](env)
    out = lane.go()
    assert out.ok and remote_sha(env) == out.sha and lane.asked == 1, out


@pytest.mark.parametrize("mode, answer, listed, reason, asked", [
    (None, "public", LISTED, FOUND, 1), (None, "unknown", LISTED, FOUND, 1), (None, "private", LISTED, None, 1),
    ("refuse", "private", LISTED, FOUND, 0), ("other", "private", LISTED, FOUND, 0), ("off", "public", LISTED, None, 0),
    (None, "public", " , ", None, 0), ("off", "public", "/", None, 0),
    (None, "private", f"{LISTED},../secret-place", UNUSABLE, 0), ("refuse", "public", "/secret-place", UNUSABLE, 0)])
def test_the_setting_the_visibility_and_the_list_decide(env, lane, monkeypatch, caplog, capsys, mode, answer, listed, reason, asked):
    commit_files(env, {f"{LISTED}/a.md": "x"})
    lane.answer = answer
    monkeypatch.setenv(SETTING, listed)
    if mode:
        monkeypatch.setenv(MODE, mode)
    out = lane.go()
    assert (out.reason, bool(remote_sha(env)), lane.asked) == (reason, reason is None, asked), out
    assert "secret-place" not in f"{out!r}{caplog.text}{capsys.readouterr()}"


@pytest.mark.parametrize("mode", ["public", "refuse"])
def test_a_list_or_a_range_that_cannot_be_read_refuses(env, lane, monkeypatch, mode):
    lane.answer = "private" if mode == "public" else "public"
    monkeypatch.setenv(f"VNX_OVERRIDE_{MODE.removeprefix('VNX_')}", mode)
    broken = lane.home / "global.json"
    broken.write_text("{")
    with monkeypatch.context() as patched:
        patched.setenv("VNX_GLOBAL_CONFIG_FILE", str(broken))
        out = lane.go()
    assert (out.reason, remote_sha(env), lane.asked) == (UNUSABLE, "", 0), out
    lane.answer, real = "public", lp._git
    monkeypatch.setattr(lp, "_git", lambda *a, **k: subprocess.CompletedProcess(a, 128, "", LISTED)
                        if "--diff-filter=d" in a else real(*a, **k))
    out = lane.go()
    assert (out.reason, out.detail, remote_sha(env)) == (UNUSABLE, "the check stopped: _ScanRefused", ""), out


def test_a_secret_goes_first_then_a_path_then_a_name_with_one_question(env, lane, monkeypatch):
    names = lane.home / "names.txt"
    names.write_text(f"{NAME}\n")
    monkeypatch.setenv("VNX_PRIVATE_NAMES_FILE", str(names))
    commit_files(env, {"open.md": NAME})
    assert (lane.go().reason, lane.asked) == ("private_name_in_publication", 1)
    commit_files(env, {f"{LISTED}/a.md": NAME, f"{LISTED}/b.md": "x", "zzz/c.md": "x"})
    out = lane.go()
    assert (out.reason, out.detail) == (FOUND, "forbidden path #1, paths=2; forbidden path #2, paths=1"), out
    commit_files(env, {"b.py": CANARY})
    assert lane.go().reason == "secret_in_publication" and remote_sha(env) == ""
