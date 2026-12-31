#!/usr/bin/env python3
"""Tests for the directory `vnx handoff show` falls back to, and its reader.

Covers:
  1. rotation_handoff_dir(): project_id-scoped, under the root the canonical
     resolver picks.
  2. Terminal-name path-traversal validation (`--terminal` is untrusted CLI
     input).
  3. handoff_reader: reads a handoff.md.
  4. Removed names stay removed: the control-plane API of OI-1042, and the
     handoff writer and ready signal of TL-2.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "scripts" / "lib"))
sys.path.insert(0, str(Path(__file__).parent.parent / "scripts"))

import context_rotation as cr  # noqa: E402
import handoff_reader as hr  # noqa: E402
import vnx_paths  # noqa: E402

REPO_ROOT = Path(__file__).parent.parent
PROJECT_ID = "vnx-rotation-test"


# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------

@pytest.fixture()
def isolated_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Isolate resolve_central_data_dir()'s Path.home()-based resolution so
    tests never touch the real ~/.vnx-data."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    return home


# ---------------------------------------------------------------------------
# 1. rotation_handoff_dir()
# ---------------------------------------------------------------------------

class TestRotationHandoffDir:
    def test_project_id_scoped_across_two_projects(
        self, isolated_home: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # The autouse _vnx_data_dir_isolation conftest fixture pins
        # VNX_DATA_DIR_EXPLICIT=1 for every test (a safety net against ever
        # touching the real ~/.vnx-data). That explicit override is, by
        # design, project_id-independent (it collapses every project onto
        # one operator-chosen dir) — this test needs the *default*, no
        # override resolution to exercise project_id-scoping, so it opts
        # out via the documented escape hatch.
        monkeypatch.delenv("VNX_DATA_DIR_EXPLICIT", raising=False)

        dir_a = cr.rotation_handoff_dir("project-a", "T0")
        dir_b = cr.rotation_handoff_dir("project-b", "T0")
        assert dir_a != dir_b

    def test_lies_under_the_root_the_canonical_resolver_picks(
        self, isolated_home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Not a hardcoded central dir the project never uses, and asking for
        the path creates nothing."""
        monkeypatch.delenv("VNX_DATA_DIR_EXPLICIT", raising=False)
        resolved_root = vnx_paths._resolve_state_root("fresh-horizon-project", tmp_path)

        produced = cr.rotation_handoff_dir("fresh-horizon-project", "T0", tmp_path)
        assert produced == resolved_root / "rotation_handovers" / "T0"
        assert not resolved_root.exists()


# ---------------------------------------------------------------------------
# 2. Terminal-name path-traversal validation
# ---------------------------------------------------------------------------

class TestTerminalValidation:
    """Codex P2: `--terminal` is untrusted CLI input and becomes a path
    component in rotation_handoff_dir(). A value like
    "../../../../.ssh/x" must never let a caller escape the central data
    dir."""

    TRAVERSAL_INPUTS = [
        "../../../../.ssh/x",
        "../evil",
        "T0/../../etc",
        "a/b",
        "a\\b",
        "..",
        ".",
        "",
        "/etc/passwd",
    ]

    PATH_HELPERS = [
        cr.rotation_handoff_dir,
    ]

    @pytest.mark.parametrize("bad_terminal", TRAVERSAL_INPUTS)
    def test_path_helpers_reject_traversal(self, isolated_home: Path, bad_terminal: str) -> None:
        for helper in self.PATH_HELPERS:
            with pytest.raises(ValueError):
                helper(PROJECT_ID, bad_terminal)

    @pytest.mark.parametrize("bad_terminal", TRAVERSAL_INPUTS)
    def test_traversal_never_escapes_central_dir(self, isolated_home: Path, bad_terminal: str) -> None:
        base = cr._project_data_root(PROJECT_ID)
        for helper in self.PATH_HELPERS:
            try:
                produced = helper(PROJECT_ID, bad_terminal)
            except ValueError:
                continue  # rejected outright — cannot have escaped anything
            # If a helper somehow didn't raise, the produced path must still
            # resolve inside the project's resolved data root.
            assert str(produced.resolve()).startswith(str(base.resolve()))

    @pytest.mark.parametrize("good_terminal", ["T0", "T1", "T2", "T3", "my-term_1", "ABC123"])
    def test_valid_terminal_names_still_work(self, isolated_home: Path, good_terminal: str) -> None:
        base = cr._project_data_root(PROJECT_ID)
        for helper in self.PATH_HELPERS:
            produced = helper(PROJECT_ID, good_terminal)
            assert str(produced.resolve()).startswith(str(base.resolve()))


