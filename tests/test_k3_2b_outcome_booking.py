"""tests/test_k3_2b_outcome_booking.py — one ledger line per execution at the outcome commit (K3-2b).

Track ``kosten-per-model-in-het-grootboek``, ADR-043. K3 (#2329) was closed
after four codex rounds (OI-2444). Round 4 measured it on
``gate_outcome.commit_gate_outcome``: it booked at the slot's ``attempt_seq``,
and the slot's counter and the ledger's attempts are different counters, so a
commit timeout of run-a, a commit timeout of run-b and a re-commit of run-b's
recorded record produced THREE lines for TWO executions.

The booking now happens at the outcome commit, keyed on the record's own
``execution_id`` (K3-2a's identity, K3-1a's primitive):
``harness_run_cost.record_attempt_run`` → ``cost_ledger.record_once``. The same
execution committed twice is one line, whether the slot took its record, took
it again, or refused it; a separate execution whose record was refused gets its
own. No id, no line: a record from before K3-2a is never booked under a guessed
identity.

The result store and the cost ledger are REAL files in ``tmp_path``. Nothing is
patched but the forge publication (which would leave the machine) and the
paths.
"""
from __future__ import annotations

import json
import logging
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest

VNX_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(VNX_ROOT / "scripts"))
sys.path.insert(0, str(VNX_ROOT / "scripts" / "lib"))

import cost_ledger  # noqa: E402
import cost_ledger_meetpoort  # noqa: E402
import gate_outcome  # noqa: E402
import gate_recorder  # noqa: E402
import gate_status  # noqa: E402
import harness_run_cost  # noqa: E402
import panel_leg_cost  # noqa: E402
import provider_costs  # noqa: E402
import review_stack_support  # noqa: E402

GATE = "deepseek_gate"
PROVIDER = "deepseek-harness"
MODEL = "deepseek-flash"
PROJECT = "vnx-dev"
KIMI_GATE, KIMI_PROVIDER, KIMI_MODEL = "kimi_gate", "kimi", "kimi-k3"
PR = 4242
HEAD = "c" * 40
EXEC_A = "a" * 32
EXEC_B = "b" * 32
NO_ID = "unbooked_no_execution_id"
STARTED = datetime(2026, 10, 30, 10, 0, 0, tzinfo=timezone.utc)
ENDED = datetime(2026, 10, 30, 10, 15, 0, tzinfo=timezone.utc)


@pytest.fixture()
def store(tmp_path, monkeypatch):
    """A throwaway project store whose cost ledger is a real file under ``data_dir/events``.

    The tenant is pinned in the environment, the way ``tests/test_harness_run_cost.py``
    and ``tests/test_k2b_b_gate_cost_lines.py`` pin it: this store's path names no
    project (it is ``.vnx-data/state``, not ``.vnx-data/<project>/state``), so
    ``harness_run_cost.ledger_project_id`` would otherwise fall back on the
    warning at the store-path resolution. No test in this file may depend on
    whether the ambient ``VNX_PROJECT_ID`` happens to be set.
    """
    env = review_stack_support.build_project_store(tmp_path, monkeypatch)
    monkeypatch.setenv("VNX_PROJECT_ID", PROJECT)
    (env["data_dir"] / ".vnx-project-id").write_text(PROJECT)
    env["ledger"] = env["data_dir"] / "events" / "provider_costs.ndjson"
    env["project"] = harness_run_cost.ledger_project_id(env["state_dir"])
    return env


def _lines(store) -> list:
    """Every cost-ledger run line in the store, in write order."""
    if not store["ledger"].exists():
        return []
    return [
        record for record in (
            json.loads(line) for line in store["ledger"].read_text(encoding="utf-8").splitlines() if line.strip()
        )
        if record.get("schema") == cost_ledger.RUN_SCHEMA
    ]


def _run_ids(store) -> list:
    return [line["run_id"] for line in _lines(store)]


