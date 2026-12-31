"""ADR-119 V-7 part 1: the start and end line of a dispatch say who, for which track, with which model.

Every line goes through the public path (``begin``, ``finalize_lane_exit``, ``sweep``, ``report_line``) into a
real ledger under ``tmp_path``. The environment names another parent wherever a line could pick one up.
"""
from __future__ import annotations

import json
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "scripts" / "lib"), str(ROOT / "scripts")]

import dispatch_cancel  # noqa: E402
import dispatch_envelope  # noqa: E402
import dispatch_exit  # noqa: E402
import dispatch_lifecycle as lifecycle  # noqa: E402
import dispatch_start  # noqa: E402
import event_store  # noqa: E402
import lane_publication  # noqa: E402
import learning_loop  # noqa: E402
import link_sessions_dispatches  # noqa: E402
import permission_account_dirs  # noqa: E402
import pr_enforcement  # noqa: E402
import receipt_schema  # noqa: E402
import report_lifecycle_mode  # noqa: E402
import review_vendor  # noqa: E402
import rework_metrics  # noqa: E402
import stop_conditions  # noqa: E402
from append_receipt_internals import payload  # noqa: E402
from append_receipt_internals.lifecycle import (  # noqa: E402
    build_end_intent, end_intent_path, prepare_end_line, write_end_intent)
from envelope_types import _AdapterResult  # noqa: E402

PROJECT, DISPATCH, SESSION = "vnx-dev", "dlv-a", "0f3c2a1e-5b6d-4c7e-8f90-a1b2c3d4e5f6"
KEY = {"project_id": PROJECT, "dispatch_id": DISPATCH, "attempt": 1}
START, LATER = "2026-11-01T10:00:00Z", datetime(2026, 11, 1, 10, tzinfo=timezone.utc) + timedelta(days=2)
IDENTITY = {"track_id": "audit-spoor", "parent_dispatch": "dlv-parent-a", "provider": "claude",
            "model": "claude-opus-5-6", "task_class": "01_code_generation", "tier_from": "low", "tier_to": "high"}
CHAIN = ("parent_dispatch", "task_class", "tier_from", "tier_to")
FULL = {**IDENTITY, "role": "backend-developer", "model": "opus-5-6", "model_raw": "claude-opus-5-6"}
NOTHING = {"track_id": "no-track:not-recorded", "parent_dispatch": "unknown", "role": "backend-developer",
           "provider": "unknown", "model": "unknown", "model_raw": "unknown"}
BLOCK = {*FULL, "model_unresolved", "model_source", "pushed"}


@pytest.fixture(autouse=True)
def store(tmp_path, monkeypatch):
    """A state dir, and an environment that names the chain link of another dispatch."""
    real = payload.append_receipt_payload
    monkeypatch.setattr("governance_receipts.append_receipt_payload",
                        lambda receipt, **kw: real(receipt, **{"skip_enrichment": True, **kw}))
    monkeypatch.setattr(payload.facade, "_emit_dispatch_register", lambda receipt: False)
    monkeypatch.setattr(dispatch_start, "process_started_at", lambda pid: "Mon Nov  3 10:00:00 2026")
    monkeypatch.setattr(lifecycle, "liveness", lambda *_a: (lifecycle.LIVENESS_DEAD, None))
    monkeypatch.setenv("VNX_LEDGER_LIFECYCLE", "1")
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    for (name, _field), value in zip(payload._CHAIN_LINK_ENV_FIELDS, ("dlv-parent-b", "class-b", "from-b", "to-b")):
        monkeypatch.setenv(name, value)
    (tmp_path / "state").mkdir()
    return tmp_path / "state"


def begin(store, **kwargs):
    spec = store.parent / "dispatch-spec.json"
    spec.write_text("{}")
    with patch.object(dispatch_start, "_now", lambda: START):
        return dispatch_start.begin(project_id=PROJECT, dispatch_id=DISPATCH, role="backend-developer", base_sha="b1",
                                    spec_file=spec, target_slot="ephemeral", state_dir=store, **kwargs)


def lines(store, kind):
    raw = (store / "t0_receipts.ndjson").read_text().splitlines()
    return [line for line in map(json.loads, raw) if line["event_type"] == kind]


