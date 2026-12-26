"""OI-3649: the obligation runner waits until a PR head is quiet, through ``run()``."""

from __future__ import annotations

import io
import json
import logging
import sqlite3
import subprocess
from contextlib import closing, redirect_stdout
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

import test_ge4c_pr_merge_obligation_golden as door
from test_gate_obligation_runner_gh_budget import OWNER_REPO, _FakeReviewGateManager, _make_state_dir, _patch_runner

import config_registry
import config_runtime
import config_store_db
import gate_obligation_runner as runner
from gate_obligations import register_obligation

KEY = "VNX_GATE_OBLIGATION_QUIET_MINUTES"
NOW = datetime(2026, 12, 26, 12, 0, tzinfo=timezone.utc)
PR, HEAD, NEW_HEAD = 77, "a" * 12, "b" * 12
_GLOBALS = ((config_runtime, "_wired_for", {}), (config_runtime, "_wire_status", None),
            (config_registry, "_db_resolver", None), (config_registry, "_default_project_id", None))
_REAL_GH_JSON = runner._gh_json
_LIMIT = "gh: API rate limit exceeded for user ID 1. (HTTP 403)"
_NO_RIGHT = "gh: Resource not accessible by personal access token (HTTP 403)"
_NUMBERS = (1, 2, 3, 4, 5)


def _ago(minutes: int) -> str:
    return (NOW - timedelta(minutes=minutes)).strftime("%Y-%m-%dT%H:%M:%SZ")


class _Gh:
    def __init__(self) -> None:
        self.head, self.dates, self.calls = HEAD, {HEAD: _ago(14)}, []
        self.number, self.branch = PR, "dispatch/q"

    def __call__(self, args, *, owner_repo=None, budget=None):
        self.calls.append(args)
        if args[0] == "api" and "/commits/" in args[-1]:
            date = self.dates.get(args[-1].rsplit("/", 1)[1])
            return None if date is None else {"commit": {"committer": {"date": date}}}
        if args[:2] == ["pr", "list"] and "all" in args:
            return [{"number": self.number, "state": "OPEN", "headRefName": self.branch, "headRefOid": self.head}]
        return []