def _timeout(execution_id: str = EXEC_A, *, gate: str = GATE, provider: str = PROVIDER,
             model: str = MODEL, dispatch: str = "deepseek-gate-pr4242-1", recorded: str = "2026-10-30T10:15:00Z",
             head: str = HEAD) -> dict:
    """A gate run that started (it has an id) and ended in a timeout: ``unavailable``, usage unknown."""
    return {
        "gate": gate, "status": "unavailable", "reason": "timeout",
        "reason_detail": "the run exceeded 900 s", "commit_sha": head, "branch": "dispatch/k3-2b",
        "pr_number": PR, "pr_id": "", "provider": provider, "model": model,
        "dispatch_id": dispatch, "duration_seconds": 900.0, "recorded_at": recorded,
        "stdout": "", "stderr": "", "partial_output_lines": 0, "runner_pid": 4321,
        "execution_id": execution_id,
    }


def _pass(execution_id: str = EXEC_A, *, head: str = HEAD, evidence: str = "h1") -> dict:
    """A decided, evidenced verdict: the overwrite guard protects this record."""
    return {
        "gate": GATE, "status": "pass", "commit_sha": head, "branch": "dispatch/k3-2b",
        "pr_number": PR, "pr_id": "", "provider": PROVIDER, "model": MODEL,
        "dispatch_id": "deepseek-gate-pr4242-1", "contract_hash": evidence,
        "report_path": f"/tmp/{evidence}.md", "blocking_findings": [], "advisory_findings": [],
        "residual_risk": "", "recorded_at": "2026-10-30T10:15:00Z", "execution_id": execution_id,
    }


def _commit(store, record: dict):
    """Commit one record through the one writer; ``(payload on disk, written)`` as it returns them."""
    gate = record["gate"]
    slot = gate_recorder.result_file_path(store["results_dir"], gate, pr_number=PR, pr_id="")
    return gate_outcome.commit_gate_outcome(
        gate_outcome.GateOutcome.from_record(gate, dict(record), pr_id=""),
        results_dir=store["results_dir"], result_path=slot,
    )


def _slot(store, gate: str = GATE) -> dict:
    return json.loads((store["results_dir"] / f"pr-{PR}-{gate}.json").read_text(encoding="utf-8"))


def _unbooked(store) -> int:
    return harness_run_cost.booking_refusal_counts().get(NO_ID, 0)


def _gate_outcome_warnings(caplog) -> list:
    return [r for r in caplog.records if r.levelno == logging.WARNING and r.name == "gate_outcome"]


# ---------------------------------------------------------------------------
# The round-4 reproduction
# ---------------------------------------------------------------------------


def test_the_round_4_reproduction_is_two_lines_for_two_executions(store):
    """commit run-a, commit run-b, re-commit run-b's record, commit run-a's record again: TWO lines.

    The closed K3 booked at the slot's ``attempt_seq``, so the third and fourth
    commits got fresh numbers and booked ``run-a:1``/``run-b:1`` twice over. The
    identity is the execution now, so only two executions exist and only two
    lines are written.
    """
    stored_a, written_a = _commit(store, _timeout(EXEC_A, recorded="2026-10-30T10:15:00Z"))
    stored_b, written_b = _commit(store, _timeout(EXEC_B, recorded="2026-10-30T10:45:00Z"))
    assert written_a is True and written_b is True

    _commit(store, stored_b)
    _commit(store, stored_a)

    assert _run_ids(store) == [
        f"{store['project']}:{GATE}:{EXEC_A}:1", f"{store['project']}:{GATE}:{EXEC_B}:1",
    ]
    assert _slot(store)["execution_id"] == EXEC_A, "the last commit's record is the one on the slot"


def test_one_record_committed_twice_books_one_line(store):
    record = _timeout()
    _commit(store, record)
    _commit(store, record)

    assert len(_lines(store)) == 1
    assert _slot(store)["attempt_seq"] == 2, "the slot still counts its own writes"


# ---------------------------------------------------------------------------
# A refused overwrite of a different execution
# ---------------------------------------------------------------------------


