"""V-9: a gate line names the reviewed dispatch, the reviewer and the commit that wrote it (ADR-119)."""
import functools
import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
sys.path[:0] = [str(SCRIPTS), str(SCRIPTS / "lib")]

import backfill_rework_edges
import contract_invalid_ledger
import gate_recorder
import learning_loop
import receipt_outcome
import review_stack_support
import review_vendor
import rework_metrics
from append_receipt_internals import lifecycle, payload as append_payload
from daily_metrics.sources import ci_attempts
from gate_lane_contract import gate_model
from governance_receipts import AppendReceiptError, emit_governance_receipt

PR, BRANCH, HEAD = review_stack_support.PR, review_stack_support.BRANCH, review_stack_support.HEAD_SHA
HEAD_B, SHA, LEDGER, GATE = "b" * 40, "c" * 40, "t0_receipts.ndjson", "deepseek_gate"
DID, RUN = "dlv-reviewed", f"deepseek-gate-pr{PR}-1700000000"
REVIEWED = {"track_id": "track-x", "parent_dispatch": "dlv-parent", "role": "backend-developer"}
START = {"event_type": "dispatch_started", "project_id": "proj-a", "dispatch_id": DID, "attempt": 1,
         "provider": "claude", "model": "opus", **REVIEWED}
NOTHING = {"track_id": "no-track:not-recorded", "parent_dispatch": "unknown", "role": "unknown",
           "model": "unknown", "model_raw": "unknown"}
SEEN = ("project_id", "dispatch_id", "commit_sha", "writer_sha", "provider", "model", "model_raw",
        "model_unresolved", "schema_version", *REVIEWED)
ALWAYS = {"project_id": "proj-a", "writer_sha": SHA, "schema_version": 2}

@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("VNX_PARENT_DISPATCH", "dlv-of-this-process")  # never on a gate line
    monkeypatch.setenv("VNX_PROJECT_ID", "proj-a")
    monkeypatch.setattr(lifecycle, "_gate_probe_failed", False, raising=False)
    monkeypatch.setattr(lifecycle, "writer_sha", lambda: SHA)
    return review_stack_support.build_project_store(tmp_path, monkeypatch)

def _start(env, **changes):
    with (env["state_dir"] / LEDGER).open("a", encoding="utf-8") as handle:
        handle.write(json.dumps({**START, **changes}) + "\n")

def _lines(env, event_type, name=LEDGER):
    lines = map(json.loads, (env["state_dir"] / name).read_text(encoding="utf-8").splitlines())
    return [line for line in lines if line["event_type"] == event_type]

def _block(line):
    return {name: line[name] for name in SEEN if name in line}

def _ask(head=HEAD, **record):
    """One request through the handler: the record on disk, then its line."""
    import review_gate_manager
    manager = review_gate_manager.ReviewGateManager()
    payload = {"gate": GATE, "status": "requested", "pr_number": PR, "branch": BRANCH, "dispatch_id": DID,
               **record, **({"commit_sha": head} if head else {})}
    path = manager._request_path(GATE, PR)
    manager._write_request_record(path, payload)
    manager._emit_review_request_receipt(
        payload, gate=GATE, pr_id=str(PR), pr_number=PR, branch=BRANCH, mode="per_pr", risk_class="low",
        changed_files=[], request=payload, dispatch_id=DID)
    return json.loads(path.read_text(encoding="utf-8"))

def _answer(env, request, **record):
    payload = {"gate": GATE, "pr_id": str(PR), "pr_number": PR, "status": "pass", "contract_hash": "h",
               "report_path": "/r.md", "blocking_findings": [], **record}
    gate_recorder.stamp_request_identity(payload, request)
    slot = env["results_dir"] / f"pr-{PR}-{GATE}.json"
    assert gate_recorder.write_result_guarded(slot, payload, gate=GATE, pr_ref=str(PR))[1]
    return payload