@pytest.fixture(autouse=True)
def gh(monkeypatch, tmp_path):
    for name in (KEY, "VNX_OVERRIDE_" + KEY[4:], "VNX_PROJECT_ID"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("VNX_GLOBAL_CONFIG_FILE", str(tmp_path / "global.json"))
    for module, name, value in _GLOBALS:
        monkeypatch.setattr(module, name, value)
    fake = _Gh()
    monkeypatch.setattr(runner, "_gh_json", fake)
    monkeypatch.setattr(runner, "_utc_now", lambda: NOW)
    monkeypatch.setattr(runner, "_get_pr_head_sha_for_gate", lambda pr: fake.head)
    return fake


def _project(root, monkeypatch, gates=("codex_gate",)):
    state = _make_state_dir(root)
    paths = [register_obligation(state, dispatch_id=f"20261226-q-{gate}", gate=gate, project_id="vnx-dev",
                                 pr_number=PR) for gate in gates]
    manager = _FakeReviewGateManager(state)
    _patch_runner(monkeypatch, manager)
    return state, paths, manager


def _warnings(caplog):
    mine = [r for r in caplog.records if r.name == "gate_obligation_runner" and r.levelno == logging.WARNING]
    return [r for r in mine if "quiet wait" in r.getMessage()]


def test_young_head_is_deferred_and_nothing_is_written(tmp_path, monkeypatch, gh):
    monkeypatch.setenv(KEY, "120")
    state, paths, manager = _project(tmp_path, monkeypatch, gates=("codex_gate", "kimi_gate"))
    before = [path.read_bytes() for path in paths]
    dry = runner.run(state, write=False)["outcomes"][0]
    gh.calls.clear()
    outcome = runner.run(state)["outcomes"][0]
    assert manager.calls == [] and sum("/commits/" in c[-1] for c in gh.calls) == 1  # two reviewers, one call
    assert [path.read_bytes() for path in paths] == before
    assert outcome["deferred"] is True and dry["action"] == "would_defer"
    assert dry["detail"] == outcome["detail"]
    for part in (f"PR #{PR}", HEAD[:8], "14 minutes old", "120 minutes", KEY):
        assert part in outcome["detail"]


@pytest.mark.parametrize("age", (120, 121))
def test_quiet_head_is_reviewed(age, tmp_path, monkeypatch, gh):
    monkeypatch.setenv(KEY, "120")
    gh.dates[HEAD] = _ago(age)
    state, _, manager = _project(tmp_path, monkeypatch)
    runner.run(state)
    assert len(manager.calls) == 1


def test_pass_on_a_young_head_is_booked_at_once(tmp_path, monkeypatch, gh):
    monkeypatch.setenv(KEY, "120")
    state, (path,), manager = _project(tmp_path, monkeypatch)
    report = tmp_path / "report.md"
    report.write_text("# review\n\nNothing blocks.\n", encoding="utf-8")
    record = {"gate": "codex_gate", "pr_number": PR, "status": "pass", "commit_sha": HEAD, "blocking_findings": [],
              "dispatch_id": "another-dispatch", "contract_hash": "sha256:x", "report_path": str(report)}
    (state / "review_gates" / "results" / f"pr-{PR}-codex_gate.json").write_text(json.dumps(record), encoding="utf-8")
    runner.run(state)
    assert manager.calls == []
    assert json.loads(path.read_text(encoding="utf-8"))["status"] == "fulfilled"


@pytest.mark.parametrize("value", ("0", None))
def test_no_quiet_time_asks_no_commit(value, tmp_path, monkeypatch, gh):
    if value is not None:
        monkeypatch.setenv(KEY, value)
    state, _, manager = _project(tmp_path, monkeypatch)
    runner.run(state)
    assert len(manager.calls) == 1
    assert not any("/commits/" in c[-1] for c in gh.calls)


@pytest.mark.parametrize("date", (None, "yesterday", "2026-12-26T11:50:00", _ago(-60), 5))
def test_unreadable_date_starts_the_review_with_one_warning(date, tmp_path, monkeypatch, gh, caplog):
    monkeypatch.setenv(KEY, "120")
    gh.dates = {} if date is None else {HEAD: date}
    state, _, manager = _project(tmp_path, monkeypatch)
    runner.run(state)
    assert len(manager.calls) == 1
    assert len(_warnings(caplog)) == 1


@pytest.mark.parametrize("value", ("-1", "abc", "1.5"))
def test_unusable_value_counts_as_zero_with_one_warning(value, tmp_path, monkeypatch, gh, caplog):
    monkeypatch.setenv(KEY, value)
    state, _, manager = _project(tmp_path, monkeypatch, gates=("codex_gate", "kimi_gate"))
    runner.run(state)
    assert len(manager.calls) == 2
    assert len(_warnings(caplog)) == 1
    with pytest.raises(ValueError, match=KEY):
        config_registry.get(KEY, "vnx-dev")
    entry = config_registry.CONFIG_REGISTRY[KEY]
    assert (entry.type, entry.default, entry.scope, entry.category) == ("integer", "0", "project", "gate")
    assert entry.read_site_wired is True


def test_forced_run_does_not_wait(tmp_path, monkeypatch, gh):
    monkeypatch.setenv(KEY, "120")
    state, _, manager = _project(tmp_path, monkeypatch)
    runner.run(state, force_rerun="operator asks now", dispatch_prefix="20261226-q")
    assert len(manager.calls) == 1


def test_a_new_commit_starts_the_wait_again(tmp_path, monkeypatch, gh):
    monkeypatch.setenv(KEY, "120")
    state, _, manager = _project(tmp_path, monkeypatch)
    runner.run(state)
    gh.head, gh.dates[NEW_HEAD] = NEW_HEAD, _ago(5)
    runner.run(state)
    assert manager.calls == []
    gh.dates[NEW_HEAD] = _ago(121)
    runner.run(state)
    assert len(manager.calls) == 1


def test_merge_door_refuses_a_deferred_head(tmp_path, monkeypatch, gh):
    monkeypatch.setenv(KEY, "120")
    store = door._store(tmp_path, monkeypatch)
    door._register(store)
    door._stub_the_network(monkeypatch)
    gh.number, gh.branch, gh.head, gh.dates = door.PR, door.BRANCH, door.HEAD, {door.HEAD: _ago(14)}
    monkeypatch.setattr(runner, "_resolve_github_owner_repo", lambda state_dir: OWNER_REPO)
    assert runner.run(store["state"])["outcomes"][0]["deferred"] is True

    out = io.StringIO()
    with redirect_stdout(out):
        rc = door.pr_merge.main(["--pr", door.PR_ID, "--dry-run", "--json"])
    assert rc != door.pr_merge.EXIT_OK, out.getvalue()


def test_each_project_reads_its_own_value(tmp_path, monkeypatch, gh):
    managers = {}
    for project_id, value in (("project-a", "120"), ("project-b", "0")):
        root = tmp_path / project_id
        state, _, manager = _project(root, monkeypatch)
        (root / ".vnx-project-id").write_text(project_id, encoding="utf-8")
        with closing(sqlite3.connect(state / "runtime_coordination.db")) as conn:
            config_store_db.set_config(conn, project_id, KEY, value, actor="test")
        runner.run(state)
        managers[project_id] = manager
    assert managers["project-a"].calls == []
    assert len(managers["project-b"].calls) == 1


def _sha(number):
    return str(number) * 12


class _Cli:
    """Stand-in for the ``gh`` process, so a refusal goes through the real ``_gh_json``."""

    def __init__(self):
        self.ages = {_sha(n): 121 for n in _NUMBERS}
        self.refusal, self.refuse_from, self.commit_calls = "", 1, 0

    def __call__(self, cmd, **kwargs):
        args = cmd[1:]
        if "/commits/" in args[-1]:
            self.commit_calls += 1
            if self.refusal and self.commit_calls >= self.refuse_from:
                return subprocess.CompletedProcess(cmd, 1, "", self.refusal + "\n")
            date = _ago(self.ages[args[-1].rsplit("/", 1)[1]])
            data = {"commit": {"committer": {"date": date}}}
        elif "list" in args and "all" in args:
            data = [{"number": n, "state": "OPEN", "headRefName": f"dispatch/q{n}", "headRefOid": _sha(n)}
                    for n in _NUMBERS]
        else:
            data = []
        return subprocess.CompletedProcess(cmd, 0, json.dumps(data), "")


@pytest.fixture
def cli(monkeypatch):
    fake = _Cli()
    monkeypatch.setenv(KEY, "120")
    monkeypatch.setattr(runner, "_gh_json", _REAL_GH_JSON)
    monkeypatch.setattr(runner, "shutil", SimpleNamespace(which=lambda name: name))
    monkeypatch.setattr(runner, "subprocess", SimpleNamespace(run=fake, TimeoutExpired=subprocess.TimeoutExpired))
    monkeypatch.setattr(runner, "_get_pr_head_sha_for_gate", _sha)
    return fake


def _five(root, monkeypatch):
    state = _make_state_dir(root)
    paths = [register_obligation(state, dispatch_id=f"20261226-q{n}", gate="codex_gate", project_id="vnx-dev",
                                 pr_number=n) for n in _NUMBERS]
    manager = _FakeReviewGateManager(state)
    _patch_runner(monkeypatch, manager)
    return state, paths, manager


def _reviewed(manager):
    return [call["pr_number"] for call in manager.calls]


@pytest.mark.parametrize("refusal", (_LIMIT, "HTTP 429"))
def test_a_named_rate_limit_defers_the_refused_head_and_every_later_one(
    refusal, tmp_path, monkeypatch, cli, caplog,
):
    cli.refusal, cli.refuse_from = refusal, 2
    state, paths, manager = _five(tmp_path, monkeypatch)
    before = [path.read_bytes() for path in paths[1:]]
    summary = runner.run(state)
    assert _reviewed(manager) == [1] and cli.commit_calls == 2
    deferred = [outcome for outcome in summary["outcomes"] if outcome.get("deferred")]
    assert len(deferred) == 4
    for number, outcome in zip(_NUMBERS[1:], deferred):
        for part in (f"PR #{number}", _sha(number)[:8], "rate limit", KEY):
            assert part in outcome["detail"]
    assert [path.read_bytes() for path in paths[1:]] == before
    lines = [r.getMessage() for r in caplog.records if "lookup(s) skipped" in r.getMessage()]
    assert len(lines) == 1 and "4 lookup(s) skipped (rate limit)" in lines[0]
    assert "without a quiet wait" not in caplog.text


def test_a_403_that_names_no_limit_starts_every_review(tmp_path, monkeypatch, cli, caplog):
    cli.refusal = _NO_RIGHT
    state, _, manager = _five(tmp_path, monkeypatch)
    runner.run(state)
    assert _reviewed(manager) == list(_NUMBERS)
    warnings = [r.getMessage() for r in _warnings(caplog)]
    assert len(warnings) == 5
    for number, line in zip(_NUMBERS, warnings):
        assert _sha(number)[:8] in line


def test_the_tick_after_a_refusal_judges_each_head_on_its_own_date(tmp_path, monkeypatch, cli):
    cli.refusal, cli.refuse_from = _LIMIT, 2
    state, _, manager = _five(tmp_path, monkeypatch)
    runner.run(state)
    manager.calls.clear()
    cli.refusal, cli.ages[_sha(3)] = "", 14
    runner.run(state)
    assert [number for number in _reviewed(manager) if number != 1] == [2, 4, 5]
    assert 3 not in _reviewed(manager)


def test_forced_run_during_a_rate_limit_starts_the_review(tmp_path, monkeypatch, cli):
    cli.refusal = _LIMIT
    state, _, manager = _five(tmp_path, monkeypatch)
    runner.run(state, force_rerun="operator asks now", dispatch_prefix="20261226-q2")
    assert _reviewed(manager) == [2]


def test_dry_run_during_a_rate_limit_names_the_same_wait(tmp_path, monkeypatch, cli):
    cli.refusal = _LIMIT
    state, _, manager = _five(tmp_path, monkeypatch)
    dry = runner.run(state, write=False)["outcomes"]
    real = runner.run(state)["outcomes"]
    assert manager.calls == []
    assert [o["action"] for o in dry] == ["would_defer"] * 5
    assert [o["detail"] for o in dry] == [o["detail"] for o in real]
    assert all("rate limit" in o["detail"] for o in dry)


def test_a_limit_named_after_the_cap_becomes_the_reason():
    budget = runner._FallbackBudget(limit=0)
    assert budget.consume() is False and budget.stopped_reason == "cap"
    budget.note_rate_limit("", _LIMIT)
    assert budget.stopped_reason == "rate limit"
    assert budget.consume() is False
