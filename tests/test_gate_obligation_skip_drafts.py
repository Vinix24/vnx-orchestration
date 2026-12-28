"""The obligation runner leaves a draft PR alone until it is ready, through ``run()``."""

from __future__ import annotations

import io
import json
import logging
import sqlite3
from contextlib import closing, redirect_stdout
from datetime import timedelta

import pytest

import test_ge4c_pr_merge_obligation_golden as door
from test_gate_obligation_quiet_time import HEAD, NOW, PR, _ago, _project, gh  # noqa: F401
from test_gate_obligation_runner_gh_budget import OWNER_REPO

import config_registry
import config_store_db
import gate_obligation_runner as runner

KEY = "VNX_GATE_OBLIGATION_SKIP_DRAFTS"
QUIET = "VNX_GATE_OBLIGATION_QUIET_MINUTES"
_MISSING = object()


@pytest.fixture(autouse=True)
def draft(gh, monkeypatch):
    """The quiet-time ``gh`` stand-in, with ``isDraft`` on its rows."""
    for name in (KEY, "VNX_OVERRIDE_" + KEY[4:]):
        monkeypatch.delenv(name, raising=False)
    gh.draft, gh.listed = True, True

    def call(args, *, owner_repo=None, budget=None):
        if args[:2] == ["pr", "view"]:
            gh.calls.append(args)
            return {"state": "OPEN", "headRefName": gh.branch, "headRefOid": gh.head}
        data = gh(args, owner_repo=owner_repo, budget=budget)
        if args[:2] == ["pr", "list"] and "all" in args:
            if not gh.listed:
                return []
            if gh.draft is not _MISSING:
                data[0]["isDraft"] = gh.draft
        return data

    monkeypatch.setattr(runner, "_gh_json", call)
    return gh


def _pass_result(state, tmp_path):
    report = tmp_path / "report.md"
    report.write_text("# review\n\nNothing blocks.\n", encoding="utf-8")
    record = {"gate": "codex_gate", "pr_number": PR, "status": "pass", "commit_sha": HEAD, "blocking_findings": [],
              "dispatch_id": "another-dispatch", "contract_hash": "sha256:x", "report_path": str(report)}
    (state / "review_gates" / "results" / f"pr-{PR}-codex_gate.json").write_text(json.dumps(record), encoding="utf-8")


def test_a_draft_is_deferred_for_every_gate_and_nothing_is_written(tmp_path, monkeypatch, draft):
    monkeypatch.setenv(KEY, "1")
    state, paths, manager = _project(tmp_path, monkeypatch, gates=("codex_gate", "kimi_gate"))
    before = [path.read_bytes() for path in paths]
    dry = runner.run(state, write=False)["outcomes"]
    real = runner.run(state)["outcomes"]
    assert manager.calls == [] and [path.read_bytes() for path in paths] == before
    assert not [p for sub in ("requests", "results") for p in (state / "review_gates" / sub).rglob("*") if p.is_file()]
    assert [o["action"] for o in dry] == ["would_defer"] * 2
    assert [o["detail"] for o in dry] == [o["detail"] for o in real]
    for part in (f"PR #{PR}", HEAD[:8], "draft", f"gh pr ready {PR}", KEY):
        assert part in real[0]["detail"]
    assert all(o["deferred"] is True for o in real)


def test_a_long_wait_never_ends_and_the_ready_head_is_reviewed(tmp_path, monkeypatch, draft):
    monkeypatch.setenv(KEY, "1")
    state, (path,), manager = _project(tmp_path, monkeypatch)
    record = json.loads(path.read_text(encoding="utf-8"))
    path.write_text(json.dumps({**record, "declared_at": "2020-01-01T00:00:00Z"}), encoding="utf-8")
    before = path.read_bytes()
    monkeypatch.setattr(runner, "_utc_now", lambda: NOW + timedelta(days=4000))
    # more ticks than the attempt cap, so a counted attempt would have escalated
    for _ in range(runner._UNRESOLVABLE_ESCALATION_ATTEMPTS + 3):
        runner.run(state)
    assert manager.calls == [] and path.read_bytes() == before
    draft.draft = False
    runner.run(state)
    assert len(manager.calls) == 1


@pytest.mark.parametrize("value", (False, _MISSING, None, "true", 1))
def test_only_an_exact_true_waits(value, tmp_path, monkeypatch, draft):
    """Guards old behaviour: anything but ``True`` starts the review."""
    monkeypatch.setenv(KEY, "1")
    draft.draft = value
    state, _, manager = _project(tmp_path, monkeypatch)
    runner.run(state)
    assert len(manager.calls) == 1


def test_a_pr_the_snapshot_does_not_hold_is_reviewed(tmp_path, monkeypatch, draft):
    """Guards old behaviour: no row is no proof of a draft."""
    monkeypatch.setenv(KEY, "1")
    draft.listed = False
    state, _, manager = _project(tmp_path, monkeypatch)
    runner.run(state)
    assert len(manager.calls) == 1


