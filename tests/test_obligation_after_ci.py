"""``RequiredCI.wait_text``: which required checks block a head, and when CI holds nothing back."""

from __future__ import annotations

import logging
import subprocess

import pytest

import ci_contexts
from obligation_after_ci import RequiredCI

KEY = "VNX_GATE_OBLIGATION_AFTER_CI"
PR, HEAD, NEW_HEAD = 77, "a" * 12, "b" * 12
ACTIONS, DOOR, REVIEW = 15368, ci_contexts.DOOR_APP_ID, "vnx-gate/review"
WORKFLOW = "name: CI\non: pull_request\njobs:\n  build: {name: Build}\n  lint: {name: Lint, needs: build}\n"


def _run(name, result, app=ACTIONS):
    done = result != "in_progress"
    return {"name": name, "app": {"id": app}, "status": "completed" if done else result,
            "conclusion": result if done else None}


GREEN = [_run("Build", "success"), _run("Lint", "success")]
RED, RUNNING = [_run("Build", "failure"), GREEN[1]], [GREEN[0], _run("Lint", "in_progress")]


class _CI:
    """Stand-in for the one ``gh`` call of ``ci_contexts``; an exception as an answer is raised."""

    def __init__(self):
        self.required, self.heads, self.workflows = [("Build", ACTIONS), ("Lint", ACTIONS)], {HEAD: GREEN}, []
        self.protection, self.runs_error, self.calls, self.roots = None, None, [], set()

    def __call__(self, args, project_root, timeout):
        self.calls.append(args[1])
        self.roots.add(project_root)
        answer = {"statuses": [], "workflow_runs": self.workflows, "jobs": []}
        if args[1].endswith("/protection"):
            checks = [{"context": name, "app_id": app} for name, app in self.required]
            answer = self.protection or {"required_status_checks": {"checks": checks}}
        elif "/check-runs" in args[1]:
            answer = self.runs_error or [{"check_runs": self.heads[args[1].split("/")[-2]]}]
        if isinstance(answer, Exception):
            raise answer
        return answer

    def asked(self):
        """How often the list of required checks was asked, and how often the check runs of a head."""
        return [sum(end in path for path in self.calls) for end in ("/protection", "/check-runs")]


@pytest.fixture
def ci(monkeypatch):
    fake = _CI()
    monkeypatch.setattr(ci_contexts, "_gh_json", fake)
    return fake


@pytest.fixture
def checkout(tmp_path):
    path = tmp_path / "checkout"
    (path / ".github" / "workflows").mkdir(parents=True)
    (path / ".github" / "workflows" / "ci.yml").write_text(WORKFLOW, encoding="utf-8")
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    subprocess.run(["git", "-C", str(path), "remote", "add", "origin", "https://github.com/o/r.git"], check=True)
    return path


def _warnings(caplog):
    return [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING and KEY in r.getMessage()]


@pytest.mark.parametrize("extra, runs", (
    ([], []), ([], [_run("Optional", "failure")]), ([(REVIEW, DOOR)], []),
    ([(REVIEW, DOOR)], [_run(REVIEW, "action_required", DOOR)]), ([(REVIEW, DOOR)], [_run(REVIEW, "failure", DOOR)]),
))
def test_green_waits_for_nothing_whatever_an_optional_check_or_our_own_summary_says(extra, runs, ci, checkout, caplog):
    ci.required, ci.heads[HEAD] = ci.required + extra, GREEN + runs
    assert RequiredCI(lambda: checkout).wait_text(PR, HEAD) == ""
    assert ci.asked() == [1, 1] and _warnings(caplog) == []


