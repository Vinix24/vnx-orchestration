"""test_phantom_guard_inline.py — P0.2: the inline govern-time hook (guard_at_govern +
record_phantom_if_any). The git-diff resolution is isolated from these tests via monkeypatch;
the pure phantom decision is covered in test_phantom_guard.py."""
from __future__ import annotations

import sys
from pathlib import Path

import phantom_guard as pg

# record_phantom_if_any lazily imports append_receipt (top-level scripts/, not scripts/lib).
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))


def _ctx(role="backend-developer", status="done", task_class=None, read_only=None,
         worktree_diff=None):
    return pg.PhantomDecisionContext(
        role=role, task_class=task_class, read_only=read_only,
        status=status, worktree_diff=worktree_diff, missing_report=None,
    )


def test_guard_at_govern_abstains_on_unresolvable_ref():
    # an unresolvable branch/worktree must ABSTAIN (ok), never false-reject as "empty diff"
    v = pg.guard_at_govern(dispatch_id="no-such-dispatch-xyz", role="backend-developer",
                           status="done", token_usage=0)
    assert not v.is_phantom
    assert "ABSTAIN" in v.reason


def test_guard_at_govern_override(monkeypatch):
    monkeypatch.setenv("VNX_OVERRIDE_PHANTOM_GUARD", "1")
    v = pg.guard_at_govern(dispatch_id="x", role="backend-developer", status="done")
    assert not v.is_phantom
    assert "overridden" in v.reason


def test_record_phantom_appends_corrective_failed_receipt(monkeypatch, tmp_path):
    # force a phantom verdict to isolate the propagation from the git diff
    monkeypatch.setattr(pg, "guard_at_govern",
                        lambda **kw: pg.PhantomVerdict(True, "PHANTOM: test reason"))
    import append_receipt
    captured = {}
    monkeypatch.setattr(append_receipt, "append_receipt_payload",
                        lambda payload, **kw: captured.update(payload=payload, kw=kw))
    v = pg.record_phantom_if_any(
        dispatch_id="d1",
        context=pg.PhantomDecisionContext(
            role="backend-developer", task_class=None, read_only=None,
            status="done", worktree_diff=None, missing_report=None,
        ),
        receipts_file=str(tmp_path / "r.ndjson"))
    assert v.is_phantom
    assert captured["payload"]["status"] == "failed"
    assert captured["payload"]["phantom_rejected"] is True
    assert captured["payload"]["dispatch_id"] == "d1"
    # event_type must be one the watchers honor (ACTIONABLE_EVENTS) — codex F3
    assert captured["payload"]["event_type"] == "subprocess_completion"
    assert captured["payload"]["synthesized"] is False  # else dedup Tier-2 drops it
    # timestamp must be the ...Z format the other receipts use — codex F4
    assert captured["payload"]["timestamp"].endswith("Z")
    # OI-1415: the canonical failure_reason field must carry the SAME text as the
    # lane-own phantom_reason — a generic failure_reason reader must see this
    # rejection exactly like a phantom_reason-aware reader already does.
    assert captured["payload"]["failure_reason"] == captured["payload"]["phantom_reason"] == "PHANTOM: test reason"


def test_precaptured_worktree_diff_bypasses_resolution():
    # the provider lane passes a pre-captured diff (its worktree is torn down before govern). Empty
    # pre-captured diff + delivery + done -> phantom (no abstain, the diff is authoritative here).
    v = pg.guard_at_govern(dispatch_id="d1", role="backend-developer", status="done",
                           token_usage=0, worktree_diff="")
    assert v.is_phantom
    v2 = pg.guard_at_govern(dispatch_id="d1", role="backend-developer", status="done",
                            worktree_diff="diff --git a/x b/x\n+y\n")
    assert not v2.is_phantom


def test_guard_at_govern_exempts_review_task_class_with_precaptured_empty_diff():
    # a read-only review keyed by task_class (not a REVIEW_ROLES role string), real tokens spent,
    # empty pre-captured diff -> must not be phantom-rejected.
    v = pg.guard_at_govern(dispatch_id="d1", role="backend-developer", status="done",
                           token_usage=987, worktree_diff="", task_class="review")
    assert not v.is_phantom


def test_guard_at_govern_exempts_read_only_flag_with_precaptured_empty_diff():
    v = pg.guard_at_govern(dispatch_id="d1", role="backend-developer", status="done",
                           token_usage=987, worktree_diff="", read_only=True)
    assert not v.is_phantom


