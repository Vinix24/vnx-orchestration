"""ADR-120 decisions 1 to 8: the shared CI snapshot and ``vnx ci``. ``gh`` is a script that counts its calls."""
from __future__ import annotations

import ast
import fcntl
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(REPO / "scripts"), str(REPO / "scripts" / "lib")]

import ci_cli  # noqa: E402
import ci_snapshot as cs  # noqa: E402

A, B = "a" * 40, "b" * 40
GH = r"""#!/bin/sh
cd "$FAKE" || exit 9
case "$*" in
  "config get user"*) cat login; exit 0;; *"user --jq"*) echo Env-One; exit 0;;
  *rate_limit*) f=limit;; *head_sha=*) f=own;; *"/pulls?"*) f=pulls;; *"/runs?"*) f=runs;; *) f=pull;;
esac
echo "$f" >> calls; while [ -e hang ]; do sleep 0.05; done
tag=$(cat $f.etag 2>/dev/null)
case "$*" in *"If-None-Match: $tag"*) [ -n "$tag" ] && {
  printf 'HTTP/2.0 304 Not Modified\r\nEtag: %s\r\n\r\n' "$tag"; echo "gh: HTTP 304" >&2; exit 1; };; esac
cat $f; [ -e $f.err ] || exit 0; cat $f.err >&2; exit 1
"""
PROG = f"import sys, pathlib; sys.path[:0] = {sys.path[:2]!r}; import ci_snapshot as cs; s = cs.CiSnapshot(pathlib.Path(sys.argv[1]))\n"


def run(head, status="completed", conclusion="success", number=7, attempt=1, event="pull_request"):
    return {"id": number, "run_attempt": attempt, "head_sha": head, "event": event, "status": status,
            "conclusion": conclusion if status == "completed" else None}


class World:
    """The fake GitHub, and a clock on which a sleep costs nothing and runs the next step."""

    def __init__(self, base: Path):
        self.base, self.fake, self.project, self.home = base, base / "fake", base / "project", base / "home"
        self.now, self.steps = 1_800_000_000.0, []
        for folder in (self.fake, self.home, base / "bin"):
            folder.mkdir()
        (base / "bin" / "gh").write_text(GH)
        (base / "bin" / "gh").chmod(0o755)
        (self.fake / "login").write_text("Some-One\n")
        subprocess.run(["git", "init", "-q", str(self.project)], check=True)
        subprocess.run(["git", "-C", str(self.project), "remote", "add", "origin", "git@github.com:Own/re.po.git"], check=True)
        self.pulls({12: A})
        self.runs(run(A))
        self.answer("own", {"workflow_runs": []})
        self.answer("limit", {"resources": {"core": {"remaining": 4000, "reset": 1}}})

    time = monotonic = lambda self: self.now

    def sleep(self, seconds):
        self.now += seconds
        if seconds > 1 and self.steps:
            self.steps.pop(0)()

    def answer(self, name, body, status=200, err="", etag="", **headers):
        head = "".join(f"{k.replace('_', '-')}: {v}\r\n" for k, v in {**headers, **({"Etag": etag} if etag else {})}.items())
        text = body if isinstance(body, str) else json.dumps(body)
        err = err or ("" if status == 200 else f"gh: refused (HTTP {status})")
        for suffix, content in (("", f"HTTP/2.0 {status} X\r\n{head}\r\n{text}"), (".err", err), (".etag", etag)):
            (self.fake / "new").write_bytes(content.encode())
            os.replace(self.fake / "new", self.fake / (name + suffix))
            if not content:
                (self.fake / (name + suffix)).unlink()

    def pulls(self, heads, **kw):
        self.answer("pulls", [{"number": n, "head": {"sha": h}} for n, h in heads.items()], **kw)

    def runs(self, *rows, **kw):
        self.answer("runs", {"workflow_runs": list(rows)}, **kw)

    def calls(self):
        return (self.fake / "calls").read_text().split() if (self.fake / "calls").exists() else []

    def snapshot(self):
        return cs.CiSnapshot(self.project)

    def file(self, login="some-one"):
        return self.home / ".vnx-data" / "_ci_snapshot" / login / "own-re.po.json"


