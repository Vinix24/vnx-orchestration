"""tests/test_horizon_cli.py — `vnx horizon` pip-CLI command group (D1).

Verifies D1 of claudedocs/2026-07-05-horizon-planning-module-PLAN.md:

- `vnx horizon` wraps the existing planning_cli engine — no new logic.
- State resolves via the CENTRAL data root (`_engine.resolve_data_root`,
  matching `vnx track`/`vnx status`) — NOT `planning_cli._resolve_state_dir`'s
  repo-local degraded `<git-root>/.vnx-data/state` path.
- `--project-id` is required/resolved explicitly (ADR-007): a missing
  --project-id in an unresolvable context is rejected, never silently
  defaulted to 'vnx-dev'.
- `vnx objective` and `vnx deliverable` are full aliases of the same handler
  functions as `vnx horizon` / `vnx horizon deliverable`.
- `vnx horizon --help` lists the full subcommand surface.
"""

from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
_LIB = REPO_ROOT / "scripts" / "lib"
_SCRIPTS = REPO_ROOT / "scripts"
_MIGRATIONS = REPO_ROOT / "schemas" / "migrations"
for _p in (str(REPO_ROOT), str(_LIB), str(_SCRIPTS)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import schema_migration  # noqa: E402

from fixtures.dispatches_schema_fixture import ensure_dispatches_columns  # noqa: E402

from vnx_cli import _engine  # noqa: E402
from vnx_cli.main import main as vnx_main  # noqa: E402


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

def _bootstrap_store(state_dir: Path) -> None:
    """Pre-migrate a runtime_coordination.db far enough for the planning
    surface (tracks/deliverables/plan-gate): 22 (track layer), 24 (tenant
    scoping), 27 (horizon + deliverables view), 28 (derived_status)."""
    state_dir.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(state_dir / "runtime_coordination.db"))
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS dispatches (id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "dispatch_id TEXT NOT NULL, project_id TEXT NOT NULL DEFAULT 'vnx-dev', "
        "state TEXT NOT NULL DEFAULT 'queued', terminal_id TEXT, track TEXT, "
        "priority TEXT DEFAULT 'P2', pr_ref TEXT, gate TEXT, "
        "attempt_count INTEGER NOT NULL DEFAULT 0, bundle_path TEXT, "
        "created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')), "
        "updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')), "
        "expires_after TEXT, metadata_json TEXT DEFAULT '{}', "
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
    ]:
        sql = (_MIGRATIONS / filename).read_text(encoding="utf-8")
        schema_migration.apply_script_if_below(conn, version, sql)
        conn.commit()
    # Preflight normally owned by migrate_future_system.py: 0027's deliverables
    # VIEW selects dispatches.output_ref/output_kind, which the minimal
    # dispatches table above doesn't carry yet.
    ensure_dispatches_columns(conn)
    conn.commit()
    for version, filename in [
        (27, "0027_planning_horizon_and_deliverable_view.sql"),
        (28, "0028_tracks_derived_status.sql"),
    ]:
        sql = (_MIGRATIONS / filename).read_text(encoding="utf-8")
        schema_migration.apply_script_if_below(conn, version, sql)
        conn.commit()
    conn.close()


@pytest.fixture()
def isolated_env(monkeypatch):
    """Strip ambient VNX_* env so resolution is deterministic per-test."""
    for key in (
        "VNX_DATA_HOME", "VNX_DATA_DIR", "VNX_DATA_DIR_EXPLICIT",
        "VNX_PROJECT_ID", "VNX_STATE_DIR", "VNX_CANONICAL_ROOT", "PROJECT_ROOT",
    ):
        monkeypatch.delenv(key, raising=False)


