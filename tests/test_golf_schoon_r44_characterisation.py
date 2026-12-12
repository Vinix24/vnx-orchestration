"""Golf schoon R44 (dlv-d4eb492ff32e): pin pre_merge_gate.check_ci_workflow
(return values, order and arguments of external calls)."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR / "lib"))
sys.path.insert(0, str(SCRIPTS_DIR))

_spec = importlib.util.spec_from_file_location("pre_merge_gate_r44_char", SCRIPTS_DIR / "pre_merge_gate.py")
PMG = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(PMG)
SKIP = PMG.SKIPPED_UNVERIFIED


# ---------------------------------------------------------------------------
# pre_merge_gate.py::check_ci_workflow — in process, only git/gh/forge patched
# ---------------------------------------------------------------------------

@pytest.fixture
def gate(monkeypatch):
    def _install(*responses, fetch=(None, "")):
        calls, fetches, queue = [], [], list(responses)

        def _run(cmd, **kwargs):
            calls.append((list(cmd), kwargs))
            resp = queue.pop(0)
            if isinstance(resp, BaseException):
                raise resp
            return subprocess.CompletedProcess(cmd, *resp)

        monkeypatch.setattr(PMG.subprocess, "run", _run)
        monkeypatch.setattr(PMG, "fetch_ci_workflow_from_main",
                            lambda project_root, **kw: fetches.append(project_root) or fetch)
        return calls, fetches

    return _install


def _skip(detail):
    return {"check": "ci_workflow", "status": SKIP, "detail": detail, "ci_conclusion": None, "ci_ran_on_sha": False}


SHA = "abcdef1234567890"
P = Path("/p")
GIT_KW = {"cwd": "/p", "capture_output": True, "text": True, "timeout": 10}
GH_KW = dict(GIT_KW, timeout=15)
GIT_HEAD, GIT_BRANCH = ["git", "rev-parse", "HEAD"], ["git", "rev-parse", "--abbrev-ref", "HEAD"]
_FAILS = [(1, "", "x"), FileNotFoundError(), subprocess.TimeoutExpired("git", 10)]


def _gh(branch, wf):
    return ["gh", "run", "list", "--branch", branch, "--workflow", wf, "--limit", "10",
            "--json", "conclusion,headSha,status,databaseId"]


def test_ci_workflow_error_reading_main(gate):
    calls, fetches = gate(fetch=(None, "404 boom"))
    assert PMG.check_ci_workflow(P) == _skip(
        "could not read the project's branch_protection.yaml on main (404 boom); CI workflow could not be verified")
    assert (calls, fetches) == ([], [P])


@pytest.mark.parametrize("resp", _FAILS)
def test_ci_head_sha_unresolved(gate, resp):
    calls, _ = gate(resp)
    assert PMG.check_ci_workflow(P) == _skip("could not resolve HEAD SHA — CI workflow could not be verified")
    assert calls == [(GIT_HEAD, GIT_KW)]


@pytest.mark.parametrize("resp", _FAILS)
def test_ci_branch_unresolved(gate, resp):
    calls, _ = gate((0, SHA + "\n", ""), resp)
    assert PMG.check_ci_workflow(P) == _skip("could not resolve branch name — CI workflow could not be verified")
    assert calls == [(GIT_HEAD, GIT_KW), (GIT_BRANCH, GIT_KW)]


@pytest.mark.parametrize("resp,detail", [
    (FileNotFoundError(), "gh CLI not available — CI workflow could not be verified"),
    (subprocess.TimeoutExpired("gh", 15), "gh CLI not available — CI workflow could not be verified"),
    ((1, "", "  " + "e" * 200), "gh run list failed for workflow 'W' — CI workflow could not be verified: " + "e" * 120),
    ((1, "", None), "gh run list failed for workflow 'W' — CI workflow could not be verified: "),
    ((0, "not json", ""), "gh output unparseable — CI workflow could not be verified"),
])
def test_ci_gh_unverifiable(gate, resp, detail):
    calls, fetches = gate(resp, fetch=(None, "would fail"))
    assert PMG.check_ci_workflow(P, branch="b", head_sha=SHA, workflow_name="W") == _skip(detail)
    assert (calls, fetches) == ([(_gh("b", "W"), GH_KW)], [])


def test_ci_success_on_sha_resolves_from_git_and_project_workflow(gate):
    runs = [{"headSha": "zzz", "conclusion": "failure", "databaseId": 1},
            {"headSha": SHA, "conclusion": "success", "databaseId": 42},
            {"headSha": SHA, "conclusion": "failure", "databaseId": 43}]
    calls, fetches = gate((0, SHA + "\n", ""), (0, "feat/x\n", ""), (0, json.dumps(runs), ""), fetch=("Proj CI", ""))
    assert PMG.check_ci_workflow(P) == {
        "check": "ci_workflow", "status": "GO", "detail": "Proj CI succeeded on abcdef123456 (run 42)",
        "ci_conclusion": "success", "ci_ran_on_sha": True, "ci_head_sha": SHA, "ci_run_id": 42}
    assert calls == [(GIT_HEAD, GIT_KW), (GIT_BRANCH, GIT_KW), (_gh("feat/x", "Proj CI"), GH_KW)]
    assert fetches == [P]


@pytest.mark.parametrize("conclusion,shown", [("failure", "failure"), (None, ""), ("", "")])
def test_ci_non_success_on_sha_holds(gate, conclusion, shown):
    gate((0, json.dumps([{"headSha": SHA, "conclusion": conclusion, "databaseId": 7}]), ""))
    assert PMG.check_ci_workflow(P, branch="b", head_sha=SHA, workflow_name="W") == {
        "check": "ci_workflow", "status": "HOLD",
        "detail": f"W conclusion is '{shown}' on abcdef123456 (run 7) — must be 'success'",
        "ci_conclusion": shown, "ci_ran_on_sha": True, "ci_head_sha": SHA, "ci_run_id": 7}


@pytest.mark.parametrize("latest,sha,concl", [
    ({"headSha": "1234567890abcdef99", "conclusion": "success"}, "1234567890ab", "success"),
    ({"headSha": None, "conclusion": None}, "", "unknown"),
])
def test_ci_ran_on_other_sha_holds(gate, latest, sha, concl):
    gate((0, json.dumps([latest, {"headSha": "other"}]), ""))
    assert PMG.check_ci_workflow(P, branch="b", head_sha=SHA, workflow_name="W") == {
        "check": "ci_workflow", "status": "HOLD",
        "detail": (f"W has NOT run on HEAD (abcdef123456). Latest run on branch 'b' was on {sha} "
                   f"(conclusion: {concl}). The PR may show green checks from a prior run — re-run CI."),
        "ci_conclusion": None, "ci_ran_on_sha": False, "ci_head_sha": SHA, "ci_latest_run_sha": sha}


def test_ci_never_ran_holds_and_ignores_the_deleted_env_workflow_name(gate, monkeypatch):
    calls, fetches = gate((0, "[]", ""))
    monkeypatch.setenv("VNX_CI_WORKFLOW_NAME", "Env CI")
    assert PMG.check_ci_workflow(P, branch="b", head_sha=SHA) == {
        "check": "ci_workflow", "status": "HOLD",
        "detail": ("VNX CI has NEVER run on branch 'b'. No runs found for HEAD abcdef123456. PR checks may "
                   "show green from other workflows — this is the 'green-lie' that OI-931 guards against."),
        "ci_conclusion": None, "ci_ran_on_sha": False, "ci_head_sha": SHA}
    assert (calls, fetches) == ([(_gh("b", "VNX CI"), GH_KW)], [P])
