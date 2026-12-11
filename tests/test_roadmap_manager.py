#!/usr/bin/env python3

import json
import sqlite3
import subprocess as _subprocess
import sys
from pathlib import Path

import pytest


VNX_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = VNX_ROOT / "scripts"
_MIGRATIONS = VNX_ROOT / "schemas" / "migrations"
sys.path.insert(0, str(SCRIPTS_DIR))

import roadmap_manager as rm


def _provision_track_layer(state_dir: Path) -> None:
    """Provision a v30 runtime_coordination.db + an empty open-items store so
    ``autopilot_tick()``'s track-sync leg runs cleanly (bridge → reconcile both
    succeed). Mirrors tests/test_autopilot_tick_bridge.py::_build_tracks_db: the
    base ``dispatches`` + ``coordination_events`` tables, then the track-layer
    migration chain through 0030 (resolution schema) the OI bridge requires.

    Without this the bridge raises BridgePreconditionError (pre-0030 DB), the
    sync fails, and the D-N1 gate degrades the tick — these advance-loop tests
    assert ``stepped``/``advanced``/``blocked``, so they need a clean sync.

    ADR-007: every dispatches / track_open_items row is (id, project_id)-scoped
    (composite ``UNIQUE(dispatch_id, project_id)``) — tenant isolation preserved.
    """
    import schema_migration  # noqa: PLC0415

    (state_dir.parent / "events").mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(state_dir / "runtime_coordination.db"))
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute(
        """
        CREATE TABLE dispatches (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            dispatch_id TEXT NOT NULL,
            project_id TEXT NOT NULL DEFAULT 'vnx-dev',
            state TEXT NOT NULL DEFAULT 'queued',
            terminal_id TEXT, track TEXT, priority TEXT DEFAULT 'P2', pr_ref TEXT,
            gate TEXT, attempt_count INTEGER NOT NULL DEFAULT 0, bundle_path TEXT,
            created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
            updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
            expires_after TEXT, metadata_json TEXT DEFAULT '{}',
            UNIQUE(dispatch_id, project_id)
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS coordination_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            event_id TEXT, event_type TEXT NOT NULL,
            entity_type TEXT NOT NULL DEFAULT 'dispatch', entity_id TEXT NOT NULL,
            from_state TEXT, to_state TEXT, actor TEXT, reason TEXT, metadata_json TEXT,
            occurred_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
            project_id TEXT
        )
        """
    )
    conn.commit()
    for version, filename in [
        (22, "0022_track_layer.sql"),
        (24, "0024_tracks_tenant_scoping.sql"),
        (27, "0027_planning_horizon_and_deliverable_view.sql"),
        (28, "0028_tracks_derived_status.sql"),
        (29, "0029_track_type_discriminator.sql"),
        (30, "0030_track_oi_resolved_at.sql"),
    ]:
        sql = (_MIGRATIONS / filename).read_text(encoding="utf-8")
        schema_migration.apply_script_if_below(conn, version, sql)
        conn.commit()
    conn.close()
    # A PRESENT but empty store is a legitimate empty desired state; the bridge
    # refuses a MISSING source (it would close every active link).
    (state_dir / "open_items.json").write_text(
        json.dumps({"items": []}), encoding="utf-8",
    )


def _seed_feature_pr(state_dir: Path, track_id: str, pr_ref: str = "PR-0") -> None:
    """Give a feature a PR identity in the tracks DB (ADR-047).

    ``RoadmapManager._gates_incomplete`` reads the PR ids whose gate evidence
    it must find from the tracks DB — the track's ``pr_ref`` plus the
    ``pr_ref`` of every dispatch linked to it. A root FEATURE_PLAN.md is not
    read at all any more, so this dispatch row (not a plan heading) is what
    makes ``PR-0`` the id the gate fixtures below are keyed by.

    Also provisions the v30 DB via ``_provision_track_layer`` so the
    autopilot tick's track-sync leg keeps running cleanly.
    """
    _provision_track_layer(state_dir)
    conn = sqlite3.connect(str(state_dir / "runtime_coordination.db"))
    conn.execute(
        "INSERT INTO dispatches (dispatch_id, project_id, state, track, pr_ref) VALUES (?, ?, ?, ?, ?)",
        (f"dlv-{track_id}", "vnx-dev", "completed", track_id, pr_ref),
    )
    conn.commit()
    conn.close()


@pytest.fixture
def roadmap_env(tmp_path, monkeypatch):
    project_root = tmp_path / "project"
    project_root.mkdir(parents=True, exist_ok=True)
    fake_vnx_home = project_root / ".claude" / "vnx-system"
    fake_vnx_home.mkdir(parents=True, exist_ok=True)
    data_dir = project_root / ".vnx-data"
    state_dir = data_dir / "state"
    dispatch_dir = data_dir / "dispatches"
    state_dir.mkdir(parents=True, exist_ok=True)
    dispatch_dir.mkdir(parents=True, exist_ok=True)

    monkeypatch.setenv("VNX_PROJECT_ID", "vnx-dev")
    monkeypatch.setenv("VNX_HOME", str(fake_vnx_home))
    monkeypatch.setenv("PROJECT_ROOT", str(project_root))
    monkeypatch.setenv("VNX_DATA_DIR", str(data_dir))
    monkeypatch.setenv("VNX_STATE_DIR", str(state_dir))
    monkeypatch.setenv("VNX_DISPATCH_DIR", str(dispatch_dir))
    monkeypatch.setenv("VNX_LOGS_DIR", str(data_dir / "logs"))
    monkeypatch.setenv("VNX_PIDS_DIR", str(data_dir / "pids"))
    monkeypatch.setenv("VNX_LOCKS_DIR", str(data_dir / "locks"))
    monkeypatch.setenv("VNX_REPORTS_DIR", str(data_dir / "unified_reports"))
    monkeypatch.setenv("VNX_DB_DIR", str(data_dir / "database"))
    monkeypatch.setattr(rm, "emit_governance_receipt", lambda *args, **kwargs: None)

    roadmap_dir = project_root / "roadmap" / "features"
    (roadmap_dir / "feature-a").mkdir(parents=True, exist_ok=True)
    (roadmap_dir / "feature-b").mkdir(parents=True, exist_ok=True)
    feature_a = roadmap_dir / "feature-a" / "FEATURE_PLAN.md"
    feature_b = roadmap_dir / "feature-b" / "FEATURE_PLAN.md"
    for path, title, branch in [
        (feature_a, "Feature A", "feature/a"),
        (feature_b, "Feature B", "feature/b"),
    ]:
        path.write_text(
            f"""# Feature: {title}

**Status**: Draft
**Risk-Class**: low
**Merge-Policy**: conditional_auto
**Review-Stack**: gemini_review,codex_gate

## Dependency Flow
```text
PR-0 (no dependencies)
```

## PR-0: {title} PR
**Track**: C
**Priority**: P1
**Complexity**: Medium
**Skill**: @architect
**Risk-Class**: low
**Merge-Policy**: conditional_auto
**Review-Stack**: gemini_review,codex_gate
**Dependencies**: []
""",
            encoding="utf-8",
        )

    roadmap_file = project_root / "ROADMAP.yaml"
    roadmap_file.write_text(
        """features:
  - feature_id: feature-a
    title: Feature A
    plan_path: roadmap/features/feature-a/FEATURE_PLAN.md
    branch_name: feature/a
    risk_class: low
    merge_policy: conditional_auto
    review_stack: [gemini_review, codex_gate]
    depends_on: []
    status: planned
  - feature_id: feature-b
    title: Feature B
    plan_path: roadmap/features/feature-b/FEATURE_PLAN.md
    branch_name: feature/b
    risk_class: medium
    merge_policy: human
    review_stack: [gemini_review, codex_gate]
    depends_on: [feature-a]
    status: planned
""",
        encoding="utf-8",
    )

    return {"project_root": project_root, "roadmap_file": roadmap_file, "state_dir": state_dir}