def block(line):
    return {name: value for name, value in line.items() if name in BLOCK}


def end(store, handover, **result):
    result = SimpleNamespace(**{"session_id": "s", "timed_out": False, **result})
    dispatch_exit.finalize_lane_exit(handover, state_dir=store, status="success", result=result)
    return lines(store, "dispatch_finished")[-1]


def test_every_field_goes_from_the_door_to_the_end_line(store):
    handover = begin(store, identity=IDENTITY)
    assert block(lines(store, "dispatch_started")[0]) == FULL
    assert block(end(store, handover, pushed=True)) == {**FULL, "model_source": "planned", "pushed": True}


def test_an_identity_without_values_takes_nothing_from_the_environment(store):
    handover = begin(store, identity={})
    start = {**NOTHING, "track_id": "no-track:none-given", "parent_dispatch": "none"}
    assert block(lines(store, "dispatch_started")[0]) == start
    line = end(store, handover)
    assert block(line) == {**start, "model_source": "planned", "pushed": "unknown"}
    assert "observability_tier" not in line  # an unknown provider has none


@pytest.mark.parametrize("identity", [None, ["no", "mapping"]])
def test_a_door_that_passes_nothing_keeps_the_start_line_of_today(store, identity):
    handover = begin(store, **({} if identity is None else {"identity": identity}))
    link = {"parent_dispatch": "dlv-parent-b", "task_class": "class-b", "tier_from": "from-b", "tier_to": "to-b"}
    assert block(lines(store, "dispatch_started")[0]) == {"role": "backend-developer", **link}
    assert block(end(store, handover)) == {**NOTHING, **link, "model_source": "planned", "pushed": "unknown"}


def _seed_start(store, monkeypatch, **fields):
    """The start line of A as A's own door wrote it, before the environment named B."""
    with monkeypatch.context() as own:
        for name, _field in payload._CHAIN_LINK_ENV_FIELDS:
            own.delenv(name)
        payload.append_receipt_payload({
            "timestamp": START, "event_type": "dispatch_started", **KEY, "role": "backend-developer", "base_sha": "b1",
            "spec_sha256": "0", "lifecycle_mode": "v3", "door_pid": 1, "door_started_at": "x", "requested_by": "t",
            **fields}, receipts_file=str(store / "t0_receipts.ndjson"), skip_enrichment=True)


@pytest.mark.parametrize("fields, expected", [(FULL, FULL), ({}, NOTHING)])
@pytest.mark.parametrize("cancelled", [False, True])
def test_the_sweep_of_a_names_the_parent_of_a(store, monkeypatch, fields, expected, cancelled):
    _seed_start(store, monkeypatch, **fields)
    if cancelled:
        with patch.object(dispatch_cancel, "now_utc", lambda: START):
            dispatch_cancel.write_request(store, PROJECT, DISPATCH, 1, actor="T0", reason="stop")
    lifecycle.sweep(state_dir=store, now=LATER)
    line, = lines(store, "dispatch_finished")
    assert line["end_state"] == ("failed" if cancelled else "abandoned")
    assert block(line) == {**expected, "model_source": "planned", "pushed": "unknown"}


@pytest.mark.parametrize("landed", [False, True])
def test_an_intent_from_before_the_change_still_publishes(store, landed):
    """*landed*: the old writer died after its append, which had put the names of its environment on the line."""
    ledger = store / "t0_receipts.ndjson"
    old = {"timestamp": START, "event_type": "dispatch_finished", **KEY, "end_state": "completed", "head_sha": "c1"}
    prepared = {name: value for name, value in prepare_end_line(old, ledger_path=ledger).items() if name not in CHAIN}
    write_end_intent(end_intent_path(store, PROJECT, DISPATCH, 1), build_end_intent(
        **KEY, end_state="completed", end_line=prepared, ledger_path=ledger, ledger_offset=0))
    if landed:
        ledger.write_text(json.dumps({**old, "parent_dispatch": "dlv-x", "tier_to": "t", "status": "success"}) + "\n")
    assert lifecycle.recover(state_dir=store, **KEY).status == lifecycle.STATUS_RECOVERED
    line, = lines(store, "dispatch_finished")
    assert landed or not set(CHAIN) & set(line)