def test_record_phantom_threads_task_class_and_read_only(monkeypatch, tmp_path):
    # record_phantom_if_any must forward task_class/read_only to guard_at_govern so the receipt
    # entry point exempts a genuine empty-diff review the same way the pure decision does.
    captured = {}

    def _fake_guard_at_govern(**kw):
        captured.update(kw)
        return pg.PhantomVerdict(False, "ok")

    monkeypatch.setattr(pg, "guard_at_govern", _fake_guard_at_govern)
    v = pg.record_phantom_if_any(
        dispatch_id="d1",
        context=pg.PhantomDecisionContext(
            role="backend-developer", task_class="review", read_only=None,
            status="done", worktree_diff="", missing_report=None,
        ),
        token_usage=987,
        receipts_file=str(tmp_path / "r.ndjson"))
    assert not v.is_phantom
    assert captured["task_class"] == "review"
    assert captured["read_only"] is None


def test_dedup_phantom_rejected_wins_over_worker_done():
    import dispatch_govern as dg
    worker = {"dispatch_id": "d1", "status": "done", "timestamp": "2026-06-23T10:00:00Z"}
    corrective = {"dispatch_id": "d1", "status": "failed", "phantom_rejected": True,
                  "timestamp": "2026-06-23T10:00:00Z"}  # same-second tie
    # worker appended first; without Tier-0 the tie would let 'done' win
    assert dg.dedup_completion_receipts([worker, corrective])["status"] == "failed"
    assert dg.dedup_completion_receipts([corrective, worker])["status"] == "failed"


def test_record_phantom_no_append_when_not_phantom(monkeypatch, tmp_path):
    monkeypatch.setattr(pg, "guard_at_govern", lambda **kw: pg.PhantomVerdict(False, "ok"))
    import append_receipt
    calls = {"n": 0}
    monkeypatch.setattr(append_receipt, "append_receipt_payload",
                        lambda *a, **k: calls.__setitem__("n", calls["n"] + 1))
    v = pg.record_phantom_if_any(dispatch_id="d1", context=_ctx(),
                                 receipts_file=str(tmp_path / "r.ndjson"))
    assert not v.is_phantom
    assert calls["n"] == 0


def test_record_phantom_append_failure_is_non_fatal(monkeypatch, tmp_path):
    # a corrective-append failure must NOT raise (govern must not lose the report)
    monkeypatch.setattr(pg, "guard_at_govern",
                        lambda **kw: pg.PhantomVerdict(True, "PHANTOM"))
    import append_receipt

    def _boom(*a, **k):
        raise RuntimeError("append exploded")

    monkeypatch.setattr(append_receipt, "append_receipt_payload", _boom)
    v = pg.record_phantom_if_any(dispatch_id="d1", context=_ctx(),
                                 receipts_file=str(tmp_path / "r.ndjson"))
    assert v.is_phantom  # verdict still returned, no exception escaped


def test_record_phantom_calls_gate_findings_bridge(monkeypatch, tmp_path):
    """A phantom verdict, given state_dir, records a fabric finding (the ppb #1039 gap)."""
    monkeypatch.setattr(pg, "guard_at_govern",
                        lambda **kw: pg.PhantomVerdict(True, "PHANTOM: test reason"))
    import append_receipt
    monkeypatch.setattr(append_receipt, "append_receipt_payload", lambda *a, **k: None)
    import gate_findings_bridge
    captured = {}
    monkeypatch.setattr(
        gate_findings_bridge, "record_gate_finding",
        lambda state_dir, **kw: captured.update(state_dir=state_dir, kw=kw) or True,
    )
    pg.record_phantom_if_any(dispatch_id="d1", context=_ctx(),
                             receipts_file=str(tmp_path / "r.ndjson"), state_dir=tmp_path)
    assert captured["state_dir"] == tmp_path
    assert captured["kw"]["dispatch_id"] == "d1"
    assert captured["kw"]["gate_name"] == "phantom_guard"


def test_record_phantom_bridge_failure_is_non_fatal(monkeypatch, tmp_path):
    monkeypatch.setattr(pg, "guard_at_govern",
                        lambda **kw: pg.PhantomVerdict(True, "PHANTOM: test reason"))
    import append_receipt
    monkeypatch.setattr(append_receipt, "append_receipt_payload", lambda *a, **k: None)
    import gate_findings_bridge

    def _boom(*a, **k):
        raise RuntimeError("db locked")

    monkeypatch.setattr(gate_findings_bridge, "record_gate_finding", _boom)
    v = pg.record_phantom_if_any(dispatch_id="d1", context=_ctx(),
                                 receipts_file=str(tmp_path / "r.ndjson"), state_dir=tmp_path)
    assert v.is_phantom  # verdict unaffected by a bridge failure