@pytest.mark.parametrize("required, runs, alive, part", (
    ([], RUNNING, False, "still run (Lint)"), ([], GREEN[:1], True, "still run (Lint)"),
    ([], RED[:1] + RUNNING[1:], False, "red required checks (Build): the review waits for a new head or a green rerun"),
    ([], [_run("Build", "surprise"), GREEN[1]], False, "red required checks (Build)"),
    ([], [_run("Build", None), GREEN[1]], False, "red required checks (Build)"),
    ([], [], False, "without a usable result (Build, Lint; no_run)"),
    ([(name, ACTIONS) for name in "ABCDE"], GREEN + [_run(name, "failure") for name in "ABCDE"], False,
     "(A, B, C and 2 more)"),
    ([(REVIEW, ACTIONS)], GREEN + [_run(REVIEW, "failure")], False, f"red required checks ({REVIEW})"),
    ([(REVIEW, None)], GREEN + [_run(REVIEW, "failure", DOOR)], False, f"red required checks ({REVIEW})"),
    ([(REVIEW, ACTIONS)], GREEN, False, f"({REVIEW}; unverified)"),
))
def test_a_blocking_check_is_named_with_the_pr_the_head_and_the_key(required, runs, alive, part, ci, checkout, caplog):
    ci.required, ci.heads[HEAD] = ci.required + required, runs
    ci.workflows = [{"id": 1, "name": "CI", "status": "in_progress"}] if alive else []
    text = RequiredCI(lambda: checkout).wait_text(PR, HEAD)
    assert text.startswith(f"PR #{PR} head {HEAD[:8]} has ") and text.endswith(f"({KEY})") and part in text
    assert _warnings(caplog) == []


@pytest.mark.parametrize("required", ([], [(REVIEW, DOOR)]))
def test_without_a_required_check_of_others_no_check_run_is_asked(required, ci, checkout, caplog):
    ci.required, ci.heads[HEAD] = required, RED
    assert RequiredCI(lambda: checkout).wait_text(PR, HEAD) == ""
    assert ci.asked() == [1, 0] and _warnings(caplog) == []


@pytest.mark.parametrize("field, answer", (
    ("protection", ci_contexts.CIContextsError("no access")), ("protection", ["a list"]),
    ("protection", {"required_status_checks": ["a list"]}), ("runs_error", [{"check_runs": 5}]),
    ("runs_error", ci_contexts.CIContextsError("no access")), ("runs_error", KeyError("name")),
    ("runs_error", PermissionError("checkout")),
))
def test_unreadable_ci_holds_nothing_back_and_warns_once(field, answer, ci, checkout, caplog):
    ci.heads[HEAD] = RED
    setattr(ci, field, answer)
    required_ci = RequiredCI(lambda: checkout)
    assert [required_ci.wait_text(PR, HEAD) for _ in range(2)] == ["", ""]
    assert ci.asked() == [1, 1 if field == "runs_error" else 0]
    (line,) = _warnings(caplog)
    assert "cannot be read" in line and HEAD[:8] in line


def test_the_list_is_asked_once_and_each_head_once(ci, checkout):
    ci.heads.update({HEAD: RED, NEW_HEAD: GREEN})
    required_ci = RequiredCI(lambda: checkout)
    first = required_ci.wait_text(PR, HEAD)
    assert "(Build)" in first and required_ci.wait_text(PR, HEAD) == first and ci.asked() == [1, 1]
    assert required_ci.wait_text(PR, NEW_HEAD) == "" and ci.asked() == [1, 2]


@pytest.mark.parametrize("has_checkout, head, shown, asked", ((False, HEAD, HEAD[:8], [0, 0]), (True, "", "unknown", [1, 0])))
def test_no_checkout_or_an_unknown_head_holds_nothing_back_and_warns_once(
    has_checkout, head, shown, asked, ci, checkout, caplog,
):
    ci.heads[HEAD] = RED
    required_ci = RequiredCI(lambda: checkout if has_checkout else None)
    assert [required_ci.wait_text(PR, head) for _ in range(2)] == ["", ""] and ci.asked() == asked
    (line,) = _warnings(caplog)
    assert "cannot be read" in line and f"head {shown}" in line


def test_gh_runs_in_the_folder_that_the_checkout_function_gives(ci, checkout, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    RequiredCI(lambda: checkout).wait_text(PR, HEAD)
    assert ci.roots == {checkout}