@pytest.mark.parametrize("named, expected", [
    ("claude-sonnet-5-6", {"model": "sonnet-5-6", "model_raw": "claude-sonnet-5-6", "model_source": "reported"}),
    ("new-model-9", {"model": "new-model-9", "model_raw": "new-model-9", "model_unresolved": True,
                     "model_source": "reported"}),
    *[(absent, {"model": "opus-5-6", "model_raw": "claude-opus-5-6", "model_source": "planned"})
      for absent in (None, " ", "unknown", 7)]])
def test_the_model_the_harness_named_wins_over_the_planned_one(store, named, expected):
    line = end(store, begin(store, identity=IDENTITY), model_resolved=named)
    assert {name: value for name, value in line.items() if name.startswith("model")} == expected


@pytest.mark.parametrize("state, outcome, later_push, expected", [
    ("committed", {"ok": True, "pushed": True}, False, True),
    ("committed", {"ok": False, "reason": "lane_pr_failed", "pushed": True}, False, True),
    ("committed", {"ok": False, "reason": "lane_push_failed"}, False, False),
    ("committed", {"ok": False, "reason": "lane_git_timeout", "pushed": None}, False, "unknown"),
    ("committed", {"ok": True, "pushed": True}, None, True),  # a later push that broke off takes nothing back
    ("clean", None, False, False),
    ("dirty", None, None, "unknown"), ("dirty", None, True, True)])  # the salvage of enforce_pr_exists
def test_pushed_is_the_publication_result_of_the_lane(store, state, outcome, later_push, expected):
    result = _AdapterResult(returncode=0, completion_text="", status="success", model_resolved="claude-opus-5-6")
    enforced = pr_enforcement.PrEnforcementResult(
        applicable=later_push is not False, ok=False, pushed=True, reason="salvaged", landed=later_push)
    with patch("dispatch_worktree_isolation.read_worktree_base_sha", return_value=("b1", None)), \
            patch("tmux_worktree.resolve_effective_branch", return_value="b"), \
            patch.object(dispatch_envelope, "_publication_state", return_value=state), \
            patch.object(dispatch_envelope, "_unpublished_commits_fail", side_effect=lambda *a: a[4]), \
            patch.object(lane_publication, "publish", side_effect=lambda **_kw: lane_publication.PublishOutcome(**outcome)), \
            patch("pr_enforcement.enforce_pr_exists", return_value=enforced):
        result = dispatch_envelope._enforce_push_pr(
            dispatch_id=DISPATCH, branch="b", wt_path=store, repo_root=store, receipts_file=store / "r", result=result)
    line = end(store, begin(store), **vars(result))
    assert (line["pushed"], line["model_source"]) == (expected, "reported")


@pytest.mark.parametrize("before, landed, after", [
    (False, True, True), (None, True, True), (True, True, True), (False, None, None), (None, None, None),
    (True, None, True), (False, False, False), (None, False, None), (True, False, True)])
def test_a_later_push_changes_only_what_it_proves(before, landed, after):
    result = SimpleNamespace(pushed=before)
    dispatch_envelope._note_later_push(result, SimpleNamespace(landed=landed))
    assert result.pushed is after


def _git_push(rc, stderr=""):
    return SimpleNamespace(returncode=rc, stdout="", stderr=stderr)


@pytest.mark.parametrize("step, expected", [
    ({}, (True, True)), ({"no_pr": True}, (False, True)),
    ({"push": subprocess.TimeoutExpired(["git", "push"], 120)}, (False, None)),
    ({"push": _git_push(128, "fatal: the remote end hung up unexpectedly")}, (False, None)),
    ({"push": _git_push(1, " ! [remote rejected] a -> b (pre-receive hook declined)")}, (False, False)),
    ({"push": _git_push(1, " ! [rejected] a -> b (non-fast-forward)")}, (False, False)),
    ({"remote_url": None}, (False, False)),
    ({"same_head": True}, (True, False)), ({"error": subprocess.TimeoutExpired(["git"], 1)}, (False, None))])