@pytest.fixture()
def project(tmp_path, isolated_env, monkeypatch):
    """An isolated, non-git project dir + a pre-migrated CENTRAL store wired
    via VNX_DATA_DIR_EXPLICIT (the highest-precedence override) — deliberately
    decoupled from --project-id resolution so store-location assertions and
    project-id assertions can be tested independently."""
    project_dir = tmp_path / "proj"
    project_dir.mkdir()
    data_root = tmp_path / "central-data"
    monkeypatch.setenv("VNX_DATA_DIR_EXPLICIT", "1")
    monkeypatch.setenv("VNX_DATA_DIR", str(data_root))
    state_dir = data_root / "state"
    _bootstrap_store(state_dir)
    # Pin CWD to the isolated (non-git) project dir so project_id auto-resolution
    # (which also consults CWD) never accidentally picks up this repo's own
    # git remote / any ancestor .vnx-project-id marker.
    monkeypatch.chdir(project_dir)
    return project_dir, state_dir


def _run(monkeypatch, capsys, argv):
    monkeypatch.setattr(sys, "argv", ["vnx", *argv])
    with pytest.raises(SystemExit) as exc:
        vnx_main()
    out = capsys.readouterr()
    return exc.value.code, out.out, out.err


# ---------------------------------------------------------------------------
# add / list round trip + central store resolution
# ---------------------------------------------------------------------------

def test_horizon_add_list_round_trip(project, monkeypatch, capsys):
    project_dir, state_dir = project

    rc, out, err = _run(monkeypatch, capsys, [
        "horizon", "add", "feat-h1", "Feature H1", "shipped", "--plan-scope", "architecture", "--plan-question", "How?",
        "--project-id", "horizon-test", "--project-dir", str(project_dir),
    ])
    assert rc == 0, err

    rc, out, err = _run(monkeypatch, capsys, [
        "horizon", "list", "--project-id", "horizon-test",
        "--project-dir", str(project_dir), "--json",
    ])
    assert rc == 0, err
    data = json.loads(out)
    assert {d["track_id"] for d in data} == {"feat-h1"}


def test_horizon_list_hides_done_by_default(project, monkeypatch, capsys):
    """Actionable-by-default: `horizon list` hides done tracks (they stay in
    their band + the receipt ledger); --all and --phase done surface them
    explicitly. Keeps a reconciled-but-unarchived track from reading as drift."""
    project_dir, state_dir = project
    pid = "horizon-test"

    for tid in ("feat-open", "feat-shipped"):
        rc, _, err = _run(monkeypatch, capsys, [
            "horizon", "add", tid, f"Title {tid}", "shipped", "--plan-scope", "architecture", "--plan-question", "How?",
            "--project-id", pid, "--project-dir", str(project_dir),
        ])
        assert rc == 0, err

    # `add` always creates phase=queued; mark one done directly.
    conn = sqlite3.connect(str(state_dir / "runtime_coordination.db"))
    try:
        conn.execute(
            "UPDATE tracks SET phase = 'done' WHERE track_id = ? AND project_id = ?",
            ("feat-shipped", pid),
        )
        conn.commit()
    finally:
        conn.close()

    def _ids(extra):
        rc, out, err = _run(monkeypatch, capsys, [
            "horizon", "list", "--project-id", pid,
            "--project-dir", str(project_dir), "--json", *extra,
        ])
        assert rc == 0, err
        return {d["track_id"] for d in json.loads(out)}

    assert _ids([]) == {"feat-open"}                                  # default: done hidden
    assert _ids(["--all"]) == {"feat-open", "feat-shipped"}           # --all: both
    assert _ids(["--phase", "done"]) == {"feat-shipped"}              # explicit done


def test_horizon_resolves_central_store_not_repo_local(project, monkeypatch, capsys):
    project_dir, state_dir = project

    expected_state_dir = _engine.resolve_data_root(project_dir) / "state"
    assert expected_state_dir == state_dir

    rc, _, err = _run(monkeypatch, capsys, [
        "horizon", "add", "feat-h2", "Feature H2", "shipped", "--plan-scope", "architecture", "--plan-question", "How?",
        "--project-id", "horizon-test", "--project-dir", str(project_dir),
    ])
    assert rc == 0, err

    # The track landed in the pre-migrated CENTRAL store, not a repo-local
    # `<project_dir>/.vnx-data/state` (which was never created) or this
    # checkout's own `.vnx-data/state` (planning_cli's degraded default).
    assert not (project_dir / ".vnx-data").exists()
    conn = sqlite3.connect(str(state_dir / "runtime_coordination.db"))
    try:
        row = conn.execute(
            "SELECT track_id FROM tracks WHERE track_id = ? AND project_id = ?",
            ("feat-h2", "horizon-test"),
        ).fetchone()
    finally:
        conn.close()
    assert row is not None


