"""The obligation runner waits for green required checks before it starts a review, through ``run()``."""

from __future__ import annotations

import json
import logging
import subprocess

import pytest

from test_gate_obligation_quiet_time import HEAD, NEW_HEAD, PR, _project, gh  # noqa: F401
from test_gate_obligation_skip_drafts import _pass_result, draft  # noqa: F401

import ci_contexts
import config_registry
import gate_obligation_runner as runner

KEY = "VNX_GATE_OBLIGATION_AFTER_CI"
ACTIONS, DOOR, REVIEW = 15368, ci_contexts.DOOR_APP_ID, "vnx-gate/review"
WORKFLOW = "name: CI\non: pull_request\njobs:\n  build: {name: Build}\n  lint: {name: Lint, needs: build}\n"
TWO = ("codex_gate", "kimi_gate")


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
        self.roots.add(str(project_root.resolve()))
        answer = {"statuses": [], "workflow_runs": self.workflows, "jobs": []}
        if args[1].endswith("/protection"):
            checks = [{"context": name, "app_id": app} for name, app in self.required]
            answer = self.protection or {"required_status_checks": {"checks": checks}}
        elif "/check-runs" in args[1]:
            answer = self.runs_error or [{"check_runs": self.heads[args[1].split("/")[-2]]}]
        if isinstance(answer, Exception):
            raise answer
        return answer


def _checkout(path):
    (path / ".github" / "workflows").mkdir(parents=True)
    (path / ".github" / "workflows" / "ci.yml").write_text(WORKFLOW, encoding="utf-8")
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    subprocess.run(["git", "-C", str(path), "remote", "add", "origin", "https://github.com/o/r.git"], check=True)
    return path