def test_the_publication_says_whether_the_push_landed(store, step, expected):
    head = SimpleNamespace(returncode=0, stdout="a" * 40)
    record = SimpleNamespace(write=lambda state: (None, ""), end=lambda outcome: outcome)
    pr = {"pr_number": None if step.get("no_pr") else 7, "reason": "no answer"}
    with patch.multiple(
            lane_publication, check_pinned_tree=lambda *_a: None,
            check_pushed_range=lambda *_a: (None, ""), pre_push_state=lambda *_a: ("not_run", (), ""),
            _pr_text=lambda *_a: ("t", "b", ""), _find_published_names=lambda *_a: (None, ""),
            _PublicationRecord=lambda *_a: record, ensure_pr=lambda *_a, **_k: pr):
        with patch.object(lane_publication, "find_published_secrets", return_value=(None, "")), \
                patch.object(lane_publication, "_git", side_effect=step.get("error"), return_value=head), \
                patch.object(subprocess, "run", side_effect=[step.get("push", _git_push(0))]) as push:
            out = lane_publication.publish(dispatch_id=DISPATCH, wt_path=store, repo_root=store, ref="b",
                                           remote_url=step.get("remote_url", "https://example.invalid/r.git"),
                                           base_sha=head.stdout if step.get("same_head") else "b1")
    assert (out.ok, out.pushed) == expected
    assert push.called == (not {"remote_url", "same_head", "error"} & set(step))  # did git push start
    if "push" in step or "remote_url" in step:
        assert out.reason == "lane_push_failed"
    assert end(store, begin(store), pushed=out.pushed)["pushed"] == ("unknown" if out.pushed is None else out.pushed)


@pytest.mark.parametrize("road", ["committed", "salvage", "salvage after a delivery"])
@pytest.mark.parametrize("push, landed", [
    (None, True),  # the real push
    (subprocess.TimeoutExpired(["git", "push"], 900), None),
    (_git_push(128, "fatal: the remote end hung up unexpectedly"), None),
    (UnicodeDecodeError("utf-8", b"x", 0, 1, "output of a push that ran"), None),
    (_git_push(1, " ! [remote rejected] a -> b (pre-receive hook declined)"), False),
    (FileNotFoundError("git"), False)])  # git never ran
def test_every_push_of_enforce_pr_exists_says_what_it_did_to_the_remote(store, road, push, landed):
    repo, real_run = store.parent / "repo", subprocess.run

    def git(*args):
        return real_run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout.strip()

    def run(argv, **kwargs):
        if push is None or "push" not in argv:
            return real_run(argv, **kwargs)
        if isinstance(push, Exception):
            raise push
        return push

    real_run(["git", "init", "-q", "--bare", str(store.parent / "origin.git")], check=True)
    real_run(["git", "init", "-q", "-b", "work", str(repo)], check=True)
    git("config", "user.email", "t@example.com"), git("config", "user.name", "t")
    git("remote", "add", "origin", str(store.parent / "origin.git"))
    (repo / "a.py").write_text("base\n"), git("add", "a.py"), git("commit", "-qm", "base")
    base = git("rev-parse", "HEAD")
    git("push", "-q", "origin", f"{base}:refs/heads/main")  # the publication guard reads from the remote main
    if road != "salvage":
        (repo / "a.py").write_text("worker\n"), git("commit", "-qam", "worker")
    if road == "salvage after a delivery":
        git("push", "-q", "origin", "work")
    if road != "committed":
        (repo / "a.py").write_text("left behind\n")
    with patch.object(subprocess, "run", side_effect=run), \
            patch.object(pr_enforcement, "_append_enforcement_receipt", return_value=None):
        out = pr_enforcement.enforce_pr_exists(
            dispatch_id=DISPATCH, branch="work", worktree_state="committed" if road == "committed" else "dirty",
            repo_root=repo, wt_path=repo, receipts_file=store / "r", pr_title="t", pr_body="b", skip_pr=True, base_sha=base)
    assert out.landed is landed
    delivered = road == "salvage after a delivery"
    assert out.pushed is (delivered or landed is True)  # the meaning it had
    assert bool(out.warning) is (delivered and landed is not True)
    assert (git("rev-parse", "HEAD") in git("ls-remote", "origin", "refs/heads/work")) is (landed is True)
    result = SimpleNamespace(pushed=False)
    dispatch_envelope._note_later_push(result, out)
    assert end(store, begin(store), pushed=result.pushed)["pushed"] == ("unknown" if landed is None else landed)