def test_the_request_line_names_the_reviewed_dispatch_and_the_reviewer_asked(env):
    _start(env, role="planner")
    _start(env, attempt=2)
    _ask(provider="deepseek-harness", model="deepseek/deepseek-v4-pro")
    assert _block(_lines(env, "review_gate_request")[0]) == {
        **ALWAYS, "dispatch_id": DID, "commit_sha": HEAD, "provider": "deepseek-harness",
        "model": "deepseek-v4-pro", "model_raw": "deepseek-v4-pro", **REVIEWED}

def test_a_request_with_nothing_resolvable_still_lands(env, monkeypatch):
    monkeypatch.delenv("VNX_PROJECT_ID")
    (env["state_dir"] / LEDGER).write_text(f'{{"dispatch_id": "{DID}", broken\n', encoding="utf-8")
    _ask(head="")
    line = json.loads((env["state_dir"] / LEDGER).read_text(encoding="utf-8").splitlines()[-1])
    assert _block(line) == {**ALWAYS, **NOTHING, "project_id": "unknown", "dispatch_id": DID,
                            "provider": "unknown", "track_id": "no-track:lookup-failed",
                            "model": gate_model(GATE), "model_raw": gate_model(GATE)}

def test_one_request_line_per_head(env):
    for head in (HEAD, HEAD, HEAD_B, HEAD_B):
        _ask(head)
    assert [line["request"]["commit_sha"] for line in _lines(env, "review_gate_request")] == [HEAD, HEAD_B]

def test_the_result_of_a_run_with_its_own_id_describes_the_reviewed_dispatch(env, monkeypatch):
    import gate_identity
    _start(env)
    request = _ask(provider="deepseek-harness")
    ran = {"dispatch_id": RUN, "provider": "deepseek-harness", "model": "deepseek-v4-pro"}
    request.update(ran)  # as gate_runner._run_harness_lane_path does
    calls, real = [], gate_identity.latest_start_line
    monkeypatch.setattr(gate_identity, "latest_start_line", lambda *a: calls.append(a) or real(*a))
    _answer(env, request, **ran)
    assert _block(_lines(env, "review_gate_result")[0]) == {
        **ALWAYS, **ran, "commit_sha": HEAD, "model_raw": "deepseek-v4-pro", **REVIEWED}
    assert len(calls) == 1

def test_an_old_record_is_not_recorded_and_takes_the_provider_of_its_request(env):
    _start(env)
    request = {"branch": BRANCH, "commit_sha": HEAD, "dispatch_id": DID, "provider": "codex_cli"}
    assert "provider" not in _answer(env, request, dispatch_id=DID)
    assert _block(_lines(env, "review_gate_result")[0]) == {
        **ALWAYS, **NOTHING, "dispatch_id": DID, "commit_sha": HEAD, "provider": "codex_cli"}

@pytest.mark.parametrize("ids, stream, track", [
    ({}, "gate_events.ndjson", "no-track:no-dispatch"), ({"dispatch_id": DID}, LEDGER, "track-x")])
def test_the_identity_of_a_result_is_the_key_of_its_append(env, monkeypatch, ids, stream, track):
    _start(env)
    kept, real = [], gate_recorder.emit_governance_receipt
    monkeypatch.setattr(gate_recorder, "emit_governance_receipt", lambda *a, **k: kept.append(real(*a, **k)))
    record = _answer(env, _ask(), **ids)
    key, _outcome = gate_recorder.outcome_receipt_identity(record, gate=GATE, pr_ref=str(PR))
    assert [line["idempotency_key"] for line in kept] == [key]
    assert [line["track_id"] for line in _lines(env, "review_gate_result", stream)] == [track]

def test_a_gate_stream_line_is_never_mirrored_into_the_ledger(tmp_path, monkeypatch):
    monkeypatch.setattr(append_payload, "resolve_central_data_dir", lambda _project: tmp_path / "central")
    for ids, name in (({}, "gate_events.ndjson"), ({"dispatch_id": DID}, LEDGER)):
        line = {"project_id": "proj-a", "gate": "ci_gate", **ids}
        assert append_payload._resolve_central_receipts_path(line, tmp_path / name).name == name

