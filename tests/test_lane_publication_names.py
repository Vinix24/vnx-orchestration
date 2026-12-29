"""Private names and client domains are refused before the push (ADR-100 A2). Every name is invented."""
import json, subprocess, sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

import lane_publication as lp
from test_lane_publication_followups import CANARY, commit_files
from test_lane_trusted_publication import DID, env, gh_only, git, ok_pr, remote_sha  # noqa: F401  (fixture)

NAME, DOMAIN, HUB = "Acmecorp", "client-a.example", "https://github.com/acme/tool.git"
FOUND, UNUSABLE = "private_name_in_publication", "publication_names_unavailable"
ANSWERS = {"public": (0, '{"private": false}'), "private": (0, '{"private": true}'), "fails": (1, '{"private": true}'),
           "odd": (0, '{"private": "yes"}'), "empty": (0, "")}

@pytest.fixture
def lane(env, tmp_path, monkeypatch):
    home = tmp_path / "home"
    names, clients, boundary = home / ".config/vnx/private-names.txt", home / "clients.yaml", home / ".vnx/content_boundary.json"
    said = SimpleNamespace(answer="public", asked=0, opened=[], names=names, clients=clients, boundary=boundary)
    for path, text in ((names, f"# list\n\n{NAME}\nAcme Example\n"), (clients, json.dumps({"clients": [{"domains": [DOMAIN]}]})),
                       (boundary, json.dumps({"version": 1, "client_name_lists": [str(clients)]}))):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    monkeypatch.setenv("HOME", str(home))
    for key in ("VNX_PRIVATE_NAMES_FILE", "VNX_PUBLICATION_NAME_CHECK"):
        monkeypatch.delenv(key, raising=False)

    def gh(cmd):
        said.asked += 1
        return subprocess.CompletedProcess(cmd, *ANSWERS[said.answer], "")
    real_read = Path.read_text
    monkeypatch.setattr(Path, "read_text", lambda self, *a, **k: (said.opened.append(self), real_read(self, *a, **k))[1])
    monkeypatch.setattr(subprocess, "run", gh_only(gh))
    if module := sys.modules.get("publication_names"):
        module._notice_absent.cache_clear()

    def go(ref=f"dispatch/{DID}", url=None):
        with patch("lane_publication.ensure_pr", side_effect=ok_pr), \
                patch("lane_publication._push_destination", return_value=HUB, create=True) if url is None else patch.dict({}):
            return lp.publish(dispatch_id=DID, wt_path=env["wt"], repo_root=env["repo"], ref=ref, base_sha=env["base"],
                              remote_url=url or str(env["origin"]))
    said.go = go
    return said

@pytest.mark.parametrize("value, hit", [(NAME, "private name #3"), (DOMAIN, "client domain, places=")], ids=["name", "domain"])
@pytest.mark.parametrize("where, message, name, text", [
    ("pr_title", "fix {}", "a.py", "x"), ("pr_body", "fix\n\nsee {}.", "a.py", "x"), ("branch_name", "fix", "a.py", "x"),
    ("commit_message", "fix\n\nsee {}", "a.py", "x"), ("src/a.py", "fix", "src/a.py", "x\ny {} z\n"),
    ("src/<withheld>/b.py", "fix", "src/{}/b.py", "x")], ids=["title", "body", "branch", "earlier", "line", "path"])
def test_each_place_refuses_and_the_name_is_shown_nowhere(env, lane, caplog, capsys, value, hit, where, message, name, text):
    commit_files(env, {name.format(value): text.format(value)}, message.format(value))
    if where == "commit_message":
        commit_files(env, {"later.py": "x"})
    out = lane.go(f"fix/{value}" if where == "branch_name" else f"dispatch/{DID}")
    assert out.reason == FOUND and f"{where}: {hit}" in out.detail, out
    assert git(env["origin"], "for-each-ref", "--format=%(refname)") == "refs/heads/main"
    assert value.lower() not in f"{out!r}{caplog.text}{capsys.readouterr()}".lower()

