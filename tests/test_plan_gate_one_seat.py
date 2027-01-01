"""P2 of track plan-gate-alleen-voor-architectuur: one seat, a second on BLOCK, every plan version read.

Operator decision 17-10: the plan-gate runs ONE seat (codex). When that seat
returns BLOCK, the escalation seat (opus) reads the same plan in the same run
and the rule decides over both verdicts.

P9 (operator decision 2026-12-12, B-20261212-b0205cce): that one read round
clears the gate on PASS or REVISE and holds it on BLOCK. No second model decides
and no path writes an open item.

The gate-level tests drive the REAL ``run_plan_gate_for_track`` and the REAL
``run_panel``; only the lane is a fake (one scripted answer per provider,
every call recorded in order), and the seat ledger is a per-test file read
back from disk.
"""
from __future__ import annotations

import json
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parent.parent
for _p in (str(_REPO / "scripts" / "lib"), str(_REPO / "scripts")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import schema_migration
import tracks
import track_reconciler
import planning_cli
import plan_gate_enforcement as pge
import plan_gate_panel as pgp
import plan_gate_tiebreaker as pgt
import vendor_policy
from ndjson_hash_chain import walk_chain
from test_vendor_policy import approve, probe

_MIGRATIONS = _REPO / "schemas" / "migrations"


@pytest.fixture(autouse=True)
def _stub_reconciler(monkeypatch):
    """The minimal store below has no deliverable columns; the reconciler is out of scope."""
    monkeypatch.setattr(track_reconciler, "reconcile_track", lambda *a, **k: None)


def _bootstrap(tmp_path: Path) -> Path:
    state_dir = tmp_path / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(state_dir / "runtime_coordination.db"))
    conn.execute(
        "CREATE TABLE IF NOT EXISTS dispatches (id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "dispatch_id TEXT NOT NULL, project_id TEXT NOT NULL DEFAULT 'vnx-dev', "
        "state TEXT NOT NULL DEFAULT 'queued', terminal_id TEXT, track TEXT, "
        "priority TEXT DEFAULT 'P2', pr_ref TEXT, gate TEXT, "
        "attempt_count INTEGER NOT NULL DEFAULT 0, bundle_path TEXT, "
        "created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')), "
        "updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')), "
        "expires_after TEXT, metadata_json TEXT DEFAULT '{}', "
        "operator_approved_at TEXT, output_kind TEXT, output_ref TEXT, "
        "UNIQUE(dispatch_id, project_id))"
    )
    conn.execute(
        "CREATE TABLE IF NOT EXISTS coordination_events (id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "event_id TEXT, event_type TEXT, entity_type TEXT, entity_id TEXT, from_state TEXT, "
        "to_state TEXT, actor TEXT, reason TEXT, metadata_json TEXT, occurred_at TEXT, project_id TEXT)"
    )
    conn.commit()
    for version, filename in [
        (22, "0022_track_layer.sql"),
        (24, "0024_tracks_tenant_scoping.sql"),
        (27, "0027_planning_horizon_and_deliverable_view.sql"),
        (28, "0028_tracks_derived_status.sql"),
        (29, "0029_track_type_discriminator.sql"),
        (30, "0030_track_oi_resolved_at.sql"),
        (33, "0033_track_decision_ref.sql"),
    ]:
        schema_migration.apply_script_if_below(
            conn, version, (_MIGRATIONS / filename).read_text(encoding="utf-8"),
        )
        conn.commit()
    conn.close()
    return state_dir


def _resolution_reason(state_dir: Path, track_id: str) -> str:
    conn = sqlite3.connect(str(state_dir / "runtime_coordination.db"))
    try:
        row = conn.execute(
            "SELECT resolution_reason FROM track_open_items "
            "WHERE track_id = ? AND project_id = 'p1' AND oi_id = ? AND link_type = 'blocks'",
            (track_id, planning_cli._plan_blocker_oi(track_id)),
        ).fetchone()
        return (row[0] if row else "") or ""
    finally:
        conn.close()


def _seat_report(verdict: str, findings=(), rationale: str = "seat rationale") -> str:
    body = json.dumps({
        "verdict": verdict, "blocking_findings": list(findings), "rationale": rationale,
    })
    return f"The review.\n```{pgp.VERDICT_FENCE}\n{body}\n```\n"