@pytest.mark.parametrize("session, folder, mapping, expected", [
    (SESSION, "acc", '[{"map": "%s/acc", "slot": "sm"}]', (SESSION, "sm")),
    (SESSION, None, "[]", (SESSION, "vnx")),
    (SESSION, "other", "[]", (SESSION, "unknown")),
    (SESSION, "acc", "{broken", (SESSION, "unknown")),
    (None, None, "[]", ("unknown", "unknown")),
    ("/Users/x/session", None, "[]", ("unknown", "unknown")),
    ("someone@example.com", None, "[]", ("unknown", "unknown"))])
def test_the_start_line_names_the_requester_and_never_a_path(store, monkeypatch, session, folder, mapping, expected):
    home = store.parent
    mapping = mapping.replace("%s", str(home))
    monkeypatch.setenv("HOME", str(home))
    registry = permission_account_dirs.config_registry
    real = registry.resolve_with_source
    monkeypatch.setattr(registry, "resolve_with_source", lambda name, *a, **kw: (
        (mapping, "global") if name == "VNX_ACCOUNT_DIRS" else real(name, *a, **kw)))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    if folder:
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(home / folder))
    if session:
        monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", session)
    begin(store)
    line, = lines(store, "dispatch_started")
    assert (line["requested_by"], line["requested_by_account"]) == expected
    assert line["requested_target"] == "terminal:ephemeral"
    assert str(home) not in json.dumps(line) and "@" not in json.dumps(line)


def test_a_report_line_takes_the_chain_link_of_its_start_line(store):
    begin(store, identity=IDENTITY)
    report = {"timestamp": START, "event_type": "task_complete", "status": "success", **KEY}
    line = report_lifecycle_mode.report_line(report, state_dir=store)
    payload.append_receipt_payload(line, receipts_file=str(store / "t0_receipts.ndjson"), skip_enrichment=True)
    booked, = lines(store, "report_ingested")
    assert {name: booked.get(name) for name in CHAIN} == {name: IDENTITY[name] for name in CHAIN}


def test_the_schema_names_every_field_the_writers_add(store):
    handover = begin(store, identity={**IDENTITY, "model": "new-model-9"})
    event_store.EventStore(events_dir=store.parent / "events").append("ephemeral", {"type": "text"}, dispatch_id=DISPATCH)
    end(store, handover)
    report = {"timestamp": START, "event_type": "task_complete", "status": "success", "model": "new-model-9", **KEY}
    payload.append_receipt_payload(report_lifecycle_mode.report_line(report, state_dir=store),
                                   receipts_file=str(store / "t0_receipts.ndjson"), skip_enrichment=True)
    for kind, names in receipt_schema.LIFECYCLE_OPTIONAL_FIELDS.items():
        # ``events_unavailable`` stands in the place of the count, hash and path, never beside them.
        assert set(names) - {"events_unavailable"} <= set(lines(store, kind)[0])


def test_the_readers_take_no_unknown_or_planned_value_as_a_fact(store):
    """A failed end line without a provider: no lane, no noise, no builder, no model that ran, no added tokens."""
    failed = {**KEY, **NOTHING, "event_type": "dispatch_finished", "end_state": "failed", "timestamp": START}
    assert stop_conditions._provider_attempts([json.dumps(failed)], None) == {}
    assert learning_loop._is_unusable_provenance_receipt(failed) is False
    governed = {**KEY, "event_type": "dispatch_governed", "provider": "claude", "model": "opus"}
    assert rework_metrics._identities([failed, governed], PROJECT)[0][DISPATCH]["builder"] == "claude/opus"
    assert link_sessions_dispatches._needs_token_backfill({**failed, "provider": "claude"}, {DISPATCH: {}}) is False
    for source, model in (("planned", ""), ("reported", "opus-5-6")):
        (store / "t0_receipts.ndjson").write_text(json.dumps({**failed, "model": "opus-5-6", "model_source": source}) + "\n")
        assert review_vendor.builder_model("default", DISPATCH, store.parent) == model