# ---------------------------------------------------------------------------
# project-id resolution (ADR-007) — never a silent 'vnx-dev' fallback
# ---------------------------------------------------------------------------

def test_horizon_missing_project_id_is_rejected_not_defaulted(project, monkeypatch, capsys):
    project_dir, state_dir = project

    rc, out, err = _run(monkeypatch, capsys, [
        "horizon", "list", "--project-dir", str(project_dir),
    ])
    assert rc == 2
    assert "vnx-dev" not in err
    assert "project-id" in err or "project_id" in err

    # No 'vnx-dev' row was ever created/queried against the store.
    conn = sqlite3.connect(str(state_dir / "runtime_coordination.db"))
    try:
        count = conn.execute(
            "SELECT COUNT(*) FROM tracks WHERE project_id = 'vnx-dev'"
        ).fetchone()[0]
    finally:
        conn.close()
    assert count == 0


def test_horizon_resolves_project_id_from_marker_when_unambiguous(project, monkeypatch, capsys):
    project_dir, state_dir = project
    (project_dir / ".vnx-project-id").write_text("marker-proj\n", encoding="utf-8")

    rc, out, err = _run(monkeypatch, capsys, [
        "horizon", "add", "feat-marker", "Marker Feature", "shipped", "--plan-scope", "architecture", "--plan-question", "How?",
        "--project-dir", str(project_dir),
    ])
    assert rc == 0, err

    conn = sqlite3.connect(str(state_dir / "runtime_coordination.db"))
    try:
        row = conn.execute(
            "SELECT project_id FROM tracks WHERE track_id = 'feat-marker'"
        ).fetchone()
    finally:
        conn.close()
    assert row is not None
    assert row[0] == "marker-proj"


# ---------------------------------------------------------------------------
# objective / deliverable aliases hit the SAME handlers as horizon
# ---------------------------------------------------------------------------

def test_objective_alias_reads_same_store_as_horizon(project, monkeypatch, capsys):
    project_dir, state_dir = project

    rc, _, err = _run(monkeypatch, capsys, [
        "horizon", "add", "feat-alias1", "Alias via horizon", "shipped", "--plan-scope", "architecture", "--plan-question", "How?",
        "--project-id", "horizon-test", "--project-dir", str(project_dir),
    ])
    assert rc == 0, err

    rc, out, err = _run(monkeypatch, capsys, [
        "objective", "list", "--project-id", "horizon-test",
        "--project-dir", str(project_dir), "--json",
    ])
    assert rc == 0, err
    assert "feat-alias1" in {d["track_id"] for d in json.loads(out)}

    rc, _, err = _run(monkeypatch, capsys, [
        "objective", "add", "feat-alias2", "Alias via objective", "shipped", "--plan-scope", "architecture", "--plan-question", "How?",
        "--project-id", "horizon-test", "--project-dir", str(project_dir),
    ])
    assert rc == 0, err

    rc, out, err = _run(monkeypatch, capsys, [
        "horizon", "list", "--project-id", "horizon-test",
        "--project-dir", str(project_dir), "--json",
    ])
    assert rc == 0, err
    ids = {d["track_id"] for d in json.loads(out)}
    assert {"feat-alias1", "feat-alias2"} <= ids