class _Lanes:
    """One scripted answer per seat provider; every model call is recorded in order."""

    def __init__(self, seats: dict):
        self.seats = seats
        self.calls: list = []

    def __call__(self, provider, model_arg, instruction, dispatch_id):
        self.calls.append({"provider": provider, "instruction": instruction})
        if provider not in self.seats:
            raise RuntimeError(f"no report from {provider}")
        return self.seats[provider]

    def seat_providers(self) -> list:
        return [c["provider"] for c in self.calls]


def _write_config(tmp_path: Path) -> Path:
    cfg = tmp_path / "plan_gate_panel.yaml"
    cfg.write_text(
        "version: 1\n"
        "default_seat: codex\n"
        "escalation_seat: opus\n"
        "seats:\n"
        "  - {label: opus, provider: claude, model_arg: opus}\n"
        "  - {label: kimi, provider: kimi, model_arg: kimi-k3}\n"
        "  - {label: codex, provider: codex, model_arg: gpt-test}\n",
        encoding="utf-8",
    )
    return cfg


@pytest.fixture
def gate(tmp_path, monkeypatch):
    """A seeded track, an isolated seat ledger and the panel config."""
    monkeypatch.delenv("VNX_DATA_DIR", raising=False)
    state_dir = _bootstrap(tmp_path)
    tracks.create_track(state_dir, "feat-p2", "p1", "t", "shipped", phase="queued")
    assert planning_cli._seed_plan_blocker(state_dir, "feat-p2", "p1")
    ledger = tmp_path / ".vnx-attest" / "plan-gate-seats.ndjson"
    monkeypatch.setattr(pgp, "_resolve_seat_ledger_path", lambda data_dir: ledger)
    monkeypatch.setattr(planning_cli, "_emit_plan_gate_pass_record", lambda **kw: True)

    class _Gate:
        def __init__(self):
            self.state_dir = state_dir
            self.ledger = ledger
            self.lanes = None

        def configure(self, *, lanes: _Lanes) -> None:
            cfg = _write_config(tmp_path)
            monkeypatch.setattr(pgp, "_default_panel_config_path", lambda: cfg)
            monkeypatch.setattr(pgp, "_make_default_dispatcher", lambda *a, **k: lanes)
            self.lanes = lanes

        def run(self, plan_text: str, **kw):
            doc = tmp_path / "plan.md"
            doc.write_text(plan_text, encoding="utf-8")
            kw.setdefault("dispatch_paths", "scripts/lib/some_utility.py")
            return planning_cli.run_plan_gate_for_track(
                state_dir=state_dir, track_id="feat-p2", project_id="p1", doc=str(doc), **kw,
            )

        def rounds(self) -> list:
            if not ledger.exists():
                return []
            return [
                rec for _ln, rec, _h in walk_chain(ledger)
                if rec.get("type") == pgt.ROUND_RECORD_TYPE
            ]

        def facts(self):
            return pge.track_plan_facts(state_dir / "runtime_coordination.db", "feat-p2", "p1")

        def decision_ref(self) -> dict:
            return json.loads(tracks.get_track(state_dir, "feat-p2", "p1")["decision_ref"])

    return _Gate()


# --------------------------------------------------------------------------
# One default seat, one readable PASS certifies
# --------------------------------------------------------------------------

def test_a_single_default_seat_pass_certifies_the_gate(gate):
    """Without --panel-seats the run dispatches ONE seat, codex, and its one PASS clears the gate."""
    lanes = _Lanes({"codex": _seat_report("pass"), "claude": _seat_report("pass"),
                    "kimi": _seat_report("pass")})
    gate.configure(lanes=lanes)

    outcome = gate.run("## Problem\nplan version one\n")

    assert lanes.seat_providers() == ["codex"]
    assert outcome.exit_code == 0
    assert outcome.decision == "PASS"
    assert "1 pass / 0 revise / 0 block" in _resolution_reason(gate.state_dir, "feat-p2")
    (record,) = gate.rounds()
    assert record["seat_verdicts"][0]["verdict"] == "pass", "a PASS round is on record too"


def test_a_minimal_variant_still_runs_the_default_seat(gate):
    """The governance variant no longer sizes the panel: a docs-only plan still gets its seat."""
    lanes = _Lanes({"codex": _seat_report("pass")})
    gate.configure(lanes=lanes)

    outcome = gate.run("## Problem\nREADME update\n", dispatch_paths="docs/operations/x.md")
    assert lanes.seat_providers() == ["codex"]
    assert outcome.decision == "PASS"
    assert outcome.variant == "minimal"


