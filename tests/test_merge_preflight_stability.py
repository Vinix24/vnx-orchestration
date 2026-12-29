"""The ``test_stability`` preflight (ADR-129), through the merge door with the answers of ``gh`` replaced."""
import shutil
from datetime import datetime, timezone
from pathlib import Path

import pytest
from test_pr_merge_door_permit import SHA, _merged, _refusal, _run, door  # noqa: F401  (puts scripts/ and scripts/lib on sys.path)

import ci_contexts
import pr_merge
from override_traces import collect_overrides

KEY, NAME, OLDER, ROOT = "VNX_TEST_STABILITY_MODE", "Test stability", "e" * 40, Path(__file__).resolve().parents[1]
RED, RUNNING, MISSING = ("stability_red", "read the summary"), ("stability_running", "wait until"), ("stability_missing", "closing and opening")
DONE, ALIVE = ({"id": 1, "name": NAME, "status": status, "conclusion": None} for status in ("completed", "queued"))


def check(conclusion="success", status="completed", name=NAME, app=15368):
    return {"name": name, "status": status, "conclusion": conclusion, "app": {"id": app}, "started_at": "2026-12-29T10:00:00Z"}


@pytest.fixture
def github(door, tmp_path, monkeypatch):
    """What GitHub holds per commit, an older green one included; mode ``require``, and the real workflow file."""
    door.checks, door.jobs = {SHA: [check()], OLDER: [check()]}, {SHA: [DONE], OLDER: [DONE]}
    door.forget = lambda: [path.unlink() for path in door.ledger.parent.iterdir() if path.is_file()]  # the ledger and its cache of seen receipts

    def answer(args, root, timeout):
        if door.checks is None:
            raise ci_contexts.CIContextsError("gh api failed")
        sha = next((sha for sha in (SHA, OLDER) if sha in args[1]), None)
        if "/check-runs" in args[1]:
            return [{"check_runs": door.checks[sha] if "filter=all" in args[1] else door.checks[sha][-1:]}]  # as GitHub: else the last attempt only
        return {"statuses": [], "jobs": [], "workflow_runs": door.jobs.get(sha)}

    monkeypatch.setattr(ci_contexts, "_gh_json", answer)
    monkeypatch.setenv(KEY, "require")
    shutil.copytree(ROOT / ".github" / "workflows", tmp_path / "target" / ".github" / "workflows")
    return door


def record(receipt):
    return next((gate for gate in receipt["preflight_gates"] if gate["gate"] == "test_stability"), {})


def refused(github, code, *flags):
    merges = []
    github.merge = lambda: merges.append(1) or (True, "")
    assert _run(*flags) == 1 and merges == github.receipts("pr_merged") == github.of("POST") == []
    receipt = _refusal(github)
    github.forget()
    assert (receipt["refused_by"], record(receipt)["reason_code"], record(receipt)["verdict"]) == ("test_stability", code, "NO-GO")
    return record(receipt)


@pytest.mark.parametrize("checks", [[check()], [check("cancelled"), check()], [check(), check("cancelled")]])
def test_only_success_merges_and_a_cancelled_run_beside_it_does_not_count(github, checks):
    github.checks[SHA] = checks
    assert _run() == 0
    gates = _merged(github)["preflight_gates"]
    assert [gates[3][key] for key in ("gate", "verdict", "reason_code", "mode", "head_sha")] == ["test_stability", "GO", "", "require", SHA]
    github.forget()
    assert _run("--override-stability", "just in case") == 0
    assert [record(_merged(github))[key] for key in ("overridden", "override_unnecessary", "override_reason")] == [False, True, None]


@pytest.mark.parametrize("answer, checks, runs", [
    *[(RED, [check(word)], [DONE]) for word in ("failure", "skipped", "neutral", "cancelled", None, "odd")],
    (RED, [check("failure"), check()], [DONE]), (RED, [check(), check("skipped")], [DONE]),
    (RUNNING, [check(None, "in_progress")], [DONE]), (RUNNING, [check(None, None)], [DONE]), (RUNNING, [], [ALIVE]),
    (RUNNING, [check("cancelled")], [DONE, ALIVE]), (RUNNING, [check()], [ALIVE]),
    (MISSING, [], []), (MISSING, [], [DONE]), (MISSING, [check(app=999)], [DONE]), (MISSING, [check(name=f"{NAME} (advice)")], [DONE])])
def test_all_else_on_the_head_refuses_and_says_what_to_do(github, answer, checks, runs):
    github.checks[SHA], github.jobs[SHA] = checks, runs
    assert answer[1] in refused(github, answer[0])["message"]


def test_what_cannot_be_read_or_is_unknown_is_unreadable(github, monkeypatch):
    github.checks = None
    assert "CIContextsError: gh api failed" in refused(github, "stability_unreadable")["message"]
    for states in ([], [ci_contexts.ContextState(NAME, "odd", "")], [ci_contexts.ContextState(NAME, "passed", "no conclusion")]):
        monkeypatch.setattr(ci_contexts, "evaluate_commit", lambda *a, **k: states)
        refused(github, "stability_unreadable")


def test_only_its_own_override_with_a_reason_opens_it(github):
    github.checks[SHA] = [check("failure")]
    for flag in ("--override-reason", "--override-main", "--allow-weaken"):
        refused(github, "stability_red", flag, "please")
    assert "needs a non-empty reason" in refused(github, "stability_red", "--override-stability", " ")["message"]
    assert _run("--override-stability", "known flake") == 0
    seen = record(_merged(github))
    assert (seen["overridden"], seen["override_reason"], seen["reason_code"]) == (True, "known flake", "stability_red")
    (line,) = collect_overrides(github.ledger.parent, cutoff=datetime(2000, 1, 1, tzinfo=timezone.utc), project_id="")["lines"]
    assert line["lock"] == "test_stability" and "known flake" in line["reason"]


def test_warn_merges_with_the_code_on_the_record(github, monkeypatch, capsys):
    monkeypatch.setenv(KEY, "warn")
    github.checks[SHA] = []
    assert _run() == 0 and "WARN stability_missing" in capsys.readouterr().err
    assert [record(_merged(github))[key] for key in ("verdict", "reason_code", "mode", "overridden")] == ["GO", "stability_missing", "warn", False]


@pytest.mark.parametrize("value", ["off", None])
def test_off_is_the_default_and_makes_no_call(github, monkeypatch, value):
    monkeypatch.setenv(KEY, value) if value else monkeypatch.delenv(KEY)
    monkeypatch.setattr(ci_contexts, "_gh_json", lambda *a: pytest.fail("mode off looks at nothing"))
    assert _run() == 0 and record(_merged(github)) == {} and "scripts/lib/merge_preflight_stability.py" in pr_merge._DOOR_INTEGRITY_PATHS


def test_an_unknown_value_and_an_unreadable_store_count_as_require(github, monkeypatch):
    github.checks[SHA] = [check("failure")]
    monkeypatch.setenv(KEY, "Warn")
    assert "unknown value 'Warn': read as require" in refused(github, "stability_red")["mode_note"]
    monkeypatch.setenv(KEY, "off")
    monkeypatch.setattr(pr_merge, "active_store", lambda: (github.ledger.parent, "p1"))
    monkeypatch.setattr("config_store_db.make_db_resolver", lambda *a, **k: lambda project, key: 1 / 0 if key == KEY else None)
    assert "cannot be read (project_config_error): read as require" in refused(github, "stability_red")["mode_note"]