@pytest.mark.parametrize("switch, code", [("0", "ledger_lifecycle_disabled"), ("1", "writer_sha_unresolved")])
def test_git_that_does_not_answer_is_probed_once_and_refuses_only_the_start_line(env, monkeypatch, switch, code):
    probes = []

    def run(*_args, **_kwargs):
        probes.append(1)
        raise subprocess.TimeoutExpired("git", 10)

    monkeypatch.setenv("VNX_LEDGER_LIFECYCLE", switch)
    # A cache of its own: emptying the shared one lets a later test refill it for the whole process.
    monkeypatch.setattr(lifecycle, "writer_sha", functools.lru_cache(maxsize=1)(REAL_WRITER_SHA.__wrapped__))
    monkeypatch.setattr(lifecycle, "subprocess", SimpleNamespace(run=run, SubprocessError=subprocess.SubprocessError))
    _answer(env, _ask(), dispatch_id=DID)
    emit_governance_receipt("pr_merged", receipt_kind="state_mutation", status="success", dispatch_id=DID)
    for name in ("review_gate_request", "review_gate_result", "pr_merged"):
        assert [(line["writer_sha"], line["schema_version"]) for line in _lines(env, name)] == [("unknown", 2)]
    assert len(probes) == 1
    with pytest.raises(AppendReceiptError) as refused:
        lifecycle.stamp_lifecycle({"event_type": "dispatch_started"})
    assert refused.value.code == code

REAL_WRITER_SHA = lifecycle.writer_sha
DONE = {"event_type": "task_complete", "status": "success", "dispatch_id": DID, "pr_number": PR,
        "project_id": "proj-a", "provider": "claude", "model": "opus"}
RESULT = {"event_type": "review_gate_result", "gate": "codex_gate", "status": "completed", "dispatch_id": DID,
          "pr_id": str(PR), "project_id": "proj-a", "provider": "codex_cli", "model": "gpt-x"}

@pytest.mark.parametrize("project, seen", [("unknown", 1), ("proj-a", 1), ("proj-b", 0)])
def test_an_unknown_project_is_the_ledgers_own_and_another_project_is_not(tmp_path, project, seen):
    line = {**RESULT, "project_id": project}
    (outcome,) = receipt_outcome.summarize([DONE, line], project_id="proj-a")["outcomes"]
    assert len(outcome["evidence"]) == seen
    assert len(contract_invalid_ledger._filter_project([line], "proj-a")) == seen
    (tmp_path / "state").mkdir()
    (tmp_path / "state" / LEDGER).write_text(json.dumps(line) + "\n", encoding="utf-8")
    assert len(ci_attempts._receipts(tmp_path, "proj-a")[0]) == seen

@pytest.mark.parametrize("parent, own, parents", [
    ("none", DID, set()), ("unknown", DID, set()), ("dlv-p", DID, {"dlv-p"}), ("dlv-p", "dlv-other", set())])
def test_only_a_named_parent_of_the_lines_own_dispatch_makes_a_child(parent, own, parents):
    record = receipt_outcome._new_record(DID)
    receipt_outcome._fold(record, {**RESULT, "parent_dispatch": parent, "dispatch_id": own}, 0, DID)
    assert record["children_of"] == parents

def test_no_reader_takes_the_reviewer_for_the_builder(tmp_path):
    lines = [{**DONE, "parent_dispatch": "none"}, {**RESULT, "parent_dispatch": "dlv-p"}]
    (tmp_path / "state").mkdir()
    (tmp_path / "state" / LEDGER).write_text("".join(json.dumps(x) + "\n" for x in lines), encoding="utf-8")
    assert rework_metrics._identities(lines, "proj-a")[0][DID]["builder"] == "claude/opus"
    assert review_vendor._receipt_model(DID, tmp_path) == "opus"
    assert not learning_loop._is_unusable_provenance_receipt({**RESULT, "provider": "unknown", "model": "unknown"})
    assert backfill_rework_edges.collect_edges(tmp_path, "proj-a")[0] == []