def test_load_feature_writes_no_plan_file(roadmap_env):
    """ADR-047: loading a feature never writes a root FEATURE_PLAN.md.

    The tracks DB is the only plan source, so ``load_feature`` stages the
    branch (and worktree) and nothing else. Before this change it copied the
    feature's plan to ``<project_root>/FEATURE_PLAN.md``.
    """
    manager = rm.RoadmapManager()
    manager.init_roadmap(roadmap_env["roadmap_file"])
    state = manager.load_feature("feature-a")

    assert state["current_active_feature"] == "feature-a"
    assert not (roadmap_env["project_root"] / "FEATURE_PLAN.md").exists()


def test_advance_loads_next_feature_after_verified_merge(roadmap_env, monkeypatch):
    manager = rm.RoadmapManager()
    manager.init_roadmap(roadmap_env["roadmap_file"])
    manager.load_feature("feature-a")
    monkeypatch.setattr(
        rm,
        "verify_closure",
        lambda **kwargs: {"verdict": "pass", "pr": {"mergeCommit": {"oid": "abc123"}}},
    )

    # RA-3: required gate evidence must be present for advance to proceed.
    _seed_feature_pr(roadmap_env["state_dir"], "feature-a")
    gate_results_dir = roadmap_env["state_dir"] / "review_gates" / "results"
    gate_results_dir.mkdir(parents=True, exist_ok=True)
    _write_gate_result(gate_results_dir, "PR-0", "gemini_review", branch="feature/a")
    _write_gate_result(gate_results_dir, "PR-0", "codex_gate", branch="feature/a")

    result = manager.advance()
    state = manager.load_state()

    assert result["advanced"] is True
    assert result["reason"] == "loaded_next_feature"
    assert result["next_feature"] == "feature-b"
    assert state["current_active_feature"] == "feature-b"
    assert "feature-a" in state["merged_features"]


def test_project_id_mismatch_reinitializes_state(roadmap_env, monkeypatch):
    """ADR-007: load_state() must refuse/re-initialize when file's project_id mismatches."""
    monkeypatch.setenv("VNX_PROJECT_ID", "project-a")
    manager_a = rm.RoadmapManager()
    manager_a.init_roadmap(roadmap_env["roadmap_file"])
    manager_a.load_feature("feature-a")

    # Switch to project-b — load_state() must not return project-a's features.
    monkeypatch.setenv("VNX_PROJECT_ID", "project-b")
    manager_b = rm.RoadmapManager()
    state = manager_b.load_state()

    assert state["current_active_feature"] is None, "cross-tenant feature must not leak"
    assert state["features"] == [], "cross-tenant features must not leak"
    assert state["project_id"] == "project-b"


def test_unstamped_state_migrated_on_first_load(roadmap_env, monkeypatch):
    """ADR-007: existing state file without project_id is stamped on first load, feature progress preserved."""
    monkeypatch.setenv("VNX_PROJECT_ID", "project-a")
    manager = rm.RoadmapManager()
    manager.init_roadmap(roadmap_env["roadmap_file"])
    manager.load_feature("feature-a")

    # Simulate legacy unstamped file: remove project_id key.
    state_path = roadmap_env["state_dir"] / "roadmap_state.json"
    raw = json.loads(state_path.read_text(encoding="utf-8"))
    del raw["project_id"]
    state_path.write_text(json.dumps(raw, indent=2), encoding="utf-8")

    # Re-load — should stamp project_id and preserve feature progress.
    state = manager.load_state()
    assert state["project_id"] == "project-a"
    assert state["current_active_feature"] == "feature-a", "feature progress must be preserved after migration"


def test_advance_inserts_fixup_when_blocking_drift_detected(roadmap_env, monkeypatch):
    manager = rm.RoadmapManager()
    manager.init_roadmap(roadmap_env["roadmap_file"])
    manager.load_feature("feature-a")
    monkeypatch.setattr(
        rm,
        "verify_closure",
        lambda **kwargs: {"verdict": "pass", "pr": {"mergeCommit": {"oid": "abc123"}}},
    )
    (roadmap_env["state_dir"] / "post_feature_drift.json").write_text(
        json.dumps(
            {
                "items": [
                    {
                        "id": "oi-1",
                        "title": "Fix runtime regression",
                        "category": "path/runtime regression",
                        "blocking": True,
                    }
                ]
            }
        ),
        encoding="utf-8",
    )

    result = manager.advance()
    state = manager.load_state()

    assert result["advanced"] is True
    assert result["reason"] == "blocking_fixup_inserted"
    assert state["current_active_feature"].startswith("fixup-")
    assert state["inserted_fixups"]