def test_deliverable_alias_reads_same_store_as_horizon_deliverable(project, monkeypatch, capsys):
    project_dir, state_dir = project

    rc, _, err = _run(monkeypatch, capsys, [
        "horizon", "add", "feat-dlv", "Deliverable host", "shipped", "--plan-scope", "architecture", "--plan-question", "How?",
        "--project-id", "horizon-test", "--project-dir", str(project_dir),
    ])
    assert rc == 0, err

    rc, out, err = _run(monkeypatch, capsys, [
        "deliverable", "add", "--objective", "feat-dlv", "--output-kind", "doc",
        "--title", "via top-level alias",
        "--project-id", "horizon-test", "--project-dir", str(project_dir),
    ])
    assert rc == 0, err

    rc, out, err = _run(monkeypatch, capsys, [
        "horizon", "deliverable", "list", "--objective", "feat-dlv",
        "--project-id", "horizon-test", "--project-dir", str(project_dir), "--json",
    ])
    assert rc == 0, err
    records = json.loads(out)
    assert any(r.get("track") == "feat-dlv" for r in records)

    rc, out, err = _run(monkeypatch, capsys, [
        "horizon", "deliverable", "add", "--objective", "feat-dlv", "--output-kind", "post",
        "--title", "via nested horizon",
        "--project-id", "horizon-test", "--project-dir", str(project_dir),
    ])
    assert rc == 0, err

    rc, out, err = _run(monkeypatch, capsys, [
        "deliverable", "list", "--objective", "feat-dlv",
        "--project-id", "horizon-test", "--project-dir", str(project_dir), "--json",
    ])
    assert rc == 0, err
    records = json.loads(out)
    assert len(records) == 2


# ---------------------------------------------------------------------------
# --help lists the full surface
# ---------------------------------------------------------------------------

def test_horizon_help_lists_full_surface(monkeypatch, capsys):
    rc, out, _ = _run(monkeypatch, capsys, ["horizon", "--help"])
    assert rc == 0
    for verb in (
        "add", "list", "show", "sync", "drift", "reconcile",
        "reconcile-review", "reconcile-streak", "close", "reopen",
        "link-pr", "unlink-pr", "unmark-delivery", "set-lane-hint", "set-goal",
        "deliverable", "plan-gate",
    ):
        assert verb in out, f"missing verb in `vnx horizon --help`: {verb}"


def test_objective_and_deliverable_alias_help(monkeypatch, capsys):
    rc, out, _ = _run(monkeypatch, capsys, ["objective", "--help"])
    assert rc == 0
    for verb in (
        "add", "list", "show", "sync", "drift", "reconcile",
        "reconcile-review", "reconcile-streak", "close", "reopen",
        "link-pr", "unlink-pr", "unmark-delivery", "set-lane-hint", "set-goal",
    ):
        assert verb in out
    # objective is the OBJECTIVE-domain alias only — deliverable/plan-gate stay
    # on their own top-level surfaces, matching bin/vnx's existing split.
    assert "deliverable" not in out
    assert "plan-gate" not in out

    rc, out, _ = _run(monkeypatch, capsys, ["deliverable", "--help"])
    assert rc == 0
    for verb in ("add", "list", "promote"):
        assert verb in out


def test_horizon_deliverable_and_plan_gate_help_list_full_surface(monkeypatch, capsys):
    rc, out, _ = _run(monkeypatch, capsys, ["horizon", "deliverable", "--help"])
    assert rc == 0
    for verb in ("add", "list", "promote"):
        assert verb in out

    rc, out, _ = _run(monkeypatch, capsys, ["horizon", "plan-gate", "--help"])
    assert rc == 0
    for verb in ("seed", "run", "status"):
        assert verb in out


# ---------------------------------------------------------------------------
# repo_root defaulting + drift no-crash (central-mode-path-correctness, round 3)
# ---------------------------------------------------------------------------

from types import SimpleNamespace  # noqa: E402

from vnx_cli.commands import horizon as _horizon  # noqa: E402


def test_default_repo_root_sets_from_project_dir(tmp_path):
    args = SimpleNamespace(project_dir=str(tmp_path))
    _horizon._default_repo_root(args)
    assert args.repo_root == str(tmp_path.resolve())


def test_default_repo_root_preserves_explicit(tmp_path):
    args = SimpleNamespace(project_dir=str(tmp_path), repo_root="/explicit/root")
    _horizon._default_repo_root(args)
    assert args.repo_root == "/explicit/root"


def test_horizon_drift_no_repo_root_crash(project, monkeypatch, capsys):
    """`vnx horizon drift` must not raise 'Namespace has no attribute repo_root'
    nor emit 'cannot resolve repo root' — the pip CLI defaults repo_root and the
    reconciler tolerates it."""
    project_dir, _ = project
    rc, out, err = _run(monkeypatch, capsys, [
        "horizon", "drift",
        "--project-id", "horizon-test", "--project-dir", str(project_dir),
    ])
    assert "has no attribute 'repo_root'" not in err
    assert "cannot resolve repo root" not in err
    assert rc == 0