# ---------------------------------------------------------------------------
# 3. handoff_reader
# ---------------------------------------------------------------------------

class TestHandoffReader:
    def test_reads_every_field_and_section(self, tmp_path: Path) -> None:
        handoff_path = tmp_path / "handoff.md"
        handoff_path.write_text(
            f"---\ncontext: t0-rotation\nproject: {PROJECT_ID}\n"
            "date: 2026-07-12T00:00:00Z\nbranch: round-trip-branch\n---\n\n"
            "## Waar we middenin zitten\n\nWorking tree clean.\n\n"
            "## State\n\n- Branch: `round-trip-branch`\n\n## Next steps\n\n1. Go on.\n",
            encoding="utf-8",
        )
        briefing = hr.read_handoff(handoff_path)

        assert briefing is not None
        assert briefing.project == PROJECT_ID
        assert briefing.branch == "round-trip-branch"
        assert briefing.context == "t0-rotation"
        assert "Working tree clean" in briefing.waar_we_middenin_zitten
        assert "round-trip-branch" in briefing.state
        assert briefing.next_steps == "1. Go on."

    def test_missing_file_returns_none(self, tmp_path: Path) -> None:
        assert hr.read_handoff(tmp_path / "nope.md") is None

    def test_format_briefing_includes_all_sections(self) -> None:
        briefing = hr.HandoffBriefing(
            context="t0-rotation", project="p", date="d", branch="b",
            waar_we_middenin_zitten="wip text", state="state text", next_steps="next text",
        )
        rendered = hr.format_briefing(briefing)
        assert "wip text" in rendered
        assert "state text" in rendered
        assert "next text" in rendered


# ---------------------------------------------------------------------------
# 4. The removed names stay removed
# ---------------------------------------------------------------------------

class TestDeadRotationApiRemoved:
    """OI-1042: context_rotation.checkpoint() had ZERO production callers —
    rotation execution happens via a separate implementation
    (hooks/vnx_rotate.sh + the operator /rotate flow) that shares none of
    this module's code. The whole checkpoint control-plane
    (checkpoint/decide_rotation/RotationPolicy/respawn and their state
    files) was removed as dead governance code: a mechanism that exists
    only in the library reads as if it runs, which is worse than no code.
    This guard keeps the dead API from being quietly reintroduced without a
    production caller."""

    DEAD_API = [
        "checkpoint",
        "decide_rotation",
        "RotationPolicy",
        "RotationDecision",
        "RotationOutcome",
        "respawn",
        "RespawnResult",
        "SpawnPartialFailure",
        "durable_state_path",
        "request_marker_path",
        # TL-2: the writer had no caller, the ready signal no reader.
        "write_t0_handoff",
        "write_ready_signal",
        "ready_signal_path",
        "rotation_state_dir",
        "_git_snapshot",
        "_horizon_snapshot",
    ]

    @pytest.mark.parametrize("symbol", DEAD_API)
    def test_dead_symbol_absent(self, symbol: str) -> None:
        assert not hasattr(cr, symbol), (
            f"context_rotation.{symbol} was removed (OI-1042, TL-2: no production "
            "caller or reader). Reintroducing it requires a real production caller."
        )

    def test_dead_policy_config_absent(self) -> None:
        """configs/context_rotation.yaml existed only for RotationPolicy.load();
        with the policy surface removed, a resurrected config file would be
        dead weight that reads as a live switch."""
        assert not (REPO_ROOT / "configs" / "context_rotation.yaml").exists()