def test_a_heavy_profile_runs_both_seats_from_the_start_on_a_docs_path(gate, monkeypatch):
    """Gate profile P4: heavy on a docs path runs codex AND opus in the first round, quorum 2."""
    monkeypatch.setenv("VNX_GOVERNANCE_PROFILE", "heavy")
    lanes = _Lanes({"codex": _seat_report("pass"), "claude": _seat_report("pass")})
    gate.configure(lanes=lanes)

    outcome = gate.run("## Problem\nREADME update\n", dispatch_paths="docs/operations/x.md")

    assert sorted(lanes.seat_providers()) == ["claude", "codex"]
    assert outcome.decision == "PASS"
    assert "2 pass / 0 revise / 0 block" in _resolution_reason(gate.state_dir, "feat-p2")


def test_a_malformed_profile_refuses_the_plan_gate_before_any_seat_runs(gate, monkeypatch):
    """A profile that is not light/standard/heavy refuses the run: no seat is dispatched."""
    monkeypatch.setenv("VNX_GOVERNANCE_PROFILE", "zwaar")
    lanes = _Lanes({"codex": _seat_report("pass")})
    gate.configure(lanes=lanes)

    outcome = gate.run("## Problem\nREADME update\n", dispatch_paths="docs/operations/x.md")

    assert lanes.calls == []
    assert outcome.exit_code != 0
    assert "VNX_GOVERNANCE_PROFILE" in (outcome.error or "")


def test_an_operator_override_with_several_seats_keeps_the_quorum_of_two(gate):
    """--panel-seats codex,kimi: codex PASS, kimi unreadable -> one readable verdict is below quorum."""
    lanes = _Lanes({
        "codex": _seat_report("pass"),
        "kimi": f"```{pgp.VERDICT_FENCE}\nnot json at all\n```\n",
        "claude": _seat_report("pass"),
    })
    gate.configure(lanes=lanes)

    outcome = gate.run("## Problem\nplan version one\n", panel_seats="codex,kimi")

    assert set(lanes.seat_providers()) == {"codex", "kimi"}
    assert (outcome.decision, outcome.exit_code) == ("INCOMPLETE", 1)
    assert gate.facts().blocker == pge.BLOCKER_OPEN
    assert "below quorum (2)" in outcome.result["summary"]["rationale"]
    assert outcome.chosen_by == "operator"
    assert "OVERRIDES the default seat codex" in outcome.gov_trace


# --------------------------------------------------------------------------
# A second seat on BLOCK
# --------------------------------------------------------------------------

def test_a_block_from_the_default_seat_runs_the_escalation_seat(gate):
    """codex BLOCK -> opus reads the same plan in the same run; the rule decides over both."""
    lanes = _Lanes({
        "codex": _seat_report("block", ["the migration cannot be rolled back"]),
        "claude": _seat_report("revise", ["name the rollback"]),
    })
    gate.configure(lanes=lanes)

    outcome = gate.run("## Problem\nplan version one\n")

    assert lanes.seat_providers() == ["codex", "claude"]
    assert "plan version one" in lanes.calls[1]["instruction"]
    assert [p["label"] for p in outcome.result["panelists"]] == ["codex", "opus"]
    assert outcome.decision == "BLOCK"
    assert "BLOCK" in outcome.result["summary"]["rationale"]


def test_a_revise_from_the_default_seat_does_not_escalate(gate):
    lanes = _Lanes({"codex": _seat_report("revise", ["split the PR"]),
                    "claude": _seat_report("pass")})
    gate.configure(lanes=lanes)

    outcome = gate.run("## Problem\nplan version one\n")

    assert lanes.seat_providers() == ["codex"]
    assert outcome.decision == "REVISE"


def test_a_block_with_an_unreadable_escalation_seat_names_the_block_not_the_quorum():
    """Default composition, quorum 1: the reason is the BLOCK, not a missing second voice."""
    codex = pgp.PanelistResult(label="codex", provider="codex", verdict="block",
                               dispatched=True, seat_status=pgp.SEAT_SCORED)
    opus = pgp.PanelistResult(label="opus", provider="claude", dispatched=True,
                              parse_error=True, seat_status=pgp.SEAT_UNPARSEABLE_FENCE)
    with_quorum_one = pgp.apply_panel_rule([codex, opus], quorum=1)
    assert with_quorum_one["decision"] == "REVISE"
    assert "1 BLOCK verdict" in with_quorum_one["rationale"]
    assert "below quorum" in pgp.apply_panel_rule([codex, opus])["rationale"]