def test_horizon_reconcile_no_repo_root_crash(project, monkeypatch, capsys):
    project_dir, _ = project
    rc, out, err = _run(monkeypatch, capsys, [
        "horizon", "reconcile",
        "--project-id", "horizon-test", "--project-dir", str(project_dir),
    ])
    assert "has no attribute 'repo_root'" not in err
    assert "cannot resolve repo root" not in err
    # reconcile returns 0 (nothing to close) or 3 (gh absent) — never a crash.
    assert rc in (0, 3)


# ---------------------------------------------------------------------------
# objective sync imports ONLY the file named with --roadmap (ADR-047 / C2)
# ---------------------------------------------------------------------------

def test_horizon_sync_requires_roadmap_and_exits_2(project, monkeypatch, capsys):
    """No derived default any more: without --roadmap the verb exits 2, writes
    nothing, and never falls through to a project/central ROADMAP template."""
    project_dir, _ = project
    pid = "horizon-test"
    (project_dir / "ROADMAP.yaml").write_text(
        "features:\n  - feature_id: real-track\n    title: Real Track\n    status: shipped\n",
        encoding="utf-8",
    )
    rc, out, err = _run(monkeypatch, capsys, [
        "objective", "sync",
        "--project-id", pid, "--project-dir", str(project_dir), "--json",
    ])
    assert rc == 2, err
    assert "--roadmap" in err
    assert out == ""


def test_horizon_sync_imports_the_named_file(project, monkeypatch, capsys):
    """The operator-named file is what gets projected — and only that file.

    The project does NOT author a ROADMAP.yaml at its root any more; the file is
    passed explicitly, so no phantom `example-feature` from a template can be
    created and no real track can be orphaned."""
    project_dir, state_dir = project
    pid = "horizon-test"

    # Seed one real track into the central store.
    rc, _, err = _run(monkeypatch, capsys, [
        "horizon", "add", "real-track", "Real Track", "shipped", "--plan-scope", "architecture", "--plan-question", "How?",
        "--project-id", pid, "--project-dir", str(project_dir),
    ])
    assert rc == 0, err

    # The file to import lives outside the project root: nothing derives it.
    import_dir = project_dir / "imports"
    import_dir.mkdir()
    roadmap = import_dir / "my-roadmap.yaml"
    roadmap.write_text(
        "features:\n"
        "  - feature_id: real-track\n"
        "    title: Real Track\n"
        "    status: shipped\n",
        encoding="utf-8",
    )

    rc, out, err = _run(monkeypatch, capsys, [
        "objective", "sync", "--roadmap", str(roadmap),
        "--project-id", pid, "--project-dir", str(project_dir), "--json",
    ])
    assert rc == 0, err
    report = json.loads(out)
    s = report["summary"]
    # The real track is recognised (not orphaned) and no phantom example-feature
    # is created — proof the named file was read, not a derived template.
    assert "example-feature" not in report.get("created", [])
    assert s["orphan"] == 0, report
    assert "real-track" not in report.get("orphan", [])


# ---------------------------------------------------------------------------
# link-pr / set-lane-hint — the two verbs planning_cli exposes that were
# missing from the pip CLI (OI-1063). Verifies they resolve through
# _VERB_DISPATCH, delegate to the identical cmd_* function, and round-trip
# their arguments (multiple PR refs, --delivery default of 'partial',
# lane_hint choices).
# ---------------------------------------------------------------------------

import planning_cli  # noqa: E402


def test_link_pr_and_set_lane_hint_resolve_through_verb_dispatch():
    """Both verbs are registered in _VERB_DISPATCH and delegate to the real
    planning_cli cmd_* functions (not reimplemented)."""
    assert _horizon._VERB_DISPATCH["link-pr"] is _horizon._cmd_link_pr
    assert _horizon._VERB_DISPATCH["set-lane-hint"] is _horizon._cmd_set_lane_hint

    # The wrappers delegate to the real planning_cli cmd_* functions.
    assert hasattr(planning_cli, "cmd_objective_link_pr")
    assert hasattr(planning_cli, "cmd_objective_set_lane_hint")