def test_a_refused_overwrite_of_a_separate_execution_books_its_own_line(store):
    """The pass is protected on this head; the second run's record is refused — and still cost money."""
    _commit(store, _pass(EXEC_A))

    refused, written = _commit(store, _timeout(EXEC_B, head=HEAD))

    assert written is False
    assert _slot(store)["status"] == "pass" and _slot(store)["execution_id"] == EXEC_A, (
        "the slot keeps the decided verdict"
    )
    assert _run_ids(store) == [
        f"{store['project']}:{GATE}:{EXEC_A}:1", f"{store['project']}:{GATE}:{EXEC_B}:1",
    ]


# ---------------------------------------------------------------------------
# The three exclusions
# ---------------------------------------------------------------------------


def _k2b_books(store, execution_id: str, *, gate: str = KIMI_GATE, provider: str = KIMI_PROVIDER,
               model: str = KIMI_MODEL) -> dict:
    """K2b's own booking at the lane's measured end: ``<project>:<gate>:<ref>:<n>``, naming the execution."""
    run = harness_run_cost.cli_run(
        provider=provider, model=model, started=STARTED, ended=ENDED, execution_id=execution_id,
        token_usage={"input_tokens": 1000, "output_tokens": 50},
    )
    record, reason = harness_run_cost.record_kimi_run(
        run, project_id=store["project"], producer=gate, ref=f"{gate}-pr{PR}-1",
        ledger_path=provider_costs.costs_path_in(store["data_dir"]),
    )
    assert reason is None and record is not None, reason
    return record


def test_a_run_k2b_booked_gets_no_second_line(store):
    """K2b measured this run at its own end; the commit must find that line, not book another."""
    k2b = _k2b_books(store, EXEC_A)

    _commit(store, _timeout(EXEC_A, gate=KIMI_GATE, provider=KIMI_PROVIDER, model=KIMI_MODEL))

    assert _run_ids(store) == [k2b["run_id"]]
    assert _lines(store)[0]["execution_id"] == EXEC_A


def test_reprocessed_evidence_books_nothing(store):
    """``--reprocess`` rebuilds a report an earlier run wrote: it calls no model, so it costs nothing."""
    record = _pass(EXEC_A)
    record[gate_status.EVIDENCE_SOURCE_FIELD] = gate_status.EVIDENCE_SOURCE_REPROCESSED

    _commit(store, record)

    assert _lines(store) == []


def test_a_run_that_never_started_books_nothing(store):
    """A refusal names no execution; it is not an anomaly and it is not a line either."""
    record = {
        "gate": GATE, "status": "not_executable", "reason": "provider_not_installed",
        "reason_detail": "the provider binary is not on PATH", "commit_sha": HEAD,
        "pr_number": PR, "pr_id": "", "provider": PROVIDER, "model": MODEL,
        "dispatch_id": "deepseek-gate-pr4242-2",
    }

    _commit(store, record)

    assert _lines(store) == []


# ---------------------------------------------------------------------------
# No id, no line — and one WARNING, counted
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("field", ["absent", None, "", "a" * 31])
def test_a_started_run_without_a_valid_id_books_nothing_and_is_counted(store, caplog, field):
    record = _timeout(dispatch="deepseek-gate-pr4242-7")
    if field == "absent":
        record.pop("execution_id")
    else:
        record["execution_id"] = field
    before = _unbooked(store)

    with caplog.at_level(logging.WARNING, logger="gate_outcome"):
        _commit(store, record)

    assert _lines(store) == [], "no id, no line — never a guessed identity"
    (warning,) = _gate_outcome_warnings(caplog)
    assert NO_ID in warning.getMessage()
    assert "deepseek-gate-pr4242-7" in warning.getMessage(), "the WARNING names the dispatch"
    assert _unbooked(store) == before + 1