def _insert_a_fixup(roadmap_env, monkeypatch):
    """Shared setup: drive advance() through the blocking-drift fix-up path
    and return the inserted feature dict."""
    manager = rm.RoadmapManager()
    manager.init_roadmap(roadmap_env["roadmap_file"])
    manager.load_feature("feature-a")
    monkeypatch.setattr(
        rm,
        "verify_closure",
        lambda **kwargs: {"verdict": "pass", "pr": {"mergeCommit": {"oid": "abc123"}}},
    )
    (roadmap_env["state_dir"] / "post_feature_drift.json").write_text(
        json.dumps(
            {
                "items": [
                    {
                        "id": "oi-1",
                        "title": "Fix runtime regression",
                        "category": "path/runtime regression",
                        "blocking": True,
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    manager.advance()
    state = manager.load_state()
    return next(
        item for item in state["features"] if item["feature_id"] == state["current_active_feature"]
    )


def test_fixup_feature_review_stack_matches_config_base_stack(roadmap_env, monkeypatch):
    """Dispatch 20260914-poorten-punt3-s2 (fix-forward on PR #1852): the
    ``review_stack`` stamped on a blocking-drift fix-up must equal the base
    ``VNX_DEFAULT_REVIEW_STACK`` registry default -- WITHOUT ``ci_gate`` --
    not a hardcoded copy.

    Confirmed red pre-fix: with the old hardcoded literal
    ("gemini_review,codex_gate,claude_github_optional" at three call sites in
    roadmap_manager.py), this assertion failed because the registry default
    was "codex_gate,glm_gate" (recomposed in config_registry.py after a 14-day
    measurement showing gemini_review and claude_github_optional never deliver
    a verdict; glm_gate became kimi_gate on 2026-09-26, see
    tests/test_review_stack_subscription_first.py) -- the fix-up would have
    re-requested exactly the two poorten that measurement dropped.

    ADR-047: the fix-up is a state record now, not a FEATURE_PLAN.md template,
    so the stack is asserted on the feature only.

    VNX_CI_GATE_REQUIRED is pinned OFF (not delenv'd) since its registry
    default is "1" (OI-1385): this test measures the BASE stack, isolated
    from that axis, matching the isolation test_ci_gate.py's control-case
    test already applies to review_gate_manager._build_default_review_stack.
    """
    monkeypatch.delenv("VNX_DEFAULT_REVIEW_STACK", raising=False)
    monkeypatch.setenv("VNX_CI_GATE_REQUIRED", "0")

    import config_registry
    expected_stack = config_registry.CONFIG_REGISTRY["VNX_DEFAULT_REVIEW_STACK"].default.split(",")
    assert expected_stack == ["codex_gate", "deepseek_gate"], (  # seat 2 since 2026-11-11
        "this test assumes the current registry default; if it changed, "
        f"update the expectation here too: {expected_stack}"
    )

    fixup_feature = _insert_a_fixup(roadmap_env, monkeypatch)

    assert fixup_feature["review_stack"] == expected_stack
    assert "gemini_review" not in fixup_feature["review_stack"]
    assert "claude_github_optional" not in fixup_feature["review_stack"]
    assert fixup_feature["plan_path"] is None


def test_fixup_feature_review_stack_follows_config_override_without_ci_gate(roadmap_env, monkeypatch):
    """The red-side check the plain equality test above cannot provide on its
    own: a test that always compares against the SAME hardcoded literal on
    both sides can pass by coincidence. Point ``VNX_DEFAULT_REVIEW_STACK`` at
    a THIRD value the old hardcoded template never contained, with
    ``VNX_CI_GATE_REQUIRED`` on, and confirm the fix-up feature tracks that
    exact value and never picks up ``ci_gate`` -- proving it is read from
    config at call time, not from a literal anywhere in roadmap_manager.py.
    """
    monkeypatch.setenv("VNX_DEFAULT_REVIEW_STACK", "kimi_gate,deepseek_gate")
    monkeypatch.setenv("VNX_CI_GATE_REQUIRED", "1")

    fixup_feature = _insert_a_fixup(roadmap_env, monkeypatch)

    assert fixup_feature["review_stack"] == ["kimi_gate", "deepseek_gate"]
    assert "ci_gate" not in fixup_feature["review_stack"]


def test_base_review_stack_raises_on_explicitly_empty_config(monkeypatch):
    """Dispatch 20260914-poorten-punt3-s2/-fix2, point C: an explicitly empty
    ``VNX_DEFAULT_REVIEW_STACK`` must fail closed in ``_base_review_stack()``,
    not silently resolve to ``[]``.

    Before this fix, ``roadmap_manager._base_review_stack()`` returned ``[]``
    on an empty value while ``review_gate_manager._build_default_review_stack()``
    read the same key and returned ``["ci_gate"]`` whenever
    ``VNX_CI_GATE_REQUIRED`` was on -- two readers of one config key silently
    disagreeing about whether "empty" means "no gates" or "just ci_gate".
    Both are wrong to stay quiet about it: ``RoadmapManager._gates_incomplete``
    treats an empty ``review_stack`` as "nothing required"
    (``if not required_gates: return False``), so a silently-empty base stack
    would let ``_insert_fixup_feature`` write, and ``advance()`` later
    certify, a FEATURE_PLAN.md that requires zero review evidence. This test
    pins the choice made for the template-writing side: raise, don't mask.
    """
    monkeypatch.setenv("VNX_DEFAULT_REVIEW_STACK", "")
    with pytest.raises(ValueError, match="empty review-gate stack"):
        rm._base_review_stack()


def test_fixup_insertion_fails_closed_on_empty_review_stack_config(roadmap_env, monkeypatch):
    """End-to-end version of the unit test above: with an explicitly empty
    ``VNX_DEFAULT_REVIEW_STACK``, driving ``advance()`` through the
    blocking-drift fix-up path must raise rather than insert a feature whose
    ``review_stack`` requires zero review gates -- proving the fail-closed
    behavior is actually wired into the fix-up path, not just true of the
    helper in isolation.
    """
    monkeypatch.setenv("VNX_DEFAULT_REVIEW_STACK", "")
    with pytest.raises(ValueError, match="empty review-gate stack"):
        _insert_a_fixup(roadmap_env, monkeypatch)


# ---------------------------------------------------------------------------
# RA-2: git branch materialization
# ---------------------------------------------------------------------------

@pytest.fixture
def git_roadmap_env(roadmap_env):
    """roadmap_env with an initialized git repo for branch creation tests."""
    project_root = roadmap_env["project_root"]
    _subprocess.run(["git", "init", "-b", "main"], cwd=str(project_root), capture_output=True)
    _subprocess.run(["git", "config", "user.email", "test@test.com"], cwd=str(project_root), capture_output=True)
    _subprocess.run(["git", "config", "user.name", "Test"], cwd=str(project_root), capture_output=True)
    (project_root / "README.md").write_text("init", encoding="utf-8")
    _subprocess.run(["git", "add", "README.md"], cwd=str(project_root), capture_output=True)
    _subprocess.run(["git", "commit", "-m", "init"], cwd=str(project_root), capture_output=True)
    return roadmap_env


def test_load_feature_creates_branch(git_roadmap_env, monkeypatch):
    """load_feature creates the feature branch in git when absent."""
    project_root = git_roadmap_env["project_root"]
    manager = rm.RoadmapManager()
    manager.init_roadmap(git_roadmap_env["roadmap_file"])

    manager.load_feature("feature-a", no_worktree=True)

    r = _subprocess.run(
        ["git", "-C", str(project_root), "show-ref", "--verify", "refs/heads/feature/a"],
        capture_output=True,
    )
    assert r.returncode == 0, "feature/a branch must exist in git after load_feature"


def test_load_feature_branch_creation_idempotent(git_roadmap_env, monkeypatch):
    """Second load_feature call is a no-op: branch_created=False when branch already exists."""
    receipts = []
    monkeypatch.setattr(rm, "emit_governance_receipt", lambda *a, **kw: receipts.append(kw))
    manager = rm.RoadmapManager()
    manager.init_roadmap(git_roadmap_env["roadmap_file"])

    manager.load_feature("feature-a", no_worktree=True)
    receipts.clear()

    manager.load_feature("feature-a", no_worktree=True)

    load_receipt = next((r for r in receipts if r.get("action") == "load_feature"), None)
    assert load_receipt is not None
    assert load_receipt["branch_created"] is False, "second call must be no-op (branch already exists)"


def test_load_feature_receipt_carries_branch_info(git_roadmap_env, monkeypatch):
    """roadmap_transition receipt carries branch_created, worktree_path, and project_id (ADR-007)."""
    receipts = []
    monkeypatch.setattr(rm, "emit_governance_receipt", lambda *a, **kw: receipts.append(kw))
    manager = rm.RoadmapManager()
    manager.init_roadmap(git_roadmap_env["roadmap_file"])

    manager.load_feature("feature-a", no_worktree=True)

    load_receipt = next((r for r in receipts if r.get("action") == "load_feature"), None)
    assert load_receipt is not None, "load_feature receipt not emitted"
    assert "branch_created" in load_receipt, "receipt must carry branch_created"
    assert "worktree_path" in load_receipt, "receipt must carry worktree_path"
    assert load_receipt.get("project_id") is not None, "ADR-007: receipt must carry project_id"


def test_load_feature_no_worktree_flag_skips_provisioning(git_roadmap_env, monkeypatch):
    """--no-worktree prevents worktree_start from being called."""
    start_calls = []

    def _mock_worktree_start(*a, **kw):
        start_calls.append(kw)
        return type("R", (), {"success": True, "message": "/fake"})()

    monkeypatch.setattr(rm, "worktree_start", _mock_worktree_start)
    manager = rm.RoadmapManager()
    manager.init_roadmap(git_roadmap_env["roadmap_file"])

    manager.load_feature("feature-a", no_worktree=True)

    assert len(start_calls) == 0, "worktree_start must not be called when no_worktree=True"


def _provision_ready(git_roadmap_env, monkeypatch):
    """Manager with feature/a present and worktree_start succeeding on the created path."""
    from worktree_location import resolve_worktree_location
    project_root = git_roadmap_env["project_root"]
    _subprocess.run(["git", "-C", str(project_root), "branch", "feature/a"], capture_output=True, check=True)
    monkeypatch.setattr(rm, "worktree_start", lambda **kw: type("R", (), {"success": True})())
    return rm.RoadmapManager(), resolve_worktree_location


def test_provision_feature_worktree_uses_the_configured_create_root(git_roadmap_env, monkeypatch, tmp_path):
    """SV-6: with VNX_WORKTREE_ROOT set the feature worktree lands under the resolver's create_root."""
    volume = tmp_path / "volume"
    volume.mkdir()
    monkeypatch.setenv("VNX_WORKTREE_ROOT", str(volume / "wt"))
    manager, resolve = _provision_ready(git_roadmap_env, monkeypatch)
    expected = resolve(manager.project_id, manager.project_root).create_root / "feature-a"

    path = manager._provision_feature_worktree("feature/a")

    assert path == str(expected)
    assert expected.is_dir() and (expected / "README.md").exists()
    assert not (git_roadmap_env["state_dir"].parent / "worktrees" / "feature-a").exists()


def test_provision_feature_worktree_unset_key_keeps_todays_path(git_roadmap_env, monkeypatch):
    monkeypatch.delenv("VNX_WORKTREE_ROOT", raising=False)
    manager, _ = _provision_ready(git_roadmap_env, monkeypatch)

    path = manager._provision_feature_worktree("feature/a")

    assert path == str(git_roadmap_env["project_root"].resolve() / ".vnx-data" / "worktrees" / "feature-a")
    assert Path(path).is_dir()


def test_provision_feature_worktree_refused_location_returns_empty_and_logs(
        git_roadmap_env, monkeypatch, tmp_path, caplog):
    """A refused location (storage parent missing) creates nothing, returns "" and logs the reason."""
    monkeypatch.setenv("VNX_WORKTREE_ROOT", str(tmp_path / "not-mounted" / "wt"))
    manager, _ = _provision_ready(git_roadmap_env, monkeypatch)

    with caplog.at_level("WARNING", logger="roadmap_manager"):
        path = manager._provision_feature_worktree("feature/a")

    assert path == ""
    assert "worktree_root_parent_missing" in caplog.text
    assert not (tmp_path / "not-mounted").exists()


# ---------------------------------------------------------------------------
# RA-3: gate evidence enforcement
# ---------------------------------------------------------------------------


def _write_gate_result(
    gate_results_dir: Path,
    pr_id: str,
    gate: str,
    status: str = "pass",
    branch: str = "feature/a",
    project_id: str = "vnx-dev",
) -> None:
    """Write a fully-valid gate result contract with report evidence on disk."""
    pr_slug = pr_id.lower().replace("-", "")
    report_file = gate_results_dir / f"{pr_slug}-{gate}-report.md"
    report_file.write_text(f"# {gate} report for {pr_id}\n", encoding="utf-8")
    data: dict = {
        "pr_id": pr_id,
        "gate": gate,
        "status": status,
        "project_id": project_id,
        "branch": branch,
        "report_path": str(report_file),
        "contract_hash": f"hash-{pr_slug}-{gate}",
    }
    (gate_results_dir / f"{pr_slug}-{gate}-contract.json").write_text(
        json.dumps(data),
        encoding="utf-8",
    )


def test_reconcile_gates_incomplete_when_codex_missing(roadmap_env, monkeypatch):
    """Closure structurally passes but codex gate result absent → gates_incomplete."""
    manager = rm.RoadmapManager()
    manager.init_roadmap(roadmap_env["roadmap_file"])
    manager.load_feature("feature-a")
    _seed_feature_pr(roadmap_env["state_dir"], "feature-a")
    monkeypatch.setattr(
        rm, "verify_closure",
        lambda **kwargs: {"verdict": "pass", "pr": {"mergeCommit": {"oid": "abc123"}}},
    )

    gate_results_dir = roadmap_env["state_dir"] / "review_gates" / "results"
    gate_results_dir.mkdir(parents=True, exist_ok=True)
    _write_gate_result(gate_results_dir, "PR-0", "gemini_review", branch="feature/a")
    # codex_gate intentionally absent

    result = manager.reconcile()

    assert result["verdict"] == "gates_incomplete"


def test_advance_blocked_when_gates_incomplete(roadmap_env, monkeypatch):
    """gates_incomplete verdict → advance does NOT progress feature."""
    manager = rm.RoadmapManager()
    manager.init_roadmap(roadmap_env["roadmap_file"])
    manager.load_feature("feature-a")
    _seed_feature_pr(roadmap_env["state_dir"], "feature-a")
    monkeypatch.setattr(
        rm, "verify_closure",
        lambda **kwargs: {"verdict": "pass", "pr": {"mergeCommit": {"oid": "abc123"}}},
    )
    # gate_results_dir intentionally not created → gates_incomplete

    result = manager.advance()

    assert result["advanced"] is False
    assert result["reason"] == "gates_incomplete"
    state = manager.load_state()
    assert state["current_active_feature"] == "feature-a", "feature must not advance"


def test_reconcile_passes_when_gemini_and_codex_both_pass(roadmap_env, monkeypatch):
    """gemini PASS + codex PASS → reconcile passes → advance progresses to next feature."""
    manager = rm.RoadmapManager()
    manager.init_roadmap(roadmap_env["roadmap_file"])
    manager.load_feature("feature-a")
    _seed_feature_pr(roadmap_env["state_dir"], "feature-a")
    monkeypatch.setattr(
        rm, "verify_closure",
        lambda **kwargs: {"verdict": "pass", "pr": {"mergeCommit": {"oid": "abc123"}}},
    )

    gate_results_dir = roadmap_env["state_dir"] / "review_gates" / "results"
    gate_results_dir.mkdir(parents=True, exist_ok=True)
    _write_gate_result(gate_results_dir, "PR-0", "gemini_review", branch="feature/a")
    _write_gate_result(gate_results_dir, "PR-0", "codex_gate", branch="feature/a")

    result = manager.reconcile()
    assert result["verdict"] == "pass"


def test_gate_pr_ids_come_from_the_tracks_db_not_a_plan_file(roadmap_env, monkeypatch):
    """ADR-047: the PR ids the gate check verifies are the tracks-DB ones.

    A leftover root FEATURE_PLAN.md naming ``PR-0`` must not feed the check —
    the dispatch row's ``pr_ref`` (777) does. Gate evidence for 777 passes;
    nothing was written for PR-0.
    """
    manager = rm.RoadmapManager()
    manager.init_roadmap(roadmap_env["roadmap_file"])
    manager.load_feature("feature-a")
    monkeypatch.setattr(
        rm, "verify_closure",
        lambda **kwargs: {"verdict": "pass", "pr": {"mergeCommit": {"oid": "abc123"}}},
    )
    stale_plan = roadmap_env["project_root"] / "FEATURE_PLAN.md"
    stale_plan.write_text("## PR-0: retired plan heading\n", encoding="utf-8")

    gate_results_dir = roadmap_env["state_dir"] / "review_gates" / "results"
    gate_results_dir.mkdir(parents=True, exist_ok=True)
    _seed_feature_pr(roadmap_env["state_dir"], "feature-a", pr_ref="#777")
    _write_gate_result(gate_results_dir, "777", "gemini_review", branch="feature/a")
    _write_gate_result(gate_results_dir, "777", "codex_gate", branch="feature/a")

    result = manager.reconcile()

    assert result["verdict"] == "pass", "the dispatch pr_ref is the PR identity"
    assert stale_plan.exists(), "the stale plan file is left alone, just never read"


def test_gates_incomplete_when_the_tracks_db_is_absent(roadmap_env, monkeypatch):
    """No tracks DB means no PR evidence: the check blocks, it never passes.

    Gate results for PR-0 exist on disk (the old plan-derived id), but with no
    dispatch row naming a PR there is no id to verify — fail closed.
    """
    manager = rm.RoadmapManager()
    manager.init_roadmap(roadmap_env["roadmap_file"])
    manager.load_feature("feature-a")
    monkeypatch.setattr(
        rm, "verify_closure",
        lambda **kwargs: {"verdict": "pass", "pr": {"mergeCommit": {"oid": "abc123"}}},
    )

    gate_results_dir = roadmap_env["state_dir"] / "review_gates" / "results"
    gate_results_dir.mkdir(parents=True, exist_ok=True)
    _write_gate_result(gate_results_dir, "PR-0", "gemini_review", branch="feature/a")
    _write_gate_result(gate_results_dir, "PR-0", "codex_gate", branch="feature/a")

    result = manager.reconcile()

    assert result["verdict"] == "gates_incomplete"
    assert not (roadmap_env["state_dir"] / "runtime_coordination.db").exists(), (
        "the read must not create a decoy store"
    )


def test_optional_gate_missing_does_not_block(roadmap_env, monkeypatch):
    """claude_github_optional absent → does NOT produce gates_incomplete (advisory only)."""
    manager = rm.RoadmapManager()

    # Create a roadmap that includes claude_github_optional in review_stack.
    project_root = roadmap_env["project_root"]
    roadmap_with_optional = project_root / "ROADMAP_OPT.yaml"
    roadmap_with_optional.write_text(
        """features:
  - feature_id: feature-opt
    title: Feature Opt
    plan_path: roadmap/features/feature-a/FEATURE_PLAN.md
    branch_name: feature/opt
    risk_class: medium
    merge_policy: human
    review_stack: [gemini_review, codex_gate, claude_github_optional]
    depends_on: []
    status: planned
""",
        encoding="utf-8",
    )
    manager.init_roadmap(roadmap_with_optional)
    manager.load_feature("feature-opt")
    _seed_feature_pr(roadmap_env["state_dir"], "feature-opt")
    monkeypatch.setattr(
        rm, "verify_closure",
        lambda **kwargs: {"verdict": "pass", "pr": {"mergeCommit": {"oid": "abc123"}}},
    )

    gate_results_dir = roadmap_env["state_dir"] / "review_gates" / "results"
    gate_results_dir.mkdir(parents=True, exist_ok=True)
    _write_gate_result(gate_results_dir, "PR-0", "gemini_review", branch="feature/opt")
    _write_gate_result(gate_results_dir, "PR-0", "codex_gate", branch="feature/opt")
    # claude_github_optional intentionally absent

    result = manager.reconcile()

    assert result["verdict"] == "pass", "optional gate absence must not produce gates_incomplete"


# ---------------------------------------------------------------------------
# RA-3b: bypass matrix — governance holes closed
# ---------------------------------------------------------------------------


def test_gates_incomplete_status_only_result(roadmap_env, monkeypatch):
    """Status-only {status:pass} result (no report_path/contract_hash) → advance BLOCKED."""
    manager = rm.RoadmapManager()
    manager.init_roadmap(roadmap_env["roadmap_file"])
    manager.load_feature("feature-a")
    _seed_feature_pr(roadmap_env["state_dir"], "feature-a")
    monkeypatch.setattr(
        rm, "verify_closure",
        lambda **kwargs: {"verdict": "pass", "pr": {"mergeCommit": {"oid": "abc123"}}},
    )

    gate_results_dir = roadmap_env["state_dir"] / "review_gates" / "results"
    gate_results_dir.mkdir(parents=True, exist_ok=True)
    # Write status-only results: missing report_path and contract_hash.
    pr_slug = "pr0"
    for gate in ("gemini_review", "codex_gate"):
        (gate_results_dir / f"{pr_slug}-{gate}-contract.json").write_text(
            json.dumps({"pr_id": "PR-0", "gate": gate, "status": "pass",
                        "project_id": "vnx-dev", "branch": "feature/a"}),
            encoding="utf-8",
        )

    result = manager.reconcile()
    assert result["verdict"] == "gates_incomplete", "status-only pass must not satisfy advance"


def test_gates_incomplete_mismatched_project_id(roadmap_env, monkeypatch):
    """Gate result with mismatched project_id → does NOT satisfy advance (ADR-007)."""
    manager = rm.RoadmapManager()
    manager.init_roadmap(roadmap_env["roadmap_file"])
    manager.load_feature("feature-a")
    _seed_feature_pr(roadmap_env["state_dir"], "feature-a")
    monkeypatch.setattr(
        rm, "verify_closure",
        lambda **kwargs: {"verdict": "pass", "pr": {"mergeCommit": {"oid": "abc123"}}},
    )

    gate_results_dir = roadmap_env["state_dir"] / "review_gates" / "results"
    gate_results_dir.mkdir(parents=True, exist_ok=True)
    # Write results with a different project_id — should be rejected.
    _write_gate_result(gate_results_dir, "PR-0", "gemini_review",
                       branch="feature/a", project_id="other-project")
    _write_gate_result(gate_results_dir, "PR-0", "codex_gate",
                       branch="feature/a", project_id="other-project")

    result = manager.reconcile()
    assert result["verdict"] == "gates_incomplete", "mismatched project_id must not satisfy advance"


def test_gates_incomplete_stale_branch_result(roadmap_env, monkeypatch):
    """Stale gate result from a different branch → rejected (ADR-005)."""
    manager = rm.RoadmapManager()
    manager.init_roadmap(roadmap_env["roadmap_file"])
    manager.load_feature("feature-a")
    _seed_feature_pr(roadmap_env["state_dir"], "feature-a")
    monkeypatch.setattr(
        rm, "verify_closure",
        lambda **kwargs: {"verdict": "pass", "pr": {"mergeCommit": {"oid": "abc123"}}},
    )

    gate_results_dir = roadmap_env["state_dir"] / "review_gates" / "results"
    gate_results_dir.mkdir(parents=True, exist_ok=True)
    # Write results with a different branch — stale evidence from a prior feature.
    _write_gate_result(gate_results_dir, "PR-0", "gemini_review",
                       branch="feature/other-old-feature")
    _write_gate_result(gate_results_dir, "PR-0", "codex_gate",
                       branch="feature/other-old-feature")

    result = manager.reconcile()
    assert result["verdict"] == "gates_incomplete", "stale branch result must not satisfy advance"


def test_gates_incomplete_branch_less_result(roadmap_env, monkeypatch):
    """Branch-less gate result (no branch field) → rejected as stale evidence."""
    manager = rm.RoadmapManager()
    manager.init_roadmap(roadmap_env["roadmap_file"])
    manager.load_feature("feature-a")
    _seed_feature_pr(roadmap_env["state_dir"], "feature-a")
    monkeypatch.setattr(
        rm, "verify_closure",
        lambda **kwargs: {"verdict": "pass", "pr": {"mergeCommit": {"oid": "abc123"}}},
    )

    gate_results_dir = roadmap_env["state_dir"] / "review_gates" / "results"
    gate_results_dir.mkdir(parents=True, exist_ok=True)
    # Write results without branch field — must be rejected as stale.
    pr_slug = "pr0"
    report_file = gate_results_dir / "pr0-gemini_review-report.md"
    report_file.write_text("# report\n", encoding="utf-8")
    for gate in ("gemini_review", "codex_gate"):
        rep = gate_results_dir / f"pr0-{gate}-report.md"
        rep.write_text("# report\n", encoding="utf-8")
        (gate_results_dir / f"{pr_slug}-{gate}-contract.json").write_text(
            json.dumps({"pr_id": "PR-0", "gate": gate, "status": "pass",
                        "project_id": "vnx-dev",
                        "report_path": str(rep),
                        "contract_hash": f"hash-{gate}"}),
            encoding="utf-8",
        )

    result = manager.reconcile()
    assert result["verdict"] == "gates_incomplete", "branch-less result must be rejected as stale"


def _write_roadmap_with_unregistered_gate(project_root: Path) -> Path:
    """A feature whose review_stack includes a gate outside closure_verifier's
    _KNOWN_GATES — reuses feature-a's FEATURE_PLAN.md (same single PR-0).

    dlv45: kimi_gate moved into _KNOWN_GATES (it is now Gate.KIMI_GATE with a
    closure handler), so it can no longer stand in for "gate outside
    _KNOWN_GATES" here. ``totally_unknown_gate`` takes over that role — this
    OI-1093 producer-identity check is about free-form gate names generically,
    not about kimi_gate specifically.
    """
    roadmap_file = project_root / "ROADMAP_UNREGISTERED.yaml"
    roadmap_file.write_text(
        """features:
  - feature_id: feature-unregistered
    title: Feature Unregistered
    plan_path: roadmap/features/feature-a/FEATURE_PLAN.md
    branch_name: feature/a
    risk_class: low
    merge_policy: conditional_auto
    review_stack: [totally_unknown_gate]
    depends_on: []
    status: planned
""",
        encoding="utf-8",
    )
    return roadmap_file


def _write_unregistered_gate_result(gate_results_dir: Path, *, dispatch_id: str = "") -> None:
    """Write a totally_unknown_gate result shaped like the OI-1093 mission-control
    kimi_gate records: contract_hash + report_path + branch + project_id all
    present. Only dispatch_id varies between the hand-authored and real-writer
    shapes."""
    gate_results_dir.mkdir(parents=True, exist_ok=True)
    report_file = gate_results_dir / "pr0-totally_unknown_gate-report.md"
    report_file.write_text("# totally_unknown_gate report for PR-0\n", encoding="utf-8")
    data = {
        "pr_id": "PR-0",
        "gate": "totally_unknown_gate",
        "status": "passed",
        "project_id": "vnx-dev",
        "branch": "feature/a",
        "report_path": str(report_file),
        "contract_hash": "c6c11d38c872a2081495b2dbe326f44c96c1e9742a94ae090e37cbb2a2f2af18",
    }
    if dispatch_id:
        data["dispatch_id"] = dispatch_id
    (gate_results_dir / "pr0-totally_unknown_gate-contract.json").write_text(
        json.dumps(data), encoding="utf-8",
    )


def test_gates_incomplete_unknown_gate_without_producer_identity(roadmap_env, monkeypatch):
    """OI-1093: an unregistered-gate result with contract_hash + report_path but
    no dispatch_id must NOT satisfy advance — mirrors the three hand-authored
    mission-control records that had every field except producer identity."""
    manager = rm.RoadmapManager()
    manager.init_roadmap(_write_roadmap_with_unregistered_gate(roadmap_env["project_root"]))
    manager.load_feature("feature-unregistered")
    _seed_feature_pr(roadmap_env["state_dir"], "feature-unregistered")
    monkeypatch.setattr(
        rm, "verify_closure",
        lambda **kwargs: {"verdict": "pass", "pr": {"mergeCommit": {"oid": "abc123"}}},
    )

    gate_results_dir = roadmap_env["state_dir"] / "review_gates" / "results"
    _write_unregistered_gate_result(gate_results_dir, dispatch_id="")

    result = manager.reconcile()
    assert result["verdict"] == "gates_incomplete", (
        "a gate result with no producer identity must not satisfy advance"
    )


def test_advance_unknown_gate_with_producer_identity_satisfies(roadmap_env, monkeypatch):
    """OI-1093: the same record shape, but with a real dispatch_id, satisfies
    advance unchanged — mirrors the nine real vnx-dev kimi_gate writes from
    before kimi_gate was promoted to a registered gate (dlv45)."""
    manager = rm.RoadmapManager()
    manager.init_roadmap(_write_roadmap_with_unregistered_gate(roadmap_env["project_root"]))
    manager.load_feature("feature-unregistered")
    _seed_feature_pr(roadmap_env["state_dir"], "feature-unregistered")
    monkeypatch.setattr(
        rm, "verify_closure",
        lambda **kwargs: {"verdict": "pass", "pr": {"mergeCommit": {"oid": "abc123"}}},
    )

    gate_results_dir = roadmap_env["state_dir"] / "review_gates" / "results"
    _write_unregistered_gate_result(gate_results_dir, dispatch_id="kimi-gate-pr0-1782239641")

    result = manager.reconcile()
    assert result["verdict"] == "pass", (
        "a gate result with a real dispatch_id must satisfy advance unchanged"
    )


def test_known_gates_unaffected_by_missing_producer_identity(roadmap_env, monkeypatch):
    """OI-1093 must not touch _KNOWN_GATES: gemini_review/codex_gate results
    written without any dispatch_id (today's real shape) still satisfy advance."""
    manager = rm.RoadmapManager()
    manager.init_roadmap(roadmap_env["roadmap_file"])
    manager.load_feature("feature-a")
    _seed_feature_pr(roadmap_env["state_dir"], "feature-a")
    monkeypatch.setattr(
        rm, "verify_closure",
        lambda **kwargs: {"verdict": "pass", "pr": {"mergeCommit": {"oid": "abc123"}}},
    )

    gate_results_dir = roadmap_env["state_dir"] / "review_gates" / "results"
    gate_results_dir.mkdir(parents=True, exist_ok=True)
    _write_gate_result(gate_results_dir, "PR-0", "gemini_review", branch="feature/a")
    _write_gate_result(gate_results_dir, "PR-0", "codex_gate", branch="feature/a")

    result = manager.reconcile()
    assert result["verdict"] == "pass", (
        "_KNOWN_GATES results carry no dispatch_id today and must not regress"
    )


def test_advance_fully_valid_gate_result_proceeds(roadmap_env, monkeypatch):
    """Fully-valid result (status pass + report on disk + contract_hash + matching project_id + branch) → advance proceeds."""
    manager = rm.RoadmapManager()
    manager.init_roadmap(roadmap_env["roadmap_file"])
    manager.load_feature("feature-a")
    _seed_feature_pr(roadmap_env["state_dir"], "feature-a")
    monkeypatch.setattr(
        rm, "verify_closure",
        lambda **kwargs: {"verdict": "pass", "pr": {"mergeCommit": {"oid": "abc123"}}},
    )

    gate_results_dir = roadmap_env["state_dir"] / "review_gates" / "results"
    gate_results_dir.mkdir(parents=True, exist_ok=True)
    _write_gate_result(gate_results_dir, "PR-0", "gemini_review", branch="feature/a")
    _write_gate_result(gate_results_dir, "PR-0", "codex_gate", branch="feature/a")

    result = manager.advance()

    assert result["advanced"] is True, "fully-valid gate evidence must allow advance"
    assert result["reason"] == "loaded_next_feature"
    assert result["next_feature"] == "feature-b"


# ---------------------------------------------------------------------------
# RA-4: human approval gate
# ---------------------------------------------------------------------------


def _make_high_risk_roadmap(project_root: Path) -> Path:
    """Write a single high-risk human-policy feature roadmap."""
    plan_dir = project_root / "roadmap" / "features" / "feature-hi"
    plan_dir.mkdir(parents=True, exist_ok=True)
    (plan_dir / "FEATURE_PLAN.md").write_text(
        """# Feature: High Risk Feature

**Status**: Draft
**Risk-Class**: high
**Merge-Policy**: human
**Review-Stack**: gemini_review,codex_gate

## Dependency Flow
```text
PR-0 (no dependencies)
```

## PR-0: High Risk PR
**Track**: C
**Priority**: P0
**Complexity**: High
**Skill**: @architect
**Risk-Class**: high
**Merge-Policy**: human
**Review-Stack**: gemini_review,codex_gate
**Dependencies**: []
""",
        encoding="utf-8",
    )
    roadmap_file = project_root / "ROADMAP_HR.yaml"
    roadmap_file.write_text(
        """features:
  - feature_id: feature-hi
    title: High Risk Feature
    plan_path: roadmap/features/feature-hi/FEATURE_PLAN.md
    branch_name: feature/hi
    risk_class: high
    merge_policy: human
    review_stack: [gemini_review, codex_gate]
    depends_on: []
    status: planned
""",
        encoding="utf-8",
    )
    return roadmap_file


def _setup_passing_gates(state_dir: Path, branch: str = "feature/a", project_id: str = "vnx-dev") -> None:
    gate_results_dir = state_dir / "review_gates" / "results"
    gate_results_dir.mkdir(parents=True, exist_ok=True)
    _write_gate_result(gate_results_dir, "PR-0", "gemini_review", branch=branch, project_id=project_id)
    _write_gate_result(gate_results_dir, "PR-0", "codex_gate", branch=branch, project_id=project_id)


def test_advance_blocked_awaiting_human_approval(roadmap_env, monkeypatch):
    """high-risk feature: closure+gates pass but no approval token → awaiting_human_approval."""
    project_root = roadmap_env["project_root"]
    roadmap_file = _make_high_risk_roadmap(project_root)
    monkeypatch.setattr(
        rm, "verify_closure",
        lambda **kwargs: {"verdict": "pass", "pr": {"mergeCommit": {"oid": "abc123"}}},
    )
    _setup_passing_gates(roadmap_env["state_dir"], branch="feature/hi")

    manager = rm.RoadmapManager()
    manager.init_roadmap(roadmap_file)
    manager.load_feature("feature-hi")
    _seed_feature_pr(roadmap_env["state_dir"], "feature-hi")

    result = manager.advance()

    assert result["advanced"] is False
    assert result["reason"] == "awaiting_human_approval"
    assert result["feature_id"] == "feature-hi"
    state = manager.load_state()
    assert state["current_active_feature"] == "feature-hi", "feature must not progress without token"


def test_advance_proceeds_after_approve_and_token_consumed(roadmap_env, monkeypatch):
    """After approve, advance progresses and the token is consumed (single-use)."""
    project_root = roadmap_env["project_root"]
    roadmap_file = _make_high_risk_roadmap(project_root)
    monkeypatch.setattr(
        rm, "verify_closure",
        lambda **kwargs: {"verdict": "pass", "pr": {"mergeCommit": {"oid": "abc123"}}},
    )
    _setup_passing_gates(roadmap_env["state_dir"], branch="feature/hi")

    manager = rm.RoadmapManager()
    manager.init_roadmap(roadmap_file)
    manager.load_feature("feature-hi")
    _seed_feature_pr(roadmap_env["state_dir"], "feature-hi")

    # First attempt: blocked
    first = manager.advance()
    assert first["advanced"] is False
    assert first["reason"] == "awaiting_human_approval"

    # Issue approval
    token = manager.approve("feature-hi", actor="vincent", justification="looks good")
    assert token["consumed"] is False
    assert token["feature_id"] == "feature-hi"

    # Second attempt: should proceed
    result = manager.advance()
    assert result["advanced"] is True or result["reason"] == "no_remaining_features"

    # Token must be consumed (single-use)
    token_path = manager._approval_token_path("feature-hi")
    stored = json.loads(token_path.read_text(encoding="utf-8"))
    assert stored["consumed"] is True, "token must be consumed after advance"
    assert stored["consumed_at"] is not None

    # Third attempt with no new token: blocked again on whatever comes next,
    # but the old consumed token must not re-authorize.
    # Reload state to check feature was actually advanced.
    state = manager.load_state()
    assert "feature-hi" in state["merged_features"], "feature-hi must be marked merged"


def test_conditional_auto_low_advances_without_token(roadmap_env, monkeypatch):
    """conditional_auto + low risk feature advances without any approval token."""
    manager = rm.RoadmapManager()
    manager.init_roadmap(roadmap_env["roadmap_file"])
    manager.load_feature("feature-a")
    _seed_feature_pr(roadmap_env["state_dir"], "feature-a")
    monkeypatch.setattr(
        rm, "verify_closure",
        lambda **kwargs: {"verdict": "pass", "pr": {"mergeCommit": {"oid": "abc123"}}},
    )
    _setup_passing_gates(roadmap_env["state_dir"])

    result = manager.advance()

    # feature-a is conditional_auto + low → no token required → advances
    assert result["advanced"] is True
    assert result["reason"] == "loaded_next_feature"
    assert result["next_feature"] == "feature-b"


def test_approval_token_project_id_stamped_and_feature_pinned(roadmap_env, monkeypatch):
    """ADR-007: token carries project_id; a token issued for feature-a cannot approve feature-b."""
    monkeypatch.setenv("VNX_PROJECT_ID", "proj-x")
    manager = rm.RoadmapManager()
    manager.init_roadmap(roadmap_env["roadmap_file"])

    token = manager.approve("feature-a", actor="vincent", justification="ok")

    # Token must be stamped with the correct project_id
    assert token["project_id"] == "proj-x", "ADR-007: token must carry project_id"
    assert token["feature_id"] == "feature-a"

    # Attempting to load the token as approval for feature-b must return None
    valid_for_b = manager._load_valid_approval_token("feature-b")
    assert valid_for_b is None, "feature-a token must not authorize feature-b"

    # The token IS valid for feature-a
    valid_for_a = manager._load_valid_approval_token("feature-a")
    assert valid_for_a is not None, "token must be valid for feature-a"
    assert valid_for_a["consumed"] is False


def test_consumed_token_does_not_reauthorize(roadmap_env, monkeypatch):
    """A consumed token must not grant a second advance."""
    project_root = roadmap_env["project_root"]
    roadmap_file = _make_high_risk_roadmap(project_root)
    monkeypatch.setattr(
        rm, "verify_closure",
        lambda **kwargs: {"verdict": "pass", "pr": {"mergeCommit": {"oid": "abc123"}}},
    )
    _setup_passing_gates(roadmap_env["state_dir"], branch="feature/hi")

    manager = rm.RoadmapManager()
    manager.init_roadmap(roadmap_file)
    manager.load_feature("feature-hi")
    _seed_feature_pr(roadmap_env["state_dir"], "feature-hi")
    manager.approve("feature-hi", actor="vincent", justification="ok")

    # First advance consumes the token
    r1 = manager.advance()
    assert r1["advanced"] is True or r1["reason"] == "no_remaining_features"

    # Manually re-activate feature-hi to simulate a second advance attempt
    state = manager.load_state()
    state["current_active_feature"] = "feature-hi"
    state["merged_features"] = [f for f in state.get("merged_features", []) if f != "feature-hi"]
    for f in state.get("features", []):
        if f["feature_id"] == "feature-hi":
            f["status"] = "active"
    manager._save_state(state)

    r2 = manager.advance()
    assert r2["advanced"] is False
    assert r2["reason"] == "awaiting_human_approval", "consumed token must not reauthorize"


# ---------------------------------------------------------------------------
# RA-5: per-PR dispatch driver (step)
# ---------------------------------------------------------------------------


def test_step_no_ready_pr_without_a_queue(roadmap_env):
    """No queued PR (the plan path is retired) → no_ready_pr, no side effects."""
    manager = rm.RoadmapManager()
    manager.init_roadmap(roadmap_env["roadmap_file"])
    manager.load_feature("feature-a", no_worktree=True)

    result = manager.run_feature_step()

    assert result["status"] == "no_ready_pr", f"expected no_ready_pr, got: {result}"
    assert result["feature_id"] == "feature-a"

    dispatch_dir = roadmap_env["project_root"] / ".vnx-data" / "dispatches"
    for sub in ("pending", "queue", "staging"):
        assert not list((dispatch_dir / sub).glob("*.md")), f"step must not stage under {sub}/"


def test_step_fails_closed_when_a_queued_pr_cannot_be_staged(roadmap_env):
    """A leftover queued PR must not be reported as drained.

    ADR-047 retired plan-based dispatch creation, so a queued PR can no longer
    be staged by this step. It fails closed instead of pretending the queue is
    empty (which would let autopilot advance past undispatched work).
    """
    from pr_queue_manager import PRQueueManager

    manager = rm.RoadmapManager()
    manager.init_roadmap(roadmap_env["roadmap_file"])
    manager.load_feature("feature-a", no_worktree=True)

    queue_manager = PRQueueManager()
    queue_manager.clear_queue()
    queue_manager.add_pr({
        "id": "PR-0",
        "title": "Feature A PR",
        "size": 100,
        "dependencies": [],
        "skill": "@backend-developer",
        "track": "C",
    })

    result = manager.run_feature_step()

    assert result["status"] == "failed", f"expected failed, got: {result}"
    assert result["pr_id"] == "PR-0"
    assert "retired" in result["reason"]


def test_step_receipt_project_id_stamped(roadmap_env, monkeypatch):
    """ADR-007: roadmap_dispatch_step receipt carries project_id."""
    monkeypatch.setenv("VNX_PROJECT_ID", "proj-step-test")
    receipts = []
    monkeypatch.setattr(rm, "emit_governance_receipt", lambda *a, **kw: receipts.append(kw))

    manager = rm.RoadmapManager()
    manager.init_roadmap(roadmap_env["roadmap_file"])
    manager.load_feature("feature-a", no_worktree=True)

    manager.run_feature_step()

    step_receipt = next(
        (r for r in receipts if r.get("project_id") == "proj-step-test" and r.get("status") == "no_ready_pr"),
        None,
    )
    assert step_receipt is not None, "roadmap_dispatch_step receipt not emitted"
    assert step_receipt["feature_id"] == "feature-a"


def test_step_no_active_feature_returns_status(roadmap_env, monkeypatch):
    """step with no active feature returns no_active_feature without side effects."""
    manager = rm.RoadmapManager()
    manager.init_roadmap(roadmap_env["roadmap_file"])
    # intentionally do NOT load any feature

    result = manager.run_feature_step()

    assert result["status"] == "no_active_feature"


# ---------------------------------------------------------------------------
# RA-6: autopilot tick
# ---------------------------------------------------------------------------


def test_autopilot_tick_disabled_when_flag_unset(roadmap_env, monkeypatch):
    """VNX_ROADMAP_AUTOPILOT unset → tick returns disabled, no progression."""
    monkeypatch.delenv("VNX_ROADMAP_AUTOPILOT", raising=False)

    manager = rm.RoadmapManager()
    manager.init_roadmap(roadmap_env["roadmap_file"])
    manager.load_feature("feature-a", no_worktree=True)

    result = manager.autopilot_tick()

    assert result["status"] == "disabled"
    state = manager.load_state()
    assert state["current_active_feature"] == "feature-a", "flag off must not cause progression"


def test_autopilot_tick_full_loop_advances_a_to_b(roadmap_env, monkeypatch):
    """Queue drained + gates pass → the tick advances A→B.

    The plan path is retired (A6), so nothing is queued and the tick goes
    straight to the advance leg instead of dispatching a PR first.
    """
    monkeypatch.setenv("VNX_ROADMAP_AUTOPILOT", "1")

    manager = rm.RoadmapManager()
    manager.init_roadmap(roadmap_env["roadmap_file"])
    manager.load_feature("feature-a", no_worktree=True)

    monkeypatch.setattr(
        rm, "verify_closure",
        lambda **kwargs: {"verdict": "pass", "pr": {"mergeCommit": {"oid": "abc123"}}},
    )
    _setup_passing_gates(roadmap_env["state_dir"])
    # One seed call covers both legs: the PR id the gate check reads and a
    # clean track-sync (D-N1 gate) for the tick.
    _seed_feature_pr(roadmap_env["state_dir"], "feature-a")

    # feature-a is conditional_auto + low risk → no approval token required
    tick = manager.autopilot_tick()
    assert tick["status"] == "advanced", f"expected advanced, got: {tick}"

    state = manager.load_state()
    assert state["current_active_feature"] == "feature-b"
    assert "feature-a" in state["merged_features"]


def test_autopilot_tick_blocked_when_gates_incomplete(roadmap_env, monkeypatch):
    """Queue drained but gates incomplete (RA-3) → tick blocked, no advancement."""
    monkeypatch.setenv("VNX_ROADMAP_AUTOPILOT", "1")

    manager = rm.RoadmapManager()
    manager.init_roadmap(roadmap_env["roadmap_file"])
    manager.load_feature("feature-a", no_worktree=True)

    monkeypatch.setattr(
        rm, "verify_closure",
        lambda **kwargs: {"verdict": "pass", "pr": {"mergeCommit": {"oid": "abc123"}}},
    )
    # No gate results written → gates_incomplete
    _seed_feature_pr(roadmap_env["state_dir"], "feature-a")  # PR id + clean track-sync

    tick = manager.autopilot_tick()
    assert tick["status"] == "blocked"
    assert tick["reason"] == "gates_incomplete"
    state = manager.load_state()
    assert state["current_active_feature"] == "feature-a", "must not advance with incomplete gates"


def test_autopilot_tick_blocked_awaiting_human_approval(roadmap_env, monkeypatch):
    """High-risk feature: queue drained + gates pass but no approval token → tick blocked (RA-4)."""
    project_root = roadmap_env["project_root"]
    roadmap_file = _make_high_risk_roadmap(project_root)

    monkeypatch.setenv("VNX_ROADMAP_AUTOPILOT", "1")

    monkeypatch.setattr(
        rm, "verify_closure",
        lambda **kwargs: {"verdict": "pass", "pr": {"mergeCommit": {"oid": "abc123"}}},
    )
    _setup_passing_gates(roadmap_env["state_dir"], branch="feature/hi")

    manager = rm.RoadmapManager()
    manager.init_roadmap(roadmap_file)
    manager.load_feature("feature-hi", no_worktree=True)
    _seed_feature_pr(roadmap_env["state_dir"], "feature-hi")  # PR id + clean track-sync

    tick = manager.autopilot_tick()
    assert tick["status"] == "blocked"
    assert tick["reason"] == "awaiting_human_approval"
    state = manager.load_state()
    assert state["current_active_feature"] == "feature-hi", "must not advance without approval token"