def test_unlink_pr_resolves_through_verb_dispatch():
    """`unlink-pr` (golf Bx, D5b, OI-1664) is registered in _VERB_DISPATCH and
    delegates to the real planning_cli.cmd_objective_unlink_pr (not
    reimplemented) -- same wiring shape as link-pr above. Reachable through
    `vnx_cli.main`'s argparse as of golf Bx D5b fix-forward (20260908-bx-d5b-
    ff-cli-oppervlak) -- see the round-trip/help tests below for the parser
    surface itself."""
    assert _horizon._VERB_DISPATCH["unlink-pr"] is _horizon._cmd_unlink_pr
    assert hasattr(planning_cli, "cmd_objective_unlink_pr")


def _capture_delegate(monkeypatch, name):
    """Stub a planning_cli cmd_* function and capture the args it receives."""
    captured = {}

    def _stub(args):
        captured["args"] = args
        return 0

    monkeypatch.setattr(planning_cli, name, _stub)
    return captured


def test_horizon_link_pr_round_trips_multiple_prs_and_delivery_default(project, monkeypatch, capsys):
    """`vnx horizon link-pr <track> <pr> <pr>` parses multiple PR refs and
    defaults --delivery to 'partial' (fail-closed)."""
    project_dir, _ = project
    captured = _capture_delegate(monkeypatch, "cmd_objective_link_pr")

    rc, _, err = _run(monkeypatch, capsys, [
        "horizon", "link-pr", "feat-link", "#1234", "#1235",
        "--project-id", "horizon-test", "--project-dir", str(project_dir),
    ])
    assert rc == 0, err

    args = captured["args"]
    assert args.track_id == "feat-link"
    assert args.pr == ["#1234", "#1235"]                 # multiple refs preserved, in order
    assert args.delivery == "partial"                    # fail-closed default
    assert args.project_id == "horizon-test"
    # state_dir is the central root, resolved by _prep — not planning_cli's
    # repo-local degraded path.
    assert args.state_dir == str(_engine.resolve_data_root(Path(project_dir)) / "state")


def test_horizon_link_pr_explicit_delivery_and_json_round_trip(project, monkeypatch, capsys):
    project_dir, _ = project
    captured = _capture_delegate(monkeypatch, "cmd_objective_link_pr")
    rc, _, err = _run(monkeypatch, capsys, [
        "horizon", "link-pr", "feat-link", "#7777",
        "--delivery", "complete", "--json",
        "--project-id", "horizon-test", "--project-dir", str(project_dir),
    ])
    assert rc == 0, err
    assert captured["args"].delivery == "complete"
    assert captured["args"].json is True


@pytest.mark.parametrize("domain", ["horizon", "objective"])
def test_closeout_hands_its_flags_to_the_engine(domain, project, monkeypatch, capsys):
    project_dir, _ = project
    captured = _capture_delegate(monkeypatch, "cmd_objective_closeout")
    rc, _, err = _run(monkeypatch, capsys, [
        domain, "closeout", "feat-close", "--run-commands", "--stage-review",
        "--project-id", "horizon-test", "--project-dir", str(project_dir),
    ])
    assert rc == 0, err
    assert captured["args"].run_commands is True
    assert captured["args"].stage_review is True


def test_horizon_link_pr_rejects_unknown_delivery(project, monkeypatch, capsys):
    """argparse rejects a --delivery outside {partial,complete} (exit 2)."""
    project_dir, _ = project
    rc, _, err = _run(monkeypatch, capsys, [
        "horizon", "link-pr", "feat-link", "#1",
        "--delivery", "bogus",
        "--project-id", "horizon-test", "--project-dir", str(project_dir),
    ])
    assert rc == 2