def test_a_never_started_run_without_an_id_is_not_counted(store, caplog):
    """The refused retry of K3-2a round 3 carries no id BY DESIGN: no line, no warning, no count."""
    record = {"gate": GATE, "status": "not_executable", "reason": "unsupported_gate_type",
              "commit_sha": HEAD, "pr_number": PR, "pr_id": "", "dispatch_id": "deepseek-gate-pr4242-3"}
    before = _unbooked(store)

    with caplog.at_level(logging.WARNING, logger="gate_outcome"):
        _commit(store, record)

    assert _lines(store) == []
    assert _gate_outcome_warnings(caplog) == []
    assert _unbooked(store) == before


def test_an_orphan_cleanup_record_is_not_a_run(store, caplog):
    """GE-8's cleanup ends a stale request it found in a scan: no line, and no anomaly either.

    It carries a provider and a model like a real run, so nothing but the
    ``abandoned_orphan_request`` reason can keep it out of the count — that
    record is a scan's answer, not a run whose identity went missing.
    """
    record = {
        "gate": GATE, "status": "unavailable", "reason": "abandoned_orphan_request",
        "abandoned_by": "cleanup_orphan_gates", "age_hours": 12.5, "commit_sha": HEAD,
        "pr_number": PR, "pr_id": "", "provider": PROVIDER, "model": MODEL,
        "dispatch_id": "deepseek-gate-pr4242-9",
    }
    before = _unbooked(store)

    with caplog.at_level(logging.WARNING, logger="gate_outcome"):
        _commit(store, record)

    assert _lines(store) == []
    assert _gate_outcome_warnings(caplog) == []
    assert _unbooked(store) == before


def test_the_inherited_id_case_books_one_line_and_never_warns(store, caplog):
    """An outage that minted an id, then a retry refused before ``executing``: ONE line, no warning.

    This is K3-2a round 3's shape end to end. The refused retry inherits the
    outage's id on the request record it was handed, and ``GateRunner.run`` pops
    it before the first refusal — so the record it commits names no execution,
    and must neither book a second line nor be counted as an anomaly.
    """
    _commit(store, _timeout(EXEC_A, dispatch="deepseek-gate-pr4242-4"))
    assert len(_lines(store)) == 1
    before = _unbooked(store)

    refused = {"gate": GATE, "status": "not_executable", "reason": "provider_not_installed",
               "reason_detail": "the provider binary is not on PATH", "commit_sha": HEAD,
               "pr_number": PR, "pr_id": "", "provider": PROVIDER, "model": MODEL,
               "dispatch_id": "deepseek-gate-pr4242-5"}
    with caplog.at_level(logging.WARNING, logger="gate_outcome"):
        _commit(store, refused)

    assert _run_ids(store) == [f"{store['project']}:{GATE}:{EXEC_A}:1"]
    assert _gate_outcome_warnings(caplog) == []
    assert _unbooked(store) == before
    assert _slot(store)["status"] == "not_executable"


# ---------------------------------------------------------------------------
# A booking never changes a verdict
# ---------------------------------------------------------------------------


def test_a_booking_the_ledger_refuses_leaves_the_outcome_unchanged(store, caplog):
    """The store's ``events`` path is a file, so no line can be written: the record lands and still decides."""
    store["ledger"].parent.write_text("this is not a directory")
    record = _pass(EXEC_A)

    with caplog.at_level(logging.WARNING, logger="harness_run_cost"):
        stored, written = _commit(store, record)

    assert written is True and stored["status"] == "pass"
    assert _slot(store)["status"] == "pass"
    assert _lines(store) == [], "nothing could be written, and the verdict stands"
    # Selected by content, never by position: this logger says other things too
    # (a project-id fallback is one), so "a refused booking is never silent"
    # means exactly one harness_run_cost warning names THIS refusal.
    refusals = [
        r for r in caplog.records
        if r.levelno == logging.WARNING
        and r.name == "harness_run_cost"
        and "CostLedgerWriteError" in r.getMessage()
    ]
    emitted = [r.getMessage() for r in caplog.records if r.name == "harness_run_cost"]
    assert len(refusals) == 1, f"one refused booking, one warning naming it: {emitted}"
    assert record["dispatch_id"] in refusals[0].getMessage(), (
        f"the warning names the run it could not book: {refusals[0].getMessage()}"
    )