@pytest.fixture(autouse=True)
def ci(monkeypatch, tmp_path, draft):
    for name in ("VNX_OVERRIDE_" + KEY[4:], "VNX_GATE_OBLIGATION_AFTER_GATE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv(KEY, "1")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(_checkout(tmp_path / "checkout"))
    fake = _CI()
    monkeypatch.setattr(ci_contexts, "_gh_json", fake)
    return fake


def _warnings(caplog):
    return [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING and KEY in r.getMessage()]


@pytest.mark.parametrize("extra, runs", (
    ([], [_run("Optional", "failure")]), ([(REVIEW, DOOR)], []),
    ([(REVIEW, DOOR)], [_run(REVIEW, "action_required", DOOR)]), ([(REVIEW, DOOR)], [_run(REVIEW, "failure", DOOR)]),
))
def test_green_starts_whatever_an_optional_check_or_our_own_summary_says(extra, runs, tmp_path, monkeypatch, ci):
    ci.required, ci.heads[HEAD] = ci.required + extra, GREEN + runs
    state, _, manager = _project(tmp_path, monkeypatch)
    runner.run(state)
    assert len(manager.calls) == 1 and sum(f"{HEAD}/check-runs" in path for path in ci.calls) == 1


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
def test_a_blocking_check_holds_every_review_and_asks_once(required, runs, alive, part, tmp_path, monkeypatch, ci):
    ci.required, ci.heads[HEAD] = ci.required + required, runs
    ci.workflows = [{"id": 1, "name": "CI", "status": "in_progress"}] if alive else []
    state, paths, manager = _project(tmp_path, monkeypatch, gates=TWO)
    before = [path.read_bytes() for path in paths]
    dry = runner.run(state, write=False)["outcomes"]
    ci.calls.clear()
    real = runner.run(state)["outcomes"]
    assert manager.calls == [] and [path.read_bytes() for path in paths] == before
    assert [sum(end in path for path in ci.calls) for end in ("/protection", "/check-runs")] == [1, 1]
    assert [o["detail"] for o in dry] == [o["detail"] for o in real] and all(o["deferred"] for o in real)
    assert all(text in real[0]["detail"] for text in (f"PR #{PR}", HEAD[:8], KEY, part))


def test_a_hundred_ticks_count_no_attempt_and_green_then_starts(tmp_path, monkeypatch, ci):
    """100 is far above the attempt cap, so a counted attempt would have escalated."""
    ci.heads[HEAD] = RUNNING
    state, (path,), manager = _project(tmp_path, monkeypatch)
    before = path.read_bytes()
    for _ in range(100):
        runner.run(state)
    assert manager.calls == [] and path.read_bytes() == before
    ci.heads[HEAD] = GREEN
    runner.run(state)
    assert len(manager.calls) == 1


@pytest.mark.parametrize("value, gate, warned", (
    ("0", "codex_gate", 0), (None, "codex_gate", 0), ("maybe", "codex_gate", 1), ("1", "ci_gate", 0)))
def test_off_unusable_or_no_review_peer_asks_nothing(value, gate, warned, tmp_path, monkeypatch, ci, caplog):
    monkeypatch.delenv(KEY) if value is None else monkeypatch.setenv(KEY, value)
    ci.heads[HEAD] = RED
    state, _, manager = _project(tmp_path, monkeypatch, gates=(gate,))
    runner.run(state)
    assert len(manager.calls) == 1 and ci.calls == [] and len(_warnings(caplog)) == warned
    entry = config_registry.CONFIG_REGISTRY[KEY]
    assert (entry.type, entry.default, entry.scope, entry.requires_approval) == ("bool", "0", "project", False)


@pytest.mark.parametrize("field, answer, warned", (
    ("required", [], 0), ("required", [(REVIEW, DOOR)], 0),
    ("protection", ci_contexts.CIContextsError("no access"), 1), ("protection", ["a list"], 1),
    ("protection", {"required_status_checks": ["a list"]}, 1), ("runs_error", [{"check_runs": 5}], 1),
    ("runs_error", ci_contexts.CIContextsError("no access"), 1), ("runs_error", KeyError("name"), 1),
    ("runs_error", PermissionError("checkout"), 1),
))
def test_no_required_checks_or_unreadable_ci_hold_nothing_back(
    field, answer, warned, tmp_path, monkeypatch, ci, caplog,
):
    ci.heads[HEAD] = RED
    setattr(ci, field, answer)
    state, _, manager = _project(tmp_path, monkeypatch, gates=TWO)
    runner.run(state)
    assert len(manager.calls) == 2 and len(ci.calls) == (2 if field == "runs_error" else 1)
    lines = _warnings(caplog)
    assert len(lines) == warned and all("cannot be read" in line and HEAD[:8] in line for line in lines)


def test_a_forced_run_starts_and_names_what_it_went_over(tmp_path, monkeypatch, ci):
    ci.heads[HEAD] = RED
    state, _, manager = _project(tmp_path, monkeypatch)
    outcome = runner.run(state, force_rerun="operator asks now", dispatch_prefix="20261226-q")["outcomes"][0]
    assert len(manager.calls) == 1 and outcome["forced_over"] == "ci_wait"


def test_the_order_is_draft_quiet_time_ci_other_gate(tmp_path, monkeypatch, ci, draft):
    """The free questions go first, and a red head needs a new commit before any other gate matters."""
    for name, value in (("SKIP_DRAFTS", "1"), ("QUIET_MINUTES", "120"), ("AFTER_GATE", "claude_gate")):
        monkeypatch.setenv(f"VNX_GATE_OBLIGATION_{name}", value)
    ci.heads[HEAD] = RED
    state, _, manager = _project(tmp_path, monkeypatch)
    assert "is a draft" in runner.run(state)["outcomes"][0]["detail"]
    draft.draft = False
    assert "QUIET_MINUTES" in runner.run(state)["outcomes"][0]["detail"] and ci.calls == []
    monkeypatch.setenv("VNX_GATE_OBLIGATION_QUIET_MINUTES", "0")
    assert KEY in runner.run(state)["outcomes"][0]["detail"]
    ci.heads[HEAD] = GREEN
    assert "AFTER_GATE" in runner.run(state)["outcomes"][0]["detail"] and manager.calls == []


def test_a_late_launch_asks_about_the_head_it_reads_again(tmp_path, monkeypatch, ci):
    ci.heads[NEW_HEAD] = RED
    monkeypatch.setattr(runner._GithubSnapshot, "prs_age_seconds", lambda self: 3600)
    monkeypatch.setattr(runner, "_get_pr_head_sha_for_gate", lambda pr: NEW_HEAD)
    state, (path,), manager = _project(tmp_path, monkeypatch)
    before = path.read_bytes()
    outcome = runner.run(state)["outcomes"][0]
    assert manager.calls == [] and path.read_bytes() == before
    assert outcome["deferred"] is True and NEW_HEAD[:8] in outcome["detail"]


def test_it_asks_in_the_registered_checkout_and_not_about_a_booked_verdict(tmp_path, monkeypatch, ci):
    own = _checkout(tmp_path / "registered")
    (tmp_path / ".vnx").mkdir()
    (tmp_path / ".vnx" / "projects.json").write_text(
        json.dumps({"projects": [{"project_id": "project-a", "path": str(own)}]}), encoding="utf-8")
    (tmp_path / ".vnx-project-id").write_text("project-a", encoding="utf-8")
    ci.heads[HEAD] = RED
    state, (path,), manager = _project(tmp_path, monkeypatch)
    runner.run(state)
    assert ci.roots == {str(own.resolve())}
    ci.calls.clear()
    _pass_result(state, tmp_path)
    runner.run(state)
    assert json.loads(path.read_text(encoding="utf-8"))["status"] == "fulfilled"
    assert manager.calls == [] and ci.calls == []