def test_horizon_unlink_pr_round_trips_track_prs_and_reason(project, monkeypatch, capsys):
    """`vnx horizon unlink-pr <track> <pr> <pr> --reason ...` parses multiple
    PR refs and forwards --reason (golf Bx, D5b, OI-1664 fix-forward: the
    argparse surface for the parser-side of unlink-pr, mirroring link-pr's
    round-trip test above)."""
    project_dir, _ = project
    captured = _capture_delegate(monkeypatch, "cmd_objective_unlink_pr")

    rc, _, err = _run(monkeypatch, capsys, [
        "horizon", "unlink-pr", "feat-unlink", "#1234", "#1235",
        "--reason", "superseded by #1240",
        "--project-id", "horizon-test", "--project-dir", str(project_dir),
    ])
    assert rc == 0, err

    args = captured["args"]
    assert args.track_id == "feat-unlink"
    assert args.pr == ["#1234", "#1235"]
    assert args.reason == "superseded by #1240"
    assert args.project_id == "horizon-test"
    assert args.state_dir == str(_engine.resolve_data_root(Path(project_dir)) / "state")


def test_objective_unlink_pr_round_trips_track_prs_and_reason(project, monkeypatch, capsys):
    """Same round trip via the `vnx objective` alias entrance -- proves both
    surfaces (`vnx horizon` and `vnx objective`) reach the new subparser, not
    just one."""
    project_dir, _ = project
    captured = _capture_delegate(monkeypatch, "cmd_objective_unlink_pr")

    rc, _, err = _run(monkeypatch, capsys, [
        "objective", "unlink-pr", "feat-unlink", "#4321",
        "--reason", "linked in error",
        "--project-id", "horizon-test", "--project-dir", str(project_dir),
    ])
    assert rc == 0, err

    args = captured["args"]
    assert args.track_id == "feat-unlink"
    assert args.pr == ["#4321"]
    assert args.reason == "linked in error"


def test_horizon_unlink_pr_empty_reason_is_refused_by_the_real_handler(project, monkeypatch, capsys):
    """A real (non-stubbed) dry-run call with no --reason falls through to
    planning_cli.cmd_objective_unlink_pr's own empty-reason refusal (exit 2,
    no silent bypass) -- proves the validation shipped in the prior commit
    still fires when reached through this new argparse entrance, not just
    when planning_cli.py's own standalone parser is used directly. The
    refusal happens before any track lookup, so no track needs to exist."""
    project_dir, _ = project
    rc, _, err = _run(monkeypatch, capsys, [
        "objective", "unlink-pr", "feat-does-not-exist", "#1",
        "--project-id", "horizon-test", "--project-dir", str(project_dir),
    ])
    assert rc == 2
    assert "reason" in err


def test_horizon_unlink_pr_help_matches_engine_arg_surface(monkeypatch, capsys):
    """`vnx horizon unlink-pr --help` accepts the same arguments as the
    planning_cli engine's own standalone parser (TRACK_ID, PR with
    nargs='+', --reason)."""
    rc, out, _ = _run(monkeypatch, capsys, ["horizon", "unlink-pr", "--help"])
    assert rc == 0
    assert "TRACK_ID" in out
    assert "PR" in out
    assert "--reason" in out


def test_objective_unlink_pr_help_matches_engine_arg_surface(monkeypatch, capsys):
    """Same help surface via the `vnx objective` alias entrance."""
    rc, out, _ = _run(monkeypatch, capsys, ["objective", "unlink-pr", "--help"])
    assert rc == 0
    assert "TRACK_ID" in out
    assert "PR" in out
    assert "--reason" in out


def test_unmark_delivery_resolves_through_verb_dispatch():
    """`unmark-delivery` (OI-1872) is registered in _VERB_DISPATCH and delegates
    to the real planning_cli.cmd_objective_unmark_delivery (not reimplemented)."""
    assert _horizon._VERB_DISPATCH["unmark-delivery"] is _horizon._cmd_unmark_delivery
    assert hasattr(planning_cli, "cmd_objective_unmark_delivery")