@pytest.fixture
def world(tmp_path, monkeypatch):
    made = World(tmp_path)
    for name, value in {"HOME": made.home, "FAKE": made.fake, "PATH": f"{tmp_path / 'bin'}:{os.environ['PATH']}"}.items():
        monkeypatch.setenv(name, str(value))
    for name in ("GH_TOKEN", "GITHUB_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    return made


@pytest.fixture
def gh(world, monkeypatch):
    monkeypatch.setattr(cs, "time", world)
    monkeypatch.setattr(ci_cli, "time", world)
    return world


def test_more_than_ten_heads_without_a_run_take_turns(gh):
    heads = {n: f"{n:040x}" for n in range(1, 13)}
    gh.pulls(heads)
    gh.runs()
    states = [row["state"] for row in gh.snapshot().read().data["prs"].values()]
    assert (states.count("no_run"), states.count("incomplete"), gh.calls().count("own")) == (10, 2, 10)
    gh.now += 31
    assert gh.snapshot().read().data["prs"]["12"]["state"] == "no_run"  # the longest waiting goes first


def test_one_good_and_one_failed_call_publish_nothing(gh):
    old = gh.snapshot().read()
    gh.pulls({12: B})
    gh.answer("runs", {}, 502)
    gh.now += 31
    new = gh.snapshot().read()
    assert (new.reason, new.fresh, new.data["prs"], new.data["read_at"]) == ("failed", False, old.data["prs"], old.data["read_at"])
    gh.snapshot().read()
    assert len(gh.calls()) == 4  # the failed attempt is shared too


@pytest.mark.parametrize("name, headers, blocks", [
    ("primary", {"X_RateLimit_Remaining": 0, "X_RateLimit_Reset": 1_800_000_500}, [500, 60]),
    ("retry", {"Retry_After": 90, "X_RateLimit_Remaining": 9}, [90, 90]),
    ("bare", {}, [60, 120, 240, 480, 900, 900]),
])
def test_nobody_calls_before_the_end_of_a_limit(gh, name, headers, blocks):
    gh.answer("pulls", {}, 429 if name == "retry" else 403, **headers)
    for seconds in blocks:
        reading = gh.snapshot().read()
        assert (reading.reason, round(reading.data["blocked_until"] - gh.now)) == ("rate_limited", seconds)
        before = gh.calls()
        gh.now += seconds - 1
        assert gh.snapshot().read(0).reason == "rate_limited" and gh.calls() == before
        gh.now += 1


def test_a_403_that_is_no_limit_is_failed_and_a_bare_one_asks_the_counter(gh):
    gh.answer("pulls", {}, 403, X_RateLimit_Remaining=10)
    assert gh.snapshot().read().reason == "failed"
    gh.answer("pulls", {}, 403)
    gh.answer("limit", {"resources": {"core": {"remaining": 0, "reset": int(gh.now) + 700}}})
    assert round(gh.snapshot().read(0).data["blocked_until"] - gh.now) == 700


def test_a_file_that_cannot_be_trusted_counts_as_absent(gh):
    target = gh.base / "elsewhere"
    gh.snapshot().read()
    good = gh.file().read_text()
    for damage in ("cut", "mode", "link", "future", "other repo"):
        gh.file().unlink()
        gh.file().write_text({"cut": good[:40], "other repo": good.replace("own/re.po", "own-re/po")}.get(damage, good))
        gh.file().chmod(0o644 if damage == "mode" else 0o600)
        if damage == "link":
            gh.file().rename(target)
            gh.file().symlink_to(target)
        gh.now -= 100 if damage == "future" else 0
        before = len(gh.calls())
        assert gh.snapshot().read().fresh and len(gh.calls()) == before + 2, damage
        assert not gh.file().is_symlink() and gh.file().stat().st_mode & 0o777 == 0o600, damage
    assert target.read_text() == good


def test_two_logins_do_not_answer_for_each_other(gh, monkeypatch):
    gh.snapshot().read()
    (gh.fake / "login").write_text("other\n")
    gh.answer("pulls", {}, 404)
    assert gh.snapshot().read().data["prs"] == {} and json.loads(gh.file().read_text())["prs"]["12"]["head"] == A
    (gh.fake / "login").write_text("../up\n")
    with pytest.raises(cs.NotKnown):
        gh.snapshot()
    monkeypatch.setenv("GH_TOKEN", "x")  # it can belong to another login than the config names
    assert gh.snapshot().login == "env-one"
    gh.file().parent.chmod(0o755)
    with pytest.raises(cs.NotKnown, match="unreadable"):
        (gh.fake / "login").write_text("some-one\n")
        monkeypatch.delenv("GH_TOKEN")
        gh.snapshot()


def _spawn(world, then, *args):
    return subprocess.Popen([sys.executable, "-c", PROG + then, str(world.project), *args])


def _until(check):
    end = time.monotonic() + 20
    while not check():
        assert time.monotonic() < end
        time.sleep(0.02)


def test_the_next_reader_refreshes_after_a_killed_holder(world):
    (world.fake / "hang").touch()
    holder = _spawn(world, "s.read()")
    _until(world.calls)
    began = time.monotonic()
    assert world.snapshot().read(30, began + 0.2).reason == "refresh_busy" and time.monotonic() - began < 10
    holder.kill()
    holder.wait()
    (world.fake / "hang").unlink()
    assert world.snapshot().read().fresh


def test_no_module_of_the_merge_path_imports_the_snapshot():
    text = (REPO / "docs/governance/decisions/ADR-120-shared-ci-snapshot.md").read_text()
    lib, top = (re.search(rf"^- From `{f}`: (.*)$", text, re.M).group(1) for f in ("scripts/lib/", "scripts/"))
    files = [f"scripts/lib/{n}.py" for n in re.findall(r"`(\w+)`", lib)] + [f"scripts/{n}.py" for n in re.findall(r"`(\w+)`", top)]
    door = re.search(r"_DOOR_INTEGRITY_PATHS = \((.*?)\)", (REPO / "scripts/pr_merge.py").read_text(), re.S).group(1)
    assert len(files) > 20 and set(re.findall(r'"(.*?)"', door)) <= {*files, "scripts/pr_merge.py"}
    for name in [*files, "scripts/pr_merge.py"]:
        nodes = [n for n in ast.walk(ast.parse((REPO / name).read_text())) if isinstance(n, (ast.Import, ast.ImportFrom))]
        assert nodes and not [n for n in nodes if "ci_snapshot" in ast.unparse(n)], name


WAIT = "import ci_cli; sys.exit(ci_cli.wait(s, int(sys.argv[2]), sys.argv[3], 60, interval_s=1.0).exit)"


def wait(gh, *more, pr=12, head=A):
    return ci_cli.main(["--project-root", str(gh.project), "wait", "--pr", str(pr), "--head", head, "--timeout", "3", *more])


def rerun(gh):
    gh.runs(run(A, conclusion="failure"))
    gh.snapshot().read()
    gh.now += 5  # the shared file is fresh and shows the end of attempt 1
    gh.runs(run(A, "in_progress", attempt=2))
    gh.steps = [lambda: None, lambda: gh.runs(run(A, attempt=2))]


def one_304(gh, moving):
    gh.pulls({12: A}, etag='W/"p"')
    gh.runs(run(A, "queued"), etag='W/"r"')
    gh.steps = [{"runs": lambda: gh.runs(run(A), etag='"r2"'), "pulls": lambda: gh.pulls({12: B}, etag='"p2"'), "": lambda: None}[moving]]


ROWS = {
    "success": (lambda g: None, 0, "success"),
    "failure": (lambda g: g.runs(run(A, conclusion="failure"), run(A, number=6)), 3, "failure"),
    "cancelled": (lambda g: g.runs(run(A, conclusion="cancelled")), 3, "cancelled"),
    "unknown word": (lambda g: g.runs(run(A, conclusion="brand_new")), 3, "brand_new"),
    "ended without a conclusion": (lambda g: g.runs(run(A, conclusion=None)), 7, "incomplete"),
    "running then success": (lambda g: (g.runs(run(A, "in_progress")), g.steps.append(lambda: g.runs(run(A)))), 0, "success"),
    "still running": (lambda g: g.runs(run(A, "in_progress"), run(A, number=6)), 7, "running"),
    "ended then re-run": (rerun, 0, "attempt=2"),
    "another head": (lambda g: g.pulls({12: B}), 6, "other_head"),
    "closed": (lambda g: (g.pulls({}), g.answer("pull", {"state": "closed", "merged": False})), 6, "closed"),
    "merged": (lambda g: (g.pulls({}), g.answer("pull", {"state": "closed", "merged": True})), 6, "merged"),
    "never opened": (lambda g: (g.pulls({}), g.answer("pull", {}, 404)), 6, "not_found"),
    "closed without proof": (lambda g: (g.pulls({}), g.answer("pull", {"state": "closed"})), 7, "unreadable"),
    "more than one page": (lambda g: g.pulls({n: B for n in range(100, 200)}), 7, "incomplete"),
    "no run": (lambda g: g.runs(run(B)), 7, "no_run"),
    "only another event": (lambda g: g.runs(run(A, event="push")), 7, "no_run"),
    "run found by its head": (lambda g: (g.runs(), g.answer("own", {"workflow_runs": [run(B, number=9), run(A)]})), 0, "run=7"),
    "no JSON": (lambda g: g.answer("runs", "<html>"), 7, "unreadable"),
    "malformed run": (lambda g: g.runs({**run(A), "id": None}), 7, "unreadable"),
    "304 on both": (lambda g: one_304(g, ""), 7, "running"),
    "304 on the pull requests": (lambda g: one_304(g, "runs"), 0, "success"),
    "304 on the runs": (lambda g: one_304(g, "pulls"), 6, "other_head"),
    "304 nobody asked for": (lambda g: g.answer("runs", "", 304), 7, "failed"),
    "limit past the deadline": (lambda g: g.answer("pulls", {}, 403, Retry_After=1000), 7, "rate_limited"),
    "no access": (lambda g: g.answer("pulls", {}, 404), 7, "failed"),
}


@pytest.mark.parametrize("name", ROWS)
def test_wait_table(gh, capsys, name):
    arrange, code, word = ROWS[name]
    arrange(gh)
    began = gh.now
    assert wait(gh) == code
    out = capsys.readouterr().out
    assert out.count("\n") == 1 and word in out
    assert gh.now - began <= 181 and gh.file().stat().st_mode & 0o777 == 0o600
    assert {p.stat().st_mode & 0o777 for p in (gh.file().parent, gh.file().parent.parent)} == {0o700}


@pytest.mark.parametrize("old", [True, False])
@pytest.mark.parametrize("name", ["another head", "failure", "closed"])
def test_a_deadline_gives_no_3_or_6_from_before_the_start(gh, name, old):
    arrange, code, _ = ROWS[name]
    arrange(gh)
    if old:
        gh.snapshot().read()
        gh.now += 5
    assert wait(gh, "--timeout", "0.02") == (7 if old else code)


def test_wait_for_one_of_more_than_ten_heads_without_a_run(gh, capsys):
    gh.pulls({**{n: f"{n:040x}" for n in range(1, 12)}, 12: A})
    gh.runs()
    assert wait(gh, "--timeout", "0.4") == 7 and "incomplete" in capsys.readouterr().out
    gh.answer("own", {"workflow_runs": [run(A)]})
    assert wait(gh) == 0 and gh.calls().count("own") == 20


@pytest.mark.parametrize("cost", [1, 30])
def test_the_calls_before_the_wait_count_against_its_timeout(gh, monkeypatch, cost):
    def slow(command, real=subprocess.run, **kw):
        if {"remote", "config"} & set(command):  # the two calls of the constructor
            gh.now += min(cost, kw["timeout"])
            if cost > kw["timeout"]:
                raise subprocess.TimeoutExpired(command, kw["timeout"])
        return real(command, **kw)
    gh.runs(run(A, "in_progress"))
    monkeypatch.setattr(cs.subprocess, "run", slow)
    assert wait(gh, "--timeout", "0.1") == 7 and gh.now - 1_800_000_000 <= 6


def test_a_lock_that_is_never_given_back(gh, capsys):
    gh.snapshot().read()
    gh.now += 31
    began = gh.now
    with open(gh.file().with_suffix(".lock")) as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        assert wait(gh) == 7
    assert "refresh_busy" in capsys.readouterr().out and gh.now - began < 181 and len(gh.calls()) == 2


def test_what_gh_said_is_masked_and_in_no_file(gh, capsys):
    invented = "ghp_" + "Zq3" * 12
    gh.answer("pulls", {}, 500, err=f"gh: bad {invented}")
    assert wait(gh) == 7
    err = capsys.readouterr().err
    assert err.startswith("failed: gh: bad <secret>") and invented not in err
    assert not [p for p in gh.home.rglob("*") if p.is_file() and "bad" in p.read_text()]


def test_status_and_wrong_arguments(gh, capsys):
    command = ["--project-root", str(gh.project), "status", "--json"]
    assert ci_cli.main(command) == 7 and gh.calls() == []
    assert ci_cli.main([*command, "--refresh"]) == 0
    gh.now += 400
    capsys.readouterr()
    assert ci_cli.main(command) == 0 and json.loads(capsys.readouterr().out)["age_s"] == 400 and len(gh.calls()) == 2
    assert ci_cli.main(command[:-1]) == 0 and "#12" in capsys.readouterr().out
    assert wait(gh, "--json") == 0 and json.loads(capsys.readouterr().out)["run"]["id"] == 7
    for bad in (["--head", A[:12]], ["--timeout", "nan"], ["--pr", "0"]):
        assert wait(gh, *bad) == 2 and capsys.readouterr().err.startswith("bad_arguments: ")


def test_twenty_processes_share_the_calls(world):
    heads = {n: f"{n:040x}" for n in range(1, 11)}
    world.pulls(heads)
    world.runs(*(run(heads[n], "queued") for n in range(1, 8)))
    began = time.monotonic()
    waiters = [_spawn(world, WAIT, str(n), heads[n]) for n in [*heads, *heads]]
    _until(lambda: world.calls().count("pulls") >= 2)
    world.runs(*(run(h) for h in heads.values()))
    assert [w.wait(30) for w in waiters] == [0] * 20
    calls, intervals = world.calls(), time.monotonic() - began + 1
    assert calls.count("pulls") <= intervals and calls.count("runs") <= intervals and calls.count("own") <= 10 * intervals