@pytest.mark.parametrize("value", (None, "0"))
def test_switch_off_reviews_a_draft(value, tmp_path, monkeypatch, draft):
    if value is not None:
        monkeypatch.setenv(KEY, value)
    state, _, manager = _project(tmp_path, monkeypatch)
    runner.run(state)
    assert len(manager.calls) == 1
    assert any("headRefOid,isDraft" in part for call in draft.calls for part in call)


def test_unusable_value_reviews_with_one_warning(tmp_path, monkeypatch, draft, caplog):
    monkeypatch.setenv(KEY, "maybe")
    state, _, manager = _project(tmp_path, monkeypatch, gates=("codex_gate", "kimi_gate"))
    runner.run(state)
    assert len(manager.calls) == 2
    lines = [r for r in caplog.records if r.levelno == logging.WARNING and KEY in r.getMessage()]
    assert len(lines) == 1
    entry = config_registry.CONFIG_REGISTRY[KEY]
    assert (entry.type, entry.default, entry.scope, entry.read_site_wired) == ("bool", "0", "project", True)


def test_both_keys_a_draft_waits_then_the_quiet_time(tmp_path, monkeypatch, draft):
    monkeypatch.setenv(KEY, "1")
    monkeypatch.setenv(QUIET, "120")
    state, _, manager = _project(tmp_path, monkeypatch)
    assert "is a draft" in runner.run(state)["outcomes"][0]["detail"]
    draft.draft = False
    assert QUIET in runner.run(state)["outcomes"][0]["detail"]
    draft.dates[HEAD] = _ago(121)
    runner.run(state)
    assert len(manager.calls) == 1


def test_forced_run_reviews_a_draft_and_names_what_it_went_over(tmp_path, monkeypatch, draft):
    monkeypatch.setenv(KEY, "1")
    state, _, manager = _project(tmp_path, monkeypatch)
    outcome = runner.run(state, force_rerun="operator asks now", dispatch_prefix="20261226-q")["outcomes"][0]
    assert len(manager.calls) == 1
    assert outcome["forced_over"] == "draft_wait"


def test_merge_door_refuses_a_head_deferred_as_a_draft(tmp_path, monkeypatch, draft):
    monkeypatch.setenv(KEY, "1")
    store = door._store(tmp_path, monkeypatch)
    door._register(store)
    door._stub_the_network(monkeypatch)
    draft.number, draft.branch, draft.head = door.PR, door.BRANCH, door.HEAD
    monkeypatch.setattr(runner, "_resolve_github_owner_repo", lambda state_dir: OWNER_REPO)
    assert runner.run(store["state"])["outcomes"][0]["deferred"] is True
    for still_draft in (True, False):  # marked ready, the review not there yet
        draft.draft = still_draft
        out = io.StringIO()
        with redirect_stdout(out):
            rc = door.pr_merge.main(["--pr", door.PR_ID, "--dry-run", "--json"])
        assert rc != door.pr_merge.EXIT_OK, out.getvalue()


def test_a_booked_pass_is_booked_on_a_draft_and_stays(tmp_path, monkeypatch, draft):
    """Guards old behaviour: the switch only holds back the start of a review."""
    monkeypatch.setenv(KEY, "1")
    state, (path,), manager = _project(tmp_path, monkeypatch)
    _pass_result(state, tmp_path)
    runner.run(state)
    booked = path.read_bytes()
    assert json.loads(booked)["status"] == "fulfilled"
    draft.draft = False
    runner.run(state)
    draft.draft = True
    runner.run(state)
    assert manager.calls == [] and path.read_bytes() == booked


def test_a_takeover_starts_no_review_of_a_draft(tmp_path, monkeypatch, draft):
    monkeypatch.setenv(KEY, "1")
    state, _, manager = _project(tmp_path, monkeypatch)
    record = {"gate": "codex_gate", "pr_number": PR, "status": "not_executable",
              "reason": "provider_not_installed", "commit_sha": HEAD}
    (state / "review_gates" / "results" / f"pr-{PR}-codex_gate.json").write_text(json.dumps(record), encoding="utf-8")
    assert runner.run(state)["outcomes"][0]["deferred"] is True
    assert manager.calls == []


def test_each_project_reads_its_own_value(tmp_path, monkeypatch, draft):
    managers = {}
    for project_id, value in (("project-a", "1"), ("project-b", "0")):
        root = tmp_path / project_id
        state, _, manager = _project(root, monkeypatch)
        (root / ".vnx-project-id").write_text(project_id, encoding="utf-8")
        with closing(sqlite3.connect(state / "runtime_coordination.db")) as conn:
            config_store_db.set_config(conn, project_id, KEY, value, actor="test")
        runner.run(state)
        managers[project_id] = manager
    assert managers["project-a"].calls == []
    assert len(managers["project-b"].calls) == 1