def test_record_phantom_no_bridge_call_without_state_dir(monkeypatch, tmp_path):
    """state_dir omitted (older/unaware caller) -> the bridge is never touched."""
    monkeypatch.setattr(pg, "guard_at_govern",
                        lambda **kw: pg.PhantomVerdict(True, "PHANTOM: test reason"))
    import append_receipt
    monkeypatch.setattr(append_receipt, "append_receipt_payload", lambda *a, **k: None)
    import gate_findings_bridge
    calls = {"n": 0}
    monkeypatch.setattr(
        gate_findings_bridge, "record_gate_finding",
        lambda *a, **k: calls.__setitem__("n", calls["n"] + 1),
    )
    v = pg.record_phantom_if_any(dispatch_id="d1", context=_ctx(),
                                 receipts_file=str(tmp_path / "r.ndjson"))
    assert v.is_phantom
    assert calls["n"] == 0


# ---------------------------------------------------------------------------
# OI-1415: the canonical failure_reason field
# ---------------------------------------------------------------------------


def test_record_phantom_no_append_when_not_phantom_never_gets_a_failure_reason(monkeypatch, tmp_path):
    """OI-1415 proof #4: a non-phantom (successful) verdict never appends a
    receipt at all, so it can never carry a failure_reason either."""
    monkeypatch.setattr(pg, "guard_at_govern", lambda **kw: pg.PhantomVerdict(False, "ok"))
    import append_receipt
    calls = {"n": 0}
    monkeypatch.setattr(append_receipt, "append_receipt_payload",
                        lambda *a, **k: calls.__setitem__("n", calls["n"] + 1))
    v = pg.record_phantom_if_any(dispatch_id="d1", context=_ctx(),
                                 receipts_file=str(tmp_path / "r.ndjson"))
    assert not v.is_phantom
    assert calls["n"] == 0


def test_record_guard_error_stamps_descriptive_failure_reason(monkeypatch, tmp_path):
    """The guard_error case has no PhantomVerdict-carried reason — failure_reason
    must still be built from the exception, naming the guard and the dispatch."""
    import append_receipt
    captured = {}
    monkeypatch.setattr(append_receipt, "append_receipt_payload",
                        lambda payload, **kw: captured.update(payload=payload, kw=kw))

    pg.record_guard_error(dispatch_id="d1", receipts_file=str(tmp_path / "r.ndjson"),
                          error=RuntimeError("worktree unreadable"))

    payload = captured["payload"]
    assert payload["status"] == "guard_error"
    assert payload["guard_error"] == "worktree unreadable"
    assert payload["failure_reason"]
    assert "phantom_guard" in payload["failure_reason"]
    assert "d1" in payload["failure_reason"]
    assert "worktree unreadable" in payload["failure_reason"]


def test_record_guard_error_failure_reason_never_blank_on_empty_exception_message(monkeypatch, tmp_path):
    """An exception with NO message (str(error) == '') must still produce a
    non-empty, non-placeholder failure_reason — never a bare empty string."""
    import append_receipt
    captured = {}
    monkeypatch.setattr(append_receipt, "append_receipt_payload",
                        lambda payload, **kw: captured.update(payload=payload))

    class _BlankError(Exception):
        pass

    pg.record_guard_error(dispatch_id="d2", receipts_file=str(tmp_path / "r.ndjson"),
                          error=_BlankError())

    payload = captured["payload"]
    assert payload["guard_error"] == ""
    assert payload["failure_reason"].strip()
    assert "phantom_guard" in payload["failure_reason"]
    assert "d2" in payload["failure_reason"]
    assert "_BlankError" in payload["failure_reason"]


def test_record_guard_error_append_failure_is_non_fatal(monkeypatch, tmp_path):
    import append_receipt

    def _boom(*a, **k):
        raise RuntimeError("append exploded")

    monkeypatch.setattr(append_receipt, "append_receipt_payload", _boom)
    # must not raise
    pg.record_guard_error(dispatch_id="d1", receipts_file=str(tmp_path / "r.ndjson"),
                          error=RuntimeError("x"))