def test_one_readable_pass_certifies_under_quorum_one_and_a_no_verdict_seat_still_blocks_it():
    passed = pgp.PanelistResult(label="codex", provider="codex", verdict="pass",
                                dispatched=True, seat_status=pgp.SEAT_SCORED)
    silent = pgp.PanelistResult(label="opus", provider="claude", dispatched=True,
                                no_verdict=True, seat_status=pgp.SEAT_LANE_NO_ANSWER)
    assert pgp.apply_panel_rule([passed], quorum=1)["decision"] == "PASS"
    assert pgp.apply_panel_rule([passed, silent], quorum=1)["decision"] == "REVISE"
    assert pgp.apply_panel_rule([silent], quorum=1)["decision"] == "INFRA_FAIL"


# --------------------------------------------------------------------------
# P9: one read round clears on PASS or REVISE, BLOCK holds
# --------------------------------------------------------------------------

PLAN = "## Problem\nplan version one\n"


def test_a_revise_clears_the_gate_with_one_seat_and_no_open_item(gate):
    findings = ["split the PR", "name the rollback"]
    lanes = _Lanes({"codex": _seat_report("revise", findings)})
    gate.configure(lanes=lanes)

    outcome = gate.run(PLAN)

    assert lanes.seat_providers() == ["codex"], "one seat, no other model"
    assert (outcome.exit_code, outcome.outcome, outcome.decision) == (0, "REVISE", "REVISE")
    assert gate.facts().blocker == pge.BLOCKER_RESOLVED
    reason = _resolution_reason(gate.state_dir, "feat-p2")
    assert "REVISE" in reason and "2 finding(s)" in reason
    (rejected,) = gate.decision_ref()["rejected_alternatives"]
    assert rejected["findings"] == findings
    assert gate.rounds()[0]["seat_verdicts"][0]["findings"] == findings
    shown = json.loads(outcome.stdout_json)
    assert (shown["decision"], shown["resolved"]) == ("REVISE", True)
    text = "\n".join(outcome.stdout_text)
    assert all(f in text for f in findings) and "dispatch brief before building" in text
    assert not list(gate.state_dir.glob("open_items*")), "the plan gate writes no open item"


def test_a_block_holds_the_gate_until_the_plan_changes(gate):
    lanes = _Lanes({"codex": _seat_report("block", ["no rollback"]), "claude": _seat_report("pass")})
    gate.configure(lanes=lanes)

    first = gate.run(PLAN)
    assert (first.exit_code, first.outcome, first.decision) == (2, "BLOCK", "BLOCK")
    assert gate.facts().blocker == pge.BLOCKER_OPEN
    assert gate.decision_ref()["decision"] == "BLOCK"
    assert json.loads(first.stdout_json)["resolved"] is False
    assert "Change the plan, then run again" in first.stderr_lines[-1]

    again = gate.run(PLAN)
    assert lanes.seat_providers() == ["codex", "claude"], "the same plan calls no seat"
    assert (again.exit_code, again.decision) == (2, "PLAN_UNCHANGED")

    lanes.seats["codex"] = _seat_report("pass")
    changed = gate.run("## Problem\nplan version two\n")
    assert lanes.seat_providers() == ["codex", "claude", "codex"]
    assert (changed.exit_code, gate.facts().blocker) == (0, pge.BLOCKER_RESOLVED)


def test_no_readable_verdict_holds_the_gate_and_leaves_the_version_unread(gate):
    lanes = _Lanes({})
    gate.configure(lanes=lanes)

    outcome = gate.run(PLAN)

    assert (outcome.exit_code, outcome.decision) == (1, "INFRA_FAIL")
    assert gate.facts().blocker == pge.BLOCKER_OPEN
    assert set(lanes.seat_providers()) == {"codex"}
    lanes.seats["codex"] = _seat_report("revise", ["x"])
    assert gate.run(PLAN).exit_code == 0, "an unread version gets its seat round again"


@pytest.mark.parametrize("silent", [None, "a prose review without a verdict"])
def test_a_revise_next_to_an_unread_required_seat_does_not_clear(gate, silent):
    """A security path needs both seats: one REVISE and one seat without a verdict is no read round."""
    seats = {"codex": _seat_report("revise", ["x"])}
    if silent:
        seats["claude"] = silent
    gate.configure(lanes=_Lanes(seats))

    outcome = gate.run(PLAN, dispatch_paths=".github/workflows/vnx-ci.yml")

    assert (outcome.exit_code, outcome.decision) == (1, "INCOMPLETE")
    assert gate.facts().blocker == pge.BLOCKER_OPEN