def test_what_is_on_the_remote_main_and_an_author_are_no_finding(env, lane):
    (env["repo"] / "a.txt").write_text(f"{NAME} {DOMAIN}\nAcme\n")
    git(env["repo"], "commit", "-qam", f"from {NAME}"), git(env["repo"], "push", "-q", "origin", "HEAD:main")
    git(env["wt"], "reset", "-q", "--hard", git(env["repo"], "rev-parse", "HEAD"))
    git(env["wt"], "config", "user.name", NAME)
    commit_files(env, {"a.txt": f"{NAME} {DOMAIN}\nAcme\nnew\n"})
    out = lane.go()
    assert out.ok and remote_sha(env) == out.sha and lane.asked == 1, out  # the check ran
    commit_files(env, {"a.txt": f"{NAME} {DOMAIN}\nAcme\nExample\n"})  # a phrase from an old line into a new one
    assert lane.go().detail == "a.txt: private name #4"

@pytest.mark.parametrize("mode, answer, lists, reason", [
    (None, "public", "good", FOUND), (None, "private", "good", None), (None, "fails", "good", FOUND), (None, "odd", "good", FOUND),
    (None, "empty", "good", FOUND), (None, "public", "absent", None), (None, "private", "named", None),
    *((None, "public", lists, UNUSABLE) for lists in ("named", "no name", "boundary", "key", "clients")),
    ("refuse", "private", "good", FOUND), ("refuse", "private", "absent", UNUSABLE), ("refuse", "private", "named", UNUSABLE),
    ("off", "public", "good", None), ("off", "public", "named", None), ("other", "private", "good", FOUND),
    ("unreadable", "private", "good", FOUND)])
def test_the_setting_the_visibility_and_the_list_decide(env, lane, monkeypatch, capsys, mode, answer, lists, reason):
    commit_files(env, {"a.py": NAME})
    lane.answer = answer
    if mode == "unreadable":
        lane.clients.with_name("global.json").write_text("{")
        monkeypatch.setenv("VNX_GLOBAL_CONFIG_FILE", str(lane.clients.with_name("global.json")))
    elif mode:
        monkeypatch.setenv("VNX_PUBLICATION_NAME_CHECK", mode)
    if lists == "absent":
        lane.names.unlink(), lane.boundary.unlink()
    elif lists == "named":
        monkeypatch.setenv("VNX_PRIVATE_NAMES_FILE", str(lane.names.with_name("gone.txt")))
    elif lists != "good":
        path, text = {"no name": (lane.names, "# x\n"), "boundary": (lane.boundary, "{"), "clients": (lane.clients, "clients: [x]"),
                      "key": (lane.boundary, '{"version": 1, "client_name_lists": "x"}')}[lists]
        path.write_text(text)
    outs = [lane.go(), lane.go()]
    assert [out.reason for out in outs] == [reason] * 2 and bool(remote_sha(env)) == (reason is None), outs
    assert lane.asked == (2 if mode is None and lists != "absent" else 0)
    assert capsys.readouterr().err.count("no list of private names") == (mode is None and lists == "absent")
    assert reason or not {lane.names, lane.clients} & set(lane.opened)

def test_the_address_after_a_rewrite_decides_and_a_secret_goes_first(env, lane):
    (lane.clients.parent / ".gitconfig").write_text(f'[url "{env["origin"]}"]\ninsteadOf = {HUB}\n')
    lane.answer = "private"  # of the address before the rewrite, which nothing is pushed to
    commit_files(env, {"a.py": NAME})
    assert lane.go(url=HUB).reason == FOUND and lane.asked == 0
    assert lp._push_destination(env["wt"], "git@github.com:acme/tool.git") == "git@github.com:acme/tool.git"
    commit_files(env, {"b.py": CANARY})
    assert lane.go().reason == "secret_in_publication"