def test_horizon_unmark_delivery_round_trips_track_prs_and_reason(project, monkeypatch, capsys):
    """`vnx horizon unmark-delivery <track> <pr> <pr> --reason ...` parses
    multiple PR refs and forwards --reason and the tenant-safe state_dir."""
    project_dir, _ = project
    captured = _capture_delegate(monkeypatch, "cmd_objective_unmark_delivery")

    rc, _, err = _run(monkeypatch, capsys, [
        "horizon", "unmark-delivery", "feat-unmark", "#1234", "#1235",
        "--reason", "OI-1872: back to unmarked",
        "--project-id", "horizon-test", "--project-dir", str(project_dir),
    ])
    assert rc == 0, err

    args = captured["args"]
    assert args.track_id == "feat-unmark"
    assert args.pr == ["#1234", "#1235"]
    assert args.reason == "OI-1872: back to unmarked"
    assert args.project_id == "horizon-test"
    assert args.state_dir == str(_engine.resolve_data_root(Path(project_dir)) / "state")


def test_objective_unmark_delivery_round_trips_through_the_alias(project, monkeypatch, capsys):
    """Same round trip via the `vnx objective` alias entrance."""
    project_dir, _ = project
    captured = _capture_delegate(monkeypatch, "cmd_objective_unmark_delivery")

    rc, _, err = _run(monkeypatch, capsys, [
        "objective", "unmark-delivery", "feat-unmark", "#4321",
        "--reason", "linked as partial by default",
        "--project-id", "horizon-test", "--project-dir", str(project_dir),
    ])
    assert rc == 0, err

    args = captured["args"]
    assert args.track_id == "feat-unmark"
    assert args.pr == ["#4321"]
    assert args.reason == "linked as partial by default"


def test_horizon_unmark_delivery_empty_reason_is_refused_by_the_real_handler(project, monkeypatch, capsys):
    """Unstubbed: no --reason reaches planning_cli's own refusal (exit 2, no
    silent bypass). The refusal comes before any track lookup."""
    project_dir, _ = project
    rc, _, err = _run(monkeypatch, capsys, [
        "objective", "unmark-delivery", "feat-does-not-exist", "#1",
        "--project-id", "horizon-test", "--project-dir", str(project_dir),
    ])
    assert rc == 2
    assert "reason" in err


def test_horizon_unmark_delivery_help_matches_engine_arg_surface(monkeypatch, capsys):
    for entrance in ("horizon", "objective"):
        rc, out, _ = _run(monkeypatch, capsys, [entrance, "unmark-delivery", "--help"])
        assert rc == 0
        assert "TRACK_ID" in out
        assert "PR" in out
        assert "--reason" in out


def test_horizon_set_lane_hint_round_trips_choices(project, monkeypatch, capsys):
    """`vnx horizon set-lane-hint <track> <hint>` accepts governed|direct|unset
    and round-trips lane_hint onto the delegated args."""
    project_dir, _ = project
    for hint in ("governed", "direct", "unset"):
        captured = _capture_delegate(monkeypatch, "cmd_objective_set_lane_hint")
        rc, _, err = _run(monkeypatch, capsys, [
            "horizon", "set-lane-hint", "feat-lane", hint,
            "--project-id", "horizon-test", "--project-dir", str(project_dir),
        ])
        assert rc == 0, err
        assert captured["args"].lane_hint == hint
        assert captured["args"].track_id == "feat-lane"


def test_horizon_set_lane_hint_rejects_unknown_choice(project, monkeypatch, capsys):
    project_dir, _ = project
    rc, _, err = _run(monkeypatch, capsys, [
        "horizon", "set-lane-hint", "feat-lane", "bogus",
        "--project-id", "horizon-test", "--project-dir", str(project_dir),
    ])
    assert rc == 2


def test_horizon_link_pr_help_matches_engine_arg_surface(monkeypatch, capsys):
    """`vnx horizon link-pr --help` accepts the same arguments as the
    planning_cli engine (TRACK_ID, PR with nargs='+', --delivery)."""
    rc, out, _ = _run(monkeypatch, capsys, ["horizon", "link-pr", "--help"])
    assert rc == 0
    assert "TRACK_ID" in out
    assert "PR" in out
    assert "--delivery" in out
    assert "partial" in out and "complete" in out


def test_horizon_set_lane_hint_help_matches_engine_arg_surface(monkeypatch, capsys):
    rc, out, _ = _run(monkeypatch, capsys, ["horizon", "set-lane-hint", "--help"])
    assert rc == 0
    assert "TRACK_ID" in out
    assert "governed" in out and "direct" in out and "unset" in out