def test_a_version_read_with_revise_before_p9_is_read_once_more_and_clears(gate):
    pgt.record_round(gate.ledger, track_id="feat-p2", project_id="p1", round_number=1,
                     outcome="panel", scored_seats=1, plan_sha256=pgt.plan_sha256(PLAN),
                     seat_verdicts=[{"seat": "codex", "verdict": "revise", "findings": ["x"]}])
    lanes = _Lanes({"codex": _seat_report("revise", ["x"])})
    gate.configure(lanes=lanes)

    assert gate.run(PLAN).exit_code == 0
    assert lanes.seat_providers() == ["codex"]
    assert gate.facts().blocker == pge.BLOCKER_RESOLVED


@pytest.mark.parametrize("verdict, code", [("revise", None), ("block", "plan-gate-unresolved")])
def test_the_required_door_follows_the_read_round(gate, monkeypatch, verdict, code):
    from pathlib import PurePosixPath

    import dispatch_cli as door
    from dispatch_spec import DispatchPath, DispatchSpec

    for key in ("VNX_OVERRIDE_PLAN_GATE", "VNX_OVERRIDE_PLAN_GATE_ENFORCE", "VNX_STATE_DIR"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("VNX_PLAN_GATE_ENFORCE", "required")
    with sqlite3.connect(gate.state_dir / "runtime_coordination.db") as conn:
        conn.execute("UPDATE tracks SET metadata_json = '{\"plan_scope\": \"architecture\"}'")
    gate.configure(lanes=_Lanes({"codex": _seat_report(verdict, ["x"]), "claude": _seat_report(verdict, ["x"])}))
    gate.run(PLAN)

    refusal = door._check_track_link_verdict(DispatchSpec(
        schema_version=1, project_id="p1", dispatch_id="d-p9", staging_id="s1",
        instruction_file=Path("/fake"), role="backend-developer", target_slot="T1", gate="codex_gate",
        dispatch_paths=(DispatchPath(PurePosixPath("scripts/lib/x.py")),), track_id="feat-p2",
    ), state_dir=gate.state_dir)

    assert (refusal and (refusal.code, refusal.severity)) == (code and (code, "blocking"))


@pytest.mark.parametrize("outcome", ["START", "STOP"])
def test_objective_show_still_renders_a_track_a_tiebreaker_cleared(gate, capsys, outcome):
    ref = json.dumps({"decision": f"tiebreak:{outcome}", "reports": ["unified_reports/a.md"],
                      "rejected_alternatives": [], "source": "plan-gate-tiebreak"})
    tracks.set_decision_ref(gate.state_dir, "feat-p2", "p1", ref, actor="system")

    assert planning_cli.main(["objective", "show", "feat-p2", "--project-id", "p1",
                              "--state-dir", str(gate.state_dir)]) == 0
    assert f"tiebreak:{outcome} (1 report(s), 0 rejected alternative(s))" in capsys.readouterr().out


def test_the_round_record_carries_the_plan_hash_and_the_seat_verdicts(gate):
    lanes = _Lanes({"codex": _seat_report("revise", ["split the PR"], "too big")})
    gate.configure(lanes=lanes)
    plan = "## Problem\nplan version one\n"

    gate.run(plan)

    (record,) = gate.rounds()
    assert record["plan_sha256"] == pgt.plan_sha256(plan)
    assert record["seat_verdicts"] == [{
        "seat": "codex", "verdict": "revise", "findings": ["split the PR"],
        "rationale": "too big",
    }]
    assert record["scored_seats"] == 1
    assert record["governance_variant"] == "default"


# --------------------------------------------------------------------------
# The routing rule over plan versions
# --------------------------------------------------------------------------

def _version(key, *, read=True, verdicts=()):
    return pgt.PlanVersion(
        key=key, plan_sha256="" if key.startswith("legacy:") else key,
        read=read, seat_verdicts=list(verdicts),
    )


@pytest.mark.parametrize("version, action", [
    (_version("abc", verdicts=[{"verdict": "block"}]), "plan_unchanged"),
    (_version("abc", verdicts=[{"verdict": "revise"}]), "seat_round"),
    (_version("other", verdicts=[{"verdict": "block"}]), "seat_round"),
    (_version("abc", read=False, verdicts=[{"verdict": "block"}]), "seat_round"),
    (_version("abc", verdicts=["not a mapping", {}, {"verdict": None}]), "seat_round"),
])
def test_only_a_read_block_on_this_version_stops_the_seat_round(version, action):
    assert pgt.route_plan_gate([version], "abc").action == action


@pytest.mark.parametrize("decision, verdicts, expected", [
    ("PASS", ["pass"], "PASS"),
    ("REVISE", ["revise"], "REVISE"),
    ("REVISE", ["pass", "revise"], "REVISE"),
    ("PASS", ["pass", "block"], "BLOCK"),
    ("REVISE", ["block", "no-verdict"], "BLOCK"),
    ("REVISE", ["pass", "no-verdict"], "INCOMPLETE"),
    ("REVISE", ["revise", "no-verdict"], "INCOMPLETE"),
    ("REVISE", [], "INCOMPLETE"),
    ("REVISE", [None], "INCOMPLETE"),
    ("REVISE", ["REVISE?"], "INCOMPLETE"),
    ("INFRA_FAIL", ["abstain"], "INFRA_FAIL"),
    (None, ["revise"], "INCOMPLETE"),
    ("SOMETHING", ["revise"], "INCOMPLETE"),
])
def test_round_result_clears_on_positive_evidence_only(decision, verdicts, expected):
    said = [{"seat": "s", "verdict": v} for v in verdicts]
    assert pgt.round_result(decision, said, quorum=1) == expected


def test_plan_versions_reads_legacy_records_as_one_version_each(tmp_path):
    """A record without a hash is a version of its own; one without scored_seats is unread."""
    from ndjson_hash_chain import append_chained_entry

    ledger = tmp_path / "seats.ndjson"
    append_chained_entry(ledger, {  # written before 2026-09-06: no scored_seats, no hash
        "type": pgt.ROUND_RECORD_TYPE, "track_id": "t", "project_id": "p1",
        "round": 1, "outcome": "panel",
    })
    pgt.record_round(ledger, track_id="t", project_id="p1", round_number=2,
                     outcome="panel", scored_seats=1)
    pgt.record_round(ledger, track_id="t", project_id="p1", round_number=3,
                     outcome="panel", scored_seats=0, plan_sha256="h1")
    pgt.record_round(ledger, track_id="t", project_id="p1", round_number=4,
                     outcome="panel", scored_seats=1, plan_sha256="h1",
                     seat_verdicts=[{"seat": "codex", "verdict": "revise"}])
    pgt.record_round(ledger, track_id="t", project_id="p1", round_number=5,
                     outcome="tiebreak:START", plan_sha256="h1")

    versions = pgt.plan_versions(ledger, "t", "p1")

    assert [(v.key, v.read) for v in versions] == [
        ("legacy:0", False), ("legacy:1", True), ("h1", False), ("h1", True),
    ]
    assert versions[-1].seat_verdicts == [{"seat": "codex", "verdict": "revise"}]


# --------------------------------------------------------------------------
# Composition, config and prompts
# --------------------------------------------------------------------------

def test_compose_panel_default_and_override(tmp_path):
    cfg = _write_config(tmp_path)
    default = pgp.compose_panel(config_path=cfg)
    assert [s["label"] for s in default.seats] == ["codex"]
    assert default.escalation["label"] == "opus"
    assert (default.quorum, default.chosen_by) == (1, "default")

    override = pgp.compose_panel(["kimi", "codex"], config_path=cfg)
    assert [s["label"] for s in override.seats] == ["kimi", "codex"]
    assert override.escalation is None
    assert (override.quorum, override.chosen_by) == (2, "operator")
    assert pgp.compose_panel(["opus"], config_path=cfg).quorum == 1


def test_compose_panel_falls_back_to_codex_and_opus_without_a_config(tmp_path):
    composition = pgp.compose_panel(config_path=tmp_path / "absent.yaml")
    assert [s["label"] for s in composition.seats] == ["codex"]
    assert composition.escalation["label"] == "opus"


@pytest.mark.parametrize("roles, message", [
    ("default_seat: ghost\nescalation_seat: opus\n", "default_seat 'ghost'"),
    ("default_seat: codex\nescalation_seat: codex\n", "must be different seats"),
    ("default_seat: [codex]\nescalation_seat: opus\n", "default_seat must be a seat label"),
])
def test_compose_panel_fails_loud_on_a_bad_seat_role(tmp_path, roles, message):
    cfg = tmp_path / "plan_gate_panel.yaml"
    cfg.write_text(
        "version: 1\n" + roles + "seats:\n"
        "  - {label: opus, provider: claude, model_arg: opus}\n"
        "  - {label: codex, provider: codex, model_arg: gpt-test}\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match=message):
        pgp.compose_panel(config_path=cfg)


def test_the_shipped_config_runs_codex_then_opus_and_no_tiebreaker():
    shipped = _REPO / "configs" / "plan_gate_panel.yaml"
    composition = pgp.compose_panel(config_path=shipped)
    assert [s["label"] for s in composition.seats] == ["codex"]
    assert composition.escalation["label"] == "opus"
    assert "\ntiebreaker:" not in shipped.read_text(encoding="utf-8")


def test_the_reviewer_prompt_asks_for_architecture_not_line_numbers():
    for text in (
        pgp.build_plan_review_instruction("## Problem\n", "feat-p2"),
        pgp.build_plan_review_instruction_fileref("/tmp/plan.md", "feat-p2", "/tmp/r.md"),
    ):
        for subject in ("Scope", "PR split", "Decisions and ADRs", "Feasibility"):
            assert subject in text
        assert "line numbers" in text
        assert "test details" in text
        assert "PR review" in text


# --------------------------------------------------------------------------
# One vendor (ADR-131): both seats from it, and no start of another vendor
# --------------------------------------------------------------------------
_VENDORS = {"anthropic": ("claude", "opus", "sonnet"), "openai": ("codex", "gpt-6-astra", "gpt-5.5")}
_PLAN = "## Problem\nplan version one\n"


class _Models(_Lanes):
    """One scripted answer per model; a model without one runs into a time-out. Every start is recorded."""

    def __call__(self, provider, model_arg, instruction, dispatch_id):
        self.calls.append((provider, model_arg))
        if model_arg not in self.seats:
            raise TimeoutError("no report")
        return self.seats[model_arg]


def _single(gate, vendor, models, answers, **rows):
    approve(gate.state_dir, VNX_VENDORS="single", VNX_SINGLE_VENDOR=vendor,
            VNX_PROVIDER_ACCESS=json.dumps({vendor: {"access": "subscription"}}), **rows)
    for model in models:
        probe(gate.state_dir, model, vendor, ts=(datetime.now(timezone.utc) - timedelta(hours=1)).isoformat())
    gate.configure(lanes=_Models(answers))


def _seat_records(gate):
    return [rec for _ln, rec, _h in walk_chain(gate.ledger) if rec.get("type") == pgp.SEAT_RECORD_TYPE]


@pytest.mark.parametrize("vendor", sorted(_VENDORS))
@pytest.mark.parametrize("answer, paths, decision, said", [
    (_seat_report("pass"), "docs/x.md", "PASS", ["pass"]),
    (_seat_report("block", ["x"]), "docs/x.md", "BLOCK", ["block", "no-verdict"]),
    (_seat_report("pass"), "schemas/migrations/0099_x.sql", "INCOMPLETE", ["pass", "no-verdict"]),
    (None, "docs/x.md", "INFRA_FAIL", ["no-verdict"]), ("", "docs/x.md", "INFRA_FAIL", ["no-verdict"]),
    ("prose, and no verdict", "docs/x.md", "INFRA_FAIL", ["no-verdict"])])
def test_one_vendor_gives_every_seat_and_a_silent_seat_is_no_verdict(gate, vendor, answer, paths, decision, said):
    lane, first, second = _VENDORS[vendor]
    _single(gate, vendor, (first, second), {} if answer is None else {first: answer})
    outcome = gate.run(_PLAN, dispatch_paths=paths)
    assert outcome.decision == decision and (outcome.exit_code == 0) == (decision == "PASS")
    assert list(dict.fromkeys(gate.lanes.calls)) == [(lane, first), (lane, second)][:len(said)]
    (round_record,), seats = gate.rounds(), _seat_records(gate)
    assert [s["verdict"] for s in round_record["seat_verdicts"]] == [s["verdict"] for s in seats] == said
    for record in (round_record, *seats):
        assert (record["single_vendor"], record["vendor"], record["second_is"]) == (True, vendor, "other_model")
    assert f"; single vendor {vendor} (other_model)" in round_record["gov_trace"]


@pytest.mark.parametrize("models, rows, run, code", [
    (["opus"], {"VNX_REVIEW_SAME_MODEL_GATES": "claude_gate"}, {}, "reading_not_accepted"),
    (["opus"], {"VNX_REVIEW_SAME_MODEL_GATES": "claude_gate"}, {"panel_seats": "opus"}, "reading_not_accepted"),
    (["opus"], {}, {}, "same_model_not_allowed: the plan-gate needs 2 seats and anthropic can give 1"),
    ([], {}, {}, "models_unmeasured"), (["opus", "sonnet"], {}, {"panel_seats": "opus,codex"}, "vendor_not_configured: codex"),
    (["opus", "sonnet"], {"VNX_SINGLE_VENDOR": "nobody"}, {}, "vendors_unreadable")])
def test_one_vendor_refuses_before_any_lane_starts(gate, models, rows, run, code):
    passes = {name: _seat_report("pass") for name in ("opus", "sonnet", "gpt-test")}
    _single(gate, "anthropic", models, passes)
    with sqlite3.connect(gate.state_dir / "runtime_coordination.db") as conn:
        if "VNX_SINGLE_VENDOR" in rows:  # a value the writer refuses, so straight into the row
            conn.execute("UPDATE project_config SET config_value = 'nobody' WHERE config_key = 'VNX_SINGLE_VENDOR'")
    if "VNX_SINGLE_VENDOR" not in rows:
        approve(gate.state_dir, **rows)
    outcome = gate.run(_PLAN, **run)
    assert code in outcome.error and outcome.exit_code == 1
    assert gate.lanes.calls == [] and gate.rounds() == []
    with pytest.raises(vendor_policy.VendorRefused, match=code):  # the preview gives the same answer
        planning_cli._dry_run_track(gate.state_dir, "feat-p2", "p1", run_kwargs=run, min_goal_chars=1)


def test_named_seats_and_the_profile_under_one_vendor(gate, tmp_path):
    _single(gate, "anthropic", ["sonnet", "opus"], {})
    cfg = tmp_path / "shared.yaml"
    cfg.write_text("seats:\n  - {label: a, provider: claude, model_arg: opus}\n"
                   "  - {label: b, provider: claude, model_arg: claude-opus-4-8}\n", encoding="utf-8")
    store = {"config_path": cfg, "project_id": "p1", "state_dir": gate.state_dir}
    named = pgp.compose_panel(["a"], **store)
    assert (named.seats, named.quorum) == ([{"label": "opus", "provider": "claude", "model_arg": "opus"}], 1)
    with pytest.raises(vendor_policy.VendorRefused, match="reading_not_accepted"):
        pgp.compose_panel(["a", "b"], **store)
    with pytest.raises(ValueError, match="asks for 3 seats and anthropic can give 2"):
        pgp.compose_panel(profile_seats=3, **store)
    with pytest.raises(vendor_policy.VendorRefused, match="vendors_unreadable"):
        pgp.compose_panel(**{**store, "project_id": None})
    approve(gate.state_dir, VNX_VENDORS="multi")
    with pytest.raises(ValueError, match="share provider family 'anthropic'"):
        pgp.compose_panel(**store)


def test_multi_keeps_its_composition_and_its_records(gate, tmp_path):
    approve(gate.state_dir, VNX_VENDORS="multi", VNX_SINGLE_VENDOR="anthropic")
    for cfg in (_write_config(tmp_path), _REPO / "configs" / "plan_gate_panel.yaml", tmp_path / "absent.yaml"):
        for kw in ({}, {"requested_labels": ["opus", "codex"]}, {"profile_seats": 3}, {"dispatch_paths": ["schemas/x.sql"]}):
            assert pgp.compose_panel(config_path=cfg, project_id="p1", state_dir=gate.state_dir, **kw) == (
                pgp.compose_panel(config_path=cfg, **kw))
    gate.configure(lanes=_Lanes({"codex": "prose, and no verdict"}))
    gate.run(_PLAN)
    (round_record,), (seat,) = gate.rounds(), _seat_records(gate)
    assert seat["verdict"] == "abstain"
    chain = {"prev_hash", "entry_hash"}
    assert set(seat) - chain == {"type", "track_id", "project_id", "panelist_id", "model", "verdict", "responded", "parse_error",
                                 "no_verdict", "seat_status", "run_at", "raw_output"}
    assert set(round_record) - chain == {"type", "track_id", "project_id", "round", "outcome", "model", "governance_variant",
                                         "gov_trace", "scored_seats", "plan_sha256", "seat_verdicts", "recorded_at"}