# ---------------------------------------------------------------------------
# One format check for both modules
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "value",
    [EXEC_A, "0" * 32, None, "", "nope", "A" * 32, "a" * 31, "a" * 33, 42, b"a" * 32, "a" * 31 + "g"],
)
def test_cost_ledger_and_gate_status_give_the_same_answer_on_every_id(value):
    """The format lives in ONE place; the ledger ASKS it instead of re-deriving it (K3-2b)."""
    accepted = gate_status.is_execution_id(value)
    try:
        run_id = cost_ledger.execution_run_id("vnx-dev", GATE, value)
    except cost_ledger.InvalidExecutionId:
        assert accepted is False
        return
    assert accepted is True
    assert run_id == f"vnx-dev:{GATE}:{value}:1"


# ---------------------------------------------------------------------------
# P3e: the usage the run's own report carries (OI-3350)
# ---------------------------------------------------------------------------

USAGE_YAML = "token_usage:\n  input: 5737\n  output: 2077\n  cache_read: 16256\n"
HARNESS_GATES = [(GATE, PROVIDER, MODEL), ("glm_gate", "glm-harness", "glm-5.2")]


def _write_report(store, dispatch_id: str, text: str) -> None:
    reports = store["data_dir"] / "unified_reports"
    reports.mkdir(parents=True, exist_ok=True)
    (reports / f"{dispatch_id}.md").write_text(text, encoding="utf-8")


def _report(dispatch_id: str, usage: str = USAGE_YAML) -> str:
    return f"---\ndispatch_id: {dispatch_id}\n{usage}---\n\nbody\n"


@pytest.mark.parametrize("gate,provider,model", HARNESS_GATES)
def test_a_gate_run_books_the_usage_its_report_carries(store, gate, provider, model):
    dispatch = f"{gate}-pr{PR}-1"
    _write_report(store, dispatch, _report(dispatch))

    _commit(store, _timeout(gate=gate, provider=provider, model=model, dispatch=dispatch))

    [line] = _lines(store)
    assert line["tokens"]["input_uncached"] == 5737
    assert line["tokens"]["cache_hit"] == 16256
    assert line["tokens"]["output"] == 2077
    assert not line["cost_source"].startswith("unavailable:"), line["cost_source"]
    assert line["cost_usd"] > 0


@pytest.mark.parametrize("text", [
    _report("some-other-dispatch"),
    f"---\n{USAGE_YAML}---\n",
    "no frontmatter\n" + USAGE_YAML,
    "---\ndispatch_id: deepseek-gate-pr4242-1\n---\n\n" + USAGE_YAML,
    _report("deepseek-gate-pr4242-1", "token_usage:\n  input: 0\n  output: 0\n  cache_read: 0\n"),
    _report("deepseek-gate-pr4242-1", USAGE_YAML + "token_usage_measured: false\n"),
    _report("deepseek-gate-pr4242-1", "token_usage: nonsense\n"),
    _report("deepseek-gate-pr4242-1", "at: 2026-13-45\n" + USAGE_YAML),
    "---\n: [unbalanced\n---\n",
    b"\xff\xfe not utf-8",
    None,
], ids=["foreign-id", "no-id", "no-frontmatter", "body-only", "all-zero", "unmeasured",
        "malformed-usage", "bad-date", "bad-yaml", "undecodable", "no-report"])
def test_a_report_without_usable_usage_books_the_unknown_line(store, text):
    record = _timeout()
    if isinstance(text, bytes):
        _write_report(store, record["dispatch_id"], "")
        (store["data_dir"] / "unified_reports" / f"{record['dispatch_id']}.md").write_bytes(text)
    elif text is not None:
        _write_report(store, record["dispatch_id"], text)

    stored, written = _commit(store, record)

    assert written is True and stored["status"] == "unavailable"
    [line] = _lines(store)
    assert set(line["tokens"].values()) == {None}
    assert line["cost_source"].startswith("unavailable:")


