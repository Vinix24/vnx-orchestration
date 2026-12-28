"""A rate limit is not a missing pull request (OI-2658, ADR-120 decision 6). ``gh`` is a script that logs its calls."""
import json
import os
import sys
from pathlib import Path

import pytest

sys.path[:0] = [str(Path(__file__).resolve().parents[1] / "scripts" / "lib"), str(Path(__file__).resolve().parent)]
import gh_pr_ensure as ghe
import lane_publication as lp
from failure_classification import classify_failure
from test_lane_trusted_publication import DID, env, git, remote_sha, run  # noqa: F401  (fixture: a real origin)

NOW, BRANCH = 1_800_000_000, f"dispatch/{DID}"
GH = """#!%s
import json, pathlib, sys
base, last = pathlib.Path(%r), sys.argv[-1]; kind = "counter" if last == "rate_limit" else "look" if sys.argv[1] == "api" else "create"
with open(base / "calls", "a") as log: log.write(json.dumps([kind, last]) + "\\n")
answers = json.loads((base / "answers").read_text())
rc, out, err = answers[kind].pop(0) if answers[kind][1:] else answers[kind][0]; (base / "answers").write_text(json.dumps(answers))
sys.stdout.write(out); sys.stderr.write(err); sys.exit(rc)
"""


def http(status, body, **headers):
    head = "".join(f"{k.replace('_', '-')}: {v}\r\n" for k, v in headers.items())
    return [int(status != 200), f"HTTP/2.0 {status} X\r\n{head}\r\n{json.dumps(body)}", "" if status == 200 else f"gh: HTTP {status}"]


def pr(number, branch=BRANCH, source={"full_name": "o/r"}):
    return {"number": number, "state": "open", "head": {"ref": branch, "repo": source}, "base": {"repo": {"full_name": "o/r"}}}


def spent(seconds): return http(403, {}, X_Ratelimit_Remaining=0, X_RateLimit_Reset=NOW + seconds)
NONE, LOST, MADE = http(200, []), [1, "", "error connecting to api.github.com"], [0, "https://github.com/o/r/pull/9\n", ""]
GRAPHQL = [1, "", "pull request create failed: GraphQL: API rate limit already exceeded for user ID 1."]
COUNTER = [0, json.dumps({"resources": {"core": {"remaining": 9, "reset": NOW + 9}, "graphql": {"remaining": 0, "reset": NOW + 70}}}), ""]


@pytest.fixture
def gh(tmp_path, monkeypatch):
    """``gh(look, create, counter)`` sets the answers (the last one repeats) and lists the calls; a sleep moves the clock."""
    def answers(look=(NONE,), create=(MADE,), counter=(LOST,)):
        (tmp_path / "answers").write_text(json.dumps({"look": look, "create": create, "counter": counter}))
        return lambda kind: [arg for k, arg in map(json.loads, (tmp_path / "calls").read_text().splitlines()) if k == kind]
    (tmp_path / "gh").write_text(GH % (sys.executable, str(tmp_path))), (tmp_path / "gh").chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
    answers.slept, answers.time = (slept := []), {"clock": lambda: NOW + sum(slept), "sleep": slept.append}
    return answers


@pytest.mark.parametrize("answer,counter,code,after", [
    (spent(50), LOST, "rate_limited", 50), (http(429, {}, retry_after=30), LOST, "rate_limited", 30), (spent(-5), LOST, "rate_limited", 60),
    (GRAPHQL, COUNTER, "rate_limited", 70), (GRAPHQL, LOST, "rate_limited", 60), (spent(0.5), LOST, "rate_limited", 60),
    ([1, "", "gh: You have exceeded a secondary rate limit (HTTP 403)"], COUNTER, "rate_limited", 60),
    ([1, "", "GraphQL: Could not resolve to a PullRequest with the number of 9."], LOST, "not_found", None),
    *((refused, LOST, "failed", None) for refused in (
        [1, "", "GraphQL: Could not resolve to a Repository with the name 'o/r'."], http(404, {}), http(403, {}, X_Ratelimit_Remaining=7),
        LOST, [4, "", "run: gh auth login"], [1, "", "new"], [None, *GRAPHQL[1:]]))])
def test_one_reading_per_answer(gh, answer, counter, code, after):
    gh(counter=[counter])
    assert ghe.read_failure(*answer, clock=lambda: NOW) == (code, NOW + after if after else 0)


def test_event_of_8_november_the_push_stands_and_no_pr_is_made(env, gh, monkeypatch):  # noqa: F811
    monkeypatch.setattr(lp, "ensure_pr", lambda *a, **kw: ghe.ensure_pr(*a, **kw, **gh.time))
    calls, out, sha = gh([spent(3600)], [GRAPHQL]), run(env), git(env["wt"], "rev-parse", "HEAD")
    assert (out.ok, out.reason, out.sha, remote_sha(env)) == (False, "rate_limited", sha, sha)
    assert f"commit {sha} is pushed" in out.detail and calls("create") == gh.slept == []
    assert classify_failure(status="failed", error=f"rate_limited: 403 {out.detail}")["failure_class"] == "unknown"  # not the model
    _, out = gh([spent(300), NONE], [GRAPHQL, MADE]), run(env)  # the limit ends within the wait
    assert (out.ok, out.pr_number, gh.slept, len(calls("create"))) == (True, 9, [301, 61], 2)


@pytest.mark.parametrize("look,create,number,reason,creates,slept", [
    ([LOST], [MADE], None, "failed: ", 0, []), ([http(200, {})], [MADE], None, "failed: ", 0, []),
    ([http(200, [pr(3, "other")])], [MADE], None, "failed: ", 0, []), ([spent(500)], [MADE], None, "rate_limited: ", 0, [501]),
    ([NONE], [GRAPHQL], None, "rate_limited: ", 2, [61]), ([NONE], [LOST], None, "gh pr create failed", 1, []),
    ([NONE, LOST], [LOST], None, "failed: ", 1, []), ([NONE, http(200, [pr(5)])], [LOST], 5, "None", 1, []),
    ([spent(800), NONE, spent(1000)], [LOST], None, "rate_limited: ", 1, [801])])
def test_ensure_pr_creates_only_after_an_answer(gh, tmp_path, look, create, number, reason, creates, slept):
    calls, got = gh(look, create), ghe.ensure_pr(BRANCH, tmp_path, title="t", body="b", **gh.time)
    assert (got["pr_number"], len(calls("create")), gh.slept) == (number, creates, slept) and str(got["reason"]).startswith(reason)


def test_a_branch_name_is_a_value_and_a_fork_does_not_count(gh, tmp_path):
    forks = [pr(3, name := "a/b#c&d e", {"full_name": "fork/r"}), pr(4, name, None)]
    calls = gh([http(200, forks), http(200, [*forks, pr(5, name)])])
    assert [ghe.find_open_pr(name, tmp_path), ghe.find_open_pr(name, tmp_path)] == [None, 5]
    assert calls("look")[0] == "repos/{owner}/{repo}/pulls?state=open&head={owner}%3Aa%2Fb%23c%26d%20e"
