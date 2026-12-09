"""tests/test_promotion_mandate.py - VNX_T0_PROMOTION_MANDATE (ADR-056, B-20261120-4f5d8549, P8)."""
from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parent.parent
for _p in (_ROOT / "scripts" / "lib", _ROOT / "scripts"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import actor_class  # noqa: E402
import config_registry  # noqa: E402
import config_store_db  # noqa: E402
import plan_gate_enforcement as pge  # noqa: E402
import plan_gate_evidence  # noqa: E402
import planning_cli  # noqa: E402
import tracks as tracks_lib  # noqa: E402

PID = "vnx-dev"
TRACK = "trk-1"
G = pge.PromotionGrant
OPEN, DONE = pge.UNRESOLVED, pge.PASSED


def _state(tmp_path: Path, mandate: "str | None") -> Path:
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    conn = sqlite3.connect(str(state_dir / "runtime_coordination.db"))
    config_store_db.ensure_config_tables(conn)
    if mandate is not None:
        conn.execute("INSERT INTO project_config (project_id, config_key, config_value, updated_by) "
                     "VALUES (?, 'VNX_T0_PROMOTION_MANDATE', ?, 'operator')", (PID, mandate))
    conn.commit()
    conn.close()
    return state_dir


def _refusal(monkeypatch, tmp_path, *, mandate, cls, opt_in, grant, plan, kind="pr", track=TRACK,
             corrupt=False):
    monkeypatch.setattr(actor_class, "derive", lambda: cls)
    monkeypatch.setattr(tracks_lib, "track_autonomous_promotion_eligible", lambda *a, **k: opt_in)
    monkeypatch.setattr(planning_cli, "_promotion_grant", lambda *a: grant)
    monkeypatch.setattr(pge, "plan_gate_state", lambda *a: plan)
    state_dir = _state(tmp_path, mandate)
    if corrupt:
        (state_dir / "runtime_coordination.db").write_bytes(b"not a sqlite database" * 10)
    return planning_cli._promotion_refusal(state_dir, PID, {"output_kind": kind}, track)


T0, W, UNK, OP = actor_class.T0, "worker", actor_class.UNKNOWN, actor_class.OPERATOR

# (mandate, class, opt_in, grant, OI-PLAN state) -> allowed
CASES = [
    # off (and no row = default off): today's rule, the one allow is opt-in + VERIFIED for the T0
    ("off", T0, True, G.VERIFIED, OPEN, True),
    (None, T0, True, G.VERIFIED, DONE, True),
    ("off", T0, False, G.VERIFIED, DONE, False),
    ("off", T0, True, G.PRESENT_UNSIGNED, DONE, False),
    ("off", T0, True, G.ABSENT, DONE, False),
    ("off", W, True, G.VERIFIED, DONE, False),
    ("off", UNK, True, G.VERIFIED, DONE, False),
    # signed: the mandate replaces the opt-in, VERIFIED still required
    ("signed", T0, False, G.VERIFIED, DONE, True),
    ("signed", T0, False, G.PRESENT_UNSIGNED, DONE, False),
    ("signed", T0, False, G.SIGNATURE_INVALID, DONE, False),
    ("signed", W, False, G.VERIFIED, DONE, False),
    ("signed", UNK, True, G.VERIFIED, DONE, False),
    # plan_gate_cleared: VERIFIED or PRESENT_UNSIGNED plus a resolved OI-PLAN
    ("plan_gate_cleared", T0, False, G.PRESENT_UNSIGNED, DONE, True),
    ("plan_gate_cleared", T0, False, G.VERIFIED, DONE, True),
    ("plan_gate_cleared", T0, False, G.PRESENT_UNSIGNED, OPEN, False),
    ("plan_gate_cleared", T0, False, G.PRESENT_UNSIGNED, pge.UNSUPPORTED, False),
    ("plan_gate_cleared", T0, False, G.ABSENT, DONE, False),
    ("plan_gate_cleared", T0, True, G.SIGNATURE_INVALID, DONE, False),
    ("plan_gate_cleared", W, True, G.PRESENT_UNSIGNED, DONE, False),
    ("plan_gate_cleared", UNK, True, G.VERIFIED, DONE, False),
]


@pytest.mark.parametrize("mandate,cls,opt_in,grant,plan,allowed", CASES)
def test_mandate_table(monkeypatch, tmp_path, mandate, cls, opt_in, grant, plan, allowed):
    refusal, meta = _refusal(monkeypatch, tmp_path, mandate=mandate, cls=cls, opt_in=opt_in,
                             grant=grant, plan=plan)
    assert (refusal is None) is allowed, refusal
    if allowed:
        assert meta == {"mandate": mandate or "off",
                        "grant": {"track_id": TRACK, "project_id": PID, "state": grant.value}}
    else:
        assert meta == {}
    if cls == T0:  # the listing view answers what the promote does
        view = planning_cli._promote_grant_view(tmp_path / "state", PID, TRACK, "pr", {})
        assert view["t0_can_promote"] is allowed


@pytest.mark.parametrize("mandate", ["off", "signed", "plan_gate_cleared", "bogus"])
def test_operator_is_unaffected(monkeypatch, tmp_path, mandate):
    assert _refusal(monkeypatch, tmp_path, mandate=mandate, cls=OP, opt_in=False,
                    grant=G.ABSENT, plan=OPEN) == (None, {})


@pytest.mark.parametrize("mandate", ["off", "signed", "plan_gate_cleared"])
@pytest.mark.parametrize("kind", sorted(tracks_lib.OPERATOR_ONLY_OUTPUT_KINDS))
def test_learning_and_dreaming_never_promoted_by_an_agent(monkeypatch, tmp_path, mandate, kind):
    refusal, _ = _refusal(monkeypatch, tmp_path, mandate=mandate, cls=T0, opt_in=True,
                          grant=G.VERIFIED, plan=DONE, kind=kind)
    assert "never promoted by an agent" in refusal


@pytest.mark.parametrize("stored", ["bogus", "", "PLAN_GATE_CLEARED", "on"])
def test_unknown_stored_value_refuses_and_names_the_key(monkeypatch, tmp_path, stored):
    refusal, _ = _refusal(monkeypatch, tmp_path, mandate=stored, cls=T0, opt_in=True,
                          grant=G.VERIFIED, plan=DONE)
    assert "VNX_T0_PROMOTION_MANDATE" in refusal and repr(stored) in refusal


def test_unreadable_store_refuses(monkeypatch, tmp_path):
    refusal, _ = _refusal(monkeypatch, tmp_path, mandate=None, cls=T0, opt_in=True,
                          grant=G.VERIFIED, plan=DONE, corrupt=True)
    assert "VNX_T0_PROMOTION_MANDATE reads None from project_config_error" in refusal


def test_env_and_override_cannot_grant_the_mandate(monkeypatch, tmp_path):
    monkeypatch.setenv("VNX_T0_PROMOTION_MANDATE", "plan_gate_cleared")
    monkeypatch.setenv("VNX_OVERRIDE_T0_PROMOTION_MANDATE", "plan_gate_cleared")
    refusal, _ = _refusal(monkeypatch, tmp_path, mandate=None, cls=T0, opt_in=False,
                          grant=G.PRESENT_UNSIGNED, plan=DONE)
    assert refusal == ("actor class 't0' may not promote: VNX_T0_PROMOTION_MANDATE=off and track "
                       "'trk-1' has no autonomous_promotion_eligible opt-in; the operator promotes")


@pytest.mark.parametrize("mandate", ["signed", "plan_gate_cleared"])
def test_a_deliverable_without_track_refuses(monkeypatch, tmp_path, mandate):
    refusal, _ = _refusal(monkeypatch, tmp_path, mandate=mandate, cls=T0, opt_in=True,
                          grant=G.VERIFIED, plan=DONE, track=None)
    assert "no track" in refusal


@pytest.mark.parametrize("record_project,allowed", [(PID, True), ("other-project", False), (None, False)])
def test_plan_gate_cleared_needs_the_exact_project(monkeypatch, tmp_path, record_project, allowed):
    monkeypatch.setattr(actor_class, "derive", lambda: T0)
    monkeypatch.setattr(pge, "plan_gate_state", lambda *a: DONE)
    monkeypatch.setattr(plan_gate_evidence, "verify_plan_gate_pass",
                        lambda *a, **k: (plan_gate_evidence.PRESENT_UNSIGNED, {"project_id": record_project}))
    refusal, _ = planning_cli._promotion_refusal(
        _state(tmp_path, "plan_gate_cleared"), PID, {"output_kind": "pr"}, TRACK)
    assert (refusal is None) is allowed, refusal


def test_plan_gate_cleared_reads_the_real_plan_gate_state(monkeypatch, tmp_path):
    monkeypatch.setattr(actor_class, "derive", lambda: T0)
    monkeypatch.setattr(planning_cli, "_promotion_grant", lambda *a: G.PRESENT_UNSIGNED)
    refusal, _ = planning_cli._promotion_refusal(
        _state(tmp_path, "plan_gate_cleared"), PID, {"output_kind": "pr"}, TRACK)
    assert "not cleared" in refusal


def test_registry_row():
    e = config_registry.CONFIG_REGISTRY["VNX_T0_PROMOTION_MANDATE"]
    assert (e.default, e.scope, e.requires_approval, e.read_site_wired, e.allowed_values) == (
        "off", "project", True, True, ("off", "signed", "plan_gate_cleared"))


# --- OI-3202: light track without an OI-PLAN row under plan_gate_cleared ---

def _light_refusal(monkeypatch, tmp_path, *, mandate="plan_gate_cleared", cls=T0, scope="light",
                   unreadable=False, blocker=pge.BLOCKER_NONE, grant=G.ABSENT, facts_raise=False):
    def facts(*a):
        if facts_raise:
            raise sqlite3.OperationalError("unreadable")
        return pge.TrackPlanFacts(scope, unreadable, blocker)
    monkeypatch.setattr(actor_class, "derive", lambda: cls)
    monkeypatch.setattr(planning_cli, "_promotion_grant", lambda *a: grant)
    monkeypatch.setattr(pge, "plan_gate_state", lambda *a: DONE)
    monkeypatch.setattr(pge, "track_plan_facts", facts)
    state_dir = _state(tmp_path, mandate)
    conn = sqlite3.connect(str(state_dir / "runtime_coordination.db"))
    conn.execute("CREATE TABLE tracks (track_id TEXT, project_id TEXT)")
    conn.execute("INSERT INTO tracks VALUES (?, ?)", (TRACK, PID))
    conn.commit()
    conn.close()
    return planning_cli._promotion_refusal(state_dir, PID, {"output_kind": "pr"}, TRACK)


def test_light_track_without_plan_blocker_is_promoted_by_the_t0(monkeypatch, tmp_path):
    refusal, meta = _light_refusal(monkeypatch, tmp_path)
    assert refusal is None
    assert meta == {"mandate": "plan_gate_cleared", "grant": {
        "track_id": TRACK, "project_id": PID, "state": "light_track_no_plan_blocker"}}


def test_light_track_listing_view_agrees(monkeypatch, tmp_path):
    _light_refusal(monkeypatch, tmp_path)
    view = planning_cli._promote_grant_view(tmp_path / "state", PID, TRACK, "pr", {})
    assert view["t0_can_promote"] is True


@pytest.mark.parametrize("kwargs", [
    dict(scope="architecture"),
    dict(scope="architecture", unreadable=True),
    dict(scope="light", unreadable=True),
    dict(scope="light", blocker=pge.BLOCKER_OPEN),
    dict(scope="light", blocker=pge.BLOCKER_UNKNOWN),
    dict(scope="light", blocker=pge.BLOCKER_RESOLVED),
    dict(scope="light", blocker=None),
    dict(scope=None),
    dict(facts_raise=True),
    dict(grant=G.SIGNATURE_INVALID),
    dict(cls=W),
    dict(cls=UNK),
    dict(mandate="signed"),
    dict(mandate="off"),
])
def test_light_track_rule_stays_closed_elsewhere(monkeypatch, tmp_path, kwargs):
    refusal, meta = _light_refusal(monkeypatch, tmp_path, **kwargs)
    assert refusal is not None and meta == {}


# --- OI-3202 r1: the light-track rule needs an existing track in the exact project (real tracks DB) ---

def _real_tracks_refusal(monkeypatch, tmp_path, rows):
    """Promote under plan_gate_cleared against a real tracks DB holding ``rows`` ``(track_id, project_id)``."""
    state_dir = _state(tmp_path, "plan_gate_cleared")
    conn = sqlite3.connect(str(state_dir / "runtime_coordination.db"))
    conn.execute("CREATE TABLE tracks (track_id TEXT, project_id TEXT, metadata_json TEXT, "
                 "PRIMARY KEY (project_id, track_id))")
    conn.execute("CREATE TABLE track_open_items (track_id TEXT, project_id TEXT, oi_id TEXT, "
                 "link_type TEXT, resolved_at TEXT)")
    conn.executemany("INSERT INTO tracks (track_id, project_id, metadata_json) VALUES (?, ?, ?)",
                     [(t, p, '{"plan_scope": "light"}') for t, p in rows])
    conn.commit()
    conn.close()
    monkeypatch.setattr(actor_class, "derive", lambda: T0)
    monkeypatch.setattr(planning_cli, "_promotion_grant", lambda *a: G.ABSENT)
    return planning_cli._promotion_refusal(state_dir, PID, {"output_kind": "pr"}, TRACK)


def test_light_rule_refuses_a_track_without_a_row(monkeypatch, tmp_path):
    refusal, meta = _real_tracks_refusal(monkeypatch, tmp_path, [])
    assert refusal is not None and "is absent" in refusal and meta == {}


def test_light_rule_refuses_a_track_of_another_project(monkeypatch, tmp_path):
    refusal, meta = _real_tracks_refusal(monkeypatch, tmp_path, [(TRACK, "other-project")])
    assert refusal is not None and "is absent" in refusal and meta == {}


def test_light_rule_allows_a_real_light_track_in_the_exact_project(monkeypatch, tmp_path):
    refusal, meta = _real_tracks_refusal(monkeypatch, tmp_path, [(TRACK, PID), (TRACK, "other-project")])
    assert refusal is None
    assert meta["grant"]["state"] == "light_track_no_plan_blocker"