@pytest.mark.parametrize("dispatch", ["../outside", "", "link"])
def test_a_dispatch_id_never_reaches_outside_the_reports_dir(store, dispatch):
    _write_report(store, "placeholder", "")
    outside = store["data_dir"] / "outside.md"
    outside.write_text(_report(dispatch or "x"), encoding="utf-8")
    if dispatch == "link":
        (store["data_dir"] / "unified_reports" / "link.md").symlink_to(outside)

    _commit(store, _timeout(dispatch=dispatch))

    [line] = _lines(store)
    assert set(line["tokens"].values()) == {None}


def test_one_gate_seat_run_counts_once_beside_its_old_cost_event(store):
    record = _timeout()
    _write_report(store, record["dispatch_id"], _report(record["dispatch_id"]))
    provider_costs.emit_provider_cost(
        PROVIDER, MODEL, 5737, 2077, 0.01, dispatch_id=record["dispatch_id"],
        project_id=store["project"],
    )
    store["ledger"].parent.mkdir(parents=True, exist_ok=True)
    legacy = provider_costs.caller_costs_path(store["project"])
    if legacy != store["ledger"]:
        with store["ledger"].open("a", encoding="utf-8") as handle:
            handle.write(legacy.read_text(encoding="utf-8"))

    _commit(store, record)
    _commit(store, record)

    totals = cost_ledger.aggregate_runs(store["ledger"])
    assert len(totals.runs) == 1
    assert totals.legacy_lines == 1


# ---------------------------------------------------------------------------
# The 2026-12-23 lines: a refusal is zero, a run that started books its tokens
# ---------------------------------------------------------------------------

REFUSAL = ("no report for deepseek-gate-pr4242-1 (rc=1): stdout: delivery_refused: "
           "paid_lane_daily_budget_exceeded | stderr: ")
SPENT = {"input": 5737, "output": 2077, "cache_hit": 16256}


def _request(dispatch_id: str = "deepseek-gate-pr4242-1", execution_id: str = EXEC_A) -> dict:
    return {"gate": GATE, "pr_number": PR, "pr_id": "", "branch": "dispatch/k3-2b", "commit_sha": HEAD,
            "dispatch_id": dispatch_id, "provider": PROVIDER, "model": MODEL, "execution_id": execution_id}


def _fail_run(store, reason: str, detail: str) -> dict:
    """The real failure writer: its record names no dispatch id, the request does."""
    return gate_recorder.record_failure(
        gate=GATE, pr_number=PR, pr_id="", request_payload=_request(),
        result={"reason": reason, "reason_detail": detail, "duration_seconds": 901.0,
                "partial_output_lines": 0, "runner_pid": 4321},
        requests_dir=store["state_dir"] / "review_gates" / "requests", results_dir=store["results_dir"],
    )


def _write_receipts(store, *receipts: dict) -> None:
    base = {"dispatch_id": "deepseek-gate-pr4242-1", "provider": PROVIDER, "token_usage": SPENT}
    (store["state_dir"] / "t0_receipts.ndjson").write_text(
        "".join(json.dumps({**base, **receipt}) + "\n" for receipt in receipts), encoding="utf-8")


def _assert_priced(line: dict) -> None:
    assert (line["tokens"]["input_uncached"], line["tokens"]["output"], line["tokens"]["cache_hit"]) == (
        5737, 2077, 16256)
    assert line["cost_usd"] > 0


def test_a_budget_refusal_books_a_measured_zero_the_gate_lets_through(store):
    record = _fail_run(store, "harness_lane_dispatch_error", REFUSAL)
    _commit(store, record)

    [line] = _lines(store)
    assert set(line["tokens"].values()) == {0} and len(line["tokens"]) == 5
    assert line["usage_completeness"] == "complete" and line["cost_usd"] == 0
    assert line["cost_source"] == "unavailable:paid_lane_daily_budget_exceeded"
    later = date.fromisoformat(line["occurred_from"][:10]) + timedelta(days=1)
    assert cost_ledger_meetpoort.verdict(cost_ledger.aggregate_runs(store["ledger"]), later).offenders == ()


@pytest.mark.parametrize("reason,detail", [
    ("timeout", "the run exceeded 900 s; stderr: delivery_refused"),
    ("validation_failed", "no_verdict_block: gate output has no verdict"),
    ("harness_lane_dispatch_error", REFUSAL),
], ids=["deadline", "no-verdict", "refusal-text-beside-usage"])
def test_a_started_run_books_the_usage_on_its_receipt(store, reason, detail):
    zeros = "token_usage:\n  input: 0\n  output: 0\n  cache_read: 0\n"
    _write_report(store, "deepseek-gate-pr4242-1", _report("deepseek-gate-pr4242-1", zeros))
    _write_receipts(store, {})

    record = _fail_run(store, reason, detail)
    _commit(store, record)

    [line] = _lines(store)
    _assert_priced(line)


def test_a_harvested_receipt_books_its_cache_write(store):
    _write_receipts(store, {"token_usage": {
        "input": 10, "output": 20, "cache_read": 30, "cache_creation_5m": 40, "cache_creation_1h": 0}})

    _fail_run(store, "timeout", "deadline")

    [line] = _lines(store)
    assert line["tokens"] == {"input_uncached": 10, "cache_hit": 30, "output": 20,
                              "cache_write_5m": 40, "cache_write_1h": 0}


@pytest.mark.parametrize("reason,detail", [
    ("harness_lane_dispatch_error", "RuntimeError: the lane crashed"),
    ("timeout", "stderr tail: delivery_refused"),
], ids=["crash", "timeout-quoting-a-refusal"])
def test_a_run_without_usage_stays_unknown(store, reason, detail):
    record = _fail_run(store, reason, detail)
    _commit(store, record)

    [line] = _lines(store)
    assert set(line["tokens"].values()) == {None}
    assert line["cost_usd"] is None


@pytest.mark.parametrize("receipts", [
    [{"dispatch_id": "deepseek-gate-pr4242-10"}],
    [{"project_id": "other-project"}],
    [{"provider": "glm-harness"}],
    [{"token_usage": None}],
    [{"token_usage": "nonsense"}],
    [{"token_usage": {**SPENT, "unavailable": True}}],
    [{"token_usage": {"input": "5", "output": None}}],
    [{}, {"token_usage": {"input": 1, "output": 1}}],
], ids=["other-id", "other-tenant", "other-provider", "null", "malformed", "unavailable", "bad-counts", "disagree"])
def test_a_receipt_that_is_not_this_runs_usage_books_unknown(store, receipts):
    _write_receipts(store, *receipts)

    _fail_run(store, "timeout", "deadline")

    [line] = _lines(store)
    assert set(line["tokens"].values()) == {None}


def test_an_unreadable_receipt_ledger_books_unknown_and_says_so(store, caplog):
    (store["state_dir"] / "t0_receipts.ndjson").mkdir(parents=True)

    with caplog.at_level(logging.WARNING, logger="panel_leg_cost"):
        assert panel_leg_cost.stored_receipt_token_usage(
            store["state_dir"], provider=PROVIDER, dispatch_id="deepseek-gate-pr4242-1",
            project_id=PROJECT) is None

    assert "unreadable" in caplog.text


def test_a_builder_dispatch_id_on_the_request_is_never_read(store):
    _write_receipts(store, {"dispatch_id": "fix-builder-dispatch"})

    gate_recorder.record_failure(
        gate=GATE, pr_number=PR, pr_id="", request_payload=_request("fix-builder-dispatch"),
        result={"reason": "timeout", "reason_detail": "deadline", "duration_seconds": 901.0,
                "partial_output_lines": 0, "runner_pid": 4321},
        requests_dir=store["state_dir"] / "review_gates" / "requests", results_dir=store["results_dir"],
    )

    [line] = _lines(store)
    assert set(line["tokens"].values()) == {None}
