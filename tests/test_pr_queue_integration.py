#!/usr/bin/env python3
"""
Integration Tests for VNX PR Queue System
Tests PR 2.1 through PR 2.5 integration
"""

import os
import pytest
import yaml
import sys
from pathlib import Path

# Add scripts directory to path
SCRIPTS_DIR = Path(__file__).parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

from pr_queue_manager import PRQueueManager


def _real_project_root() -> Path:
    """The project root PRQueueManager resolves WITHOUT any test isolation."""
    saved = {k: os.environ.pop(k, None) for k in ("VNX_PROJECT_ROOT", "PROJECT_ROOT")}
    try:
        from vnx_paths import resolve_paths
        return Path(resolve_paths()["PROJECT_ROOT"])
    finally:
        for k, v in saved.items():
            if v is not None:
                os.environ[k] = v


def _snapshot(path: Path):
    if not path.exists():
        return None
    return (path.stat().st_mtime_ns, path.read_bytes())


@pytest.fixture(scope="module", autouse=True)
def _real_pr_queue_md_untouched():
    """OI-1919: no test in this module may write PR_QUEUE.md in the real checkout.

    Compares mtime plus content of the real-root PR_QUEUE.md before and after the
    module. ADR-047 B4 retired the file and its writer, so both reads are
    ``None``; a writer that comes back fails the module here instead of tripping
    the harness-lane main-checkout guard.
    """
    real_queue = _real_project_root() / "PR_QUEUE.md"
    before = _snapshot(real_queue)
    yield
    after = _snapshot(real_queue)
    assert after == before, f"test module modified the real {real_queue}"


@pytest.fixture(autouse=True)
def _tmp_project_root(tmp_path, monkeypatch):
    """OI-1919: point PROJECT_ROOT (and VNX_HOME) of every test at tmp_path.

    VNX_PROJECT_ROOT is the override vnx_paths honours ahead of the git
    heuristics, so nothing a test resolves under the project root lands in the repo.
    """
    project_root = tmp_path / "project-root"
    project_root.mkdir(parents=True, exist_ok=True)
    vnx_home = tmp_path / "vnx-home"
    vnx_home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("VNX_PROJECT_ROOT", str(project_root))
    monkeypatch.setenv("PROJECT_ROOT", str(project_root))
    monkeypatch.setenv("VNX_HOME", str(vnx_home))


@pytest.fixture
def clean_state(tmp_path, monkeypatch):
    """Clean state directory before each test"""
    state_dir = tmp_path / "data" / "state"
    vnx_home = tmp_path / "vnx-home"
    state_dir.mkdir(parents=True, exist_ok=True)
    vnx_home.mkdir(parents=True, exist_ok=True)

    monkeypatch.setenv("VNX_STATE_DIR", str(state_dir))
    monkeypatch.setenv("VNX_DISPATCH_DIR", str(tmp_path / "data" / "dispatches"))
    monkeypatch.setenv("VNX_HOME", str(vnx_home))
    monkeypatch.setenv("VNX_DATA_DIR", str(tmp_path / "data"))

    yield state_dir


class TestPRQueueStateCreation:
    """Test PR queue state file creation (PR 2.1 + 2.4)"""

    def test_pr_queue_state_creation(self, clean_state):
        """Test PR queue state file is created correctly"""
        manager = PRQueueManager()
        manager.clear_queue()
        manager.set_feature("VNX PR Queue Integration")

        # Add PRs
        prs = [
            {
                'id': 'PR-1',
                'title': 'Queue Structure',
                'size': 200,
                'dependencies': [],
                'skill': '@architect',
                'track': 'A'
            },
            {
                'id': 'PR-2',
                'title': 'Dependency Checker',
                'size': 150,
                'dependencies': ['PR-1'],
                'skill': '@backend-developer',
                'track': 'A'
            },
            {
                'id': 'PR-3',
                'title': 'Recommendation Integration',
                'size': 100,
                'dependencies': ['PR-1', 'PR-2'],
                'skill': '@backend-developer',
                'track': 'A'
            }
        ]

        for pr in prs:
            manager.add_pr(pr)

        # Check VNX state file created
        vnx_state_file = clean_state / "pr_queue_state.yaml"
        assert vnx_state_file.exists(), "VNX state file not created"

        # Read and validate state
        with open(vnx_state_file, 'r') as f:
            state = yaml.safe_load(f)

        assert state['active_feature']['name'] == "VNX PR Queue Integration"
        assert 'PR-1' in state['next_available'], "PR-1 should be available"
        assert state['in_progress'] == []
        assert state['completed_prs'] == []

    def test_pr_queue_state_uses_vnx_state_dir(self, clean_state):
        """Test PR queue state writes to VNX_STATE_DIR"""
        manager = PRQueueManager()
        manager.clear_queue()
        manager.set_feature("Canonical Path Test")

        expected_state_file = clean_state / "pr_queue_state.yaml"
        assert manager.vnx_state_file == expected_state_file
        assert expected_state_file.exists(), "VNX state file not created in VNX_STATE_DIR"

    def test_execution_order_validation(self):
        """Test execution order with topological sort (PR 2.2)"""
        manager = PRQueueManager()
        manager.clear_queue()

        # Add PRs
        prs = [
            {'id': 'PR-1', 'dependencies': [], 'title': 'Base', 'skill': '@developer', 'size': 100},
            {'id': 'PR-2', 'dependencies': ['PR-1'], 'title': 'Middle', 'skill': '@developer', 'size': 100},
            {'id': 'PR-3', 'dependencies': ['PR-1', 'PR-2'], 'title': 'Top', 'skill': '@developer', 'size': 100}
        ]

        for pr in prs:
            manager.add_pr(pr)

        # Check execution order
        success, order, error = manager.get_execution_order()
        assert success, f"Execution order failed: {error}"
        assert order == ["PR-1", "PR-2", "PR-3"], f"Order incorrect: {order}"

    def test_circular_dependency_detection(self):
        """Test circular dependency detection (PR 2.2)"""
        manager = PRQueueManager()
        manager.clear_queue()

        # Create circular dependencies
        circular_prs = [
            {'id': 'PR-A', 'dependencies': ['PR-C'], 'title': 'A', 'skill': '@developer', 'size': 100},
            {'id': 'PR-B', 'dependencies': ['PR-A'], 'title': 'B', 'skill': '@developer', 'size': 100},
            {'id': 'PR-C', 'dependencies': ['PR-B'], 'title': 'C', 'skill': '@developer', 'size': 100}
        ]

        for pr in circular_prs:
            manager.add_pr(pr)

        # Check execution order fails
        success, order, error = manager.get_execution_order()
        assert not success, "Should detect circular dependency"
        assert "Circular dependency" in error, f"Error should mention circular dependency: {error}"

    def test_pr_queue_dual_write_disabled_by_default(self, clean_state):
        """Canonical cutover: legacy mirrors should be off by default."""
        manager = PRQueueManager()
        manager.clear_queue()
        manager.set_feature("Canonical-only")

        legacy_state_file = Path(os.environ["VNX_HOME"]) / "state" / "pr_queue_state.yaml"
        assert not legacy_state_file.exists()


class TestWorkflowIntegration:
    """Test complete workflow integration"""

    def test_end_to_end_workflow(self, clean_state):
        """The state file follows a PR from ready to completed and then offers the next one."""
        manager = PRQueueManager()
        manager.clear_queue()
        manager.set_feature("E2E Test Feature")
        for pr_id, dependencies in (("PR-1", []), ("PR-2", ["PR-1"])):
            manager.add_pr({
                'id': pr_id, 'title': pr_id, 'dependencies': dependencies,
                'skill': '@developer', 'track': 'A', 'size': 100,
            })

        def state():
            return yaml.safe_load((clean_state / "pr_queue_state.yaml").read_text(encoding="utf-8"))

        assert state()['execution_order'] == ['PR-1', 'PR-2']
        assert state()['next_available'] == ['PR-1']

        manager.update_pr_status('PR-1', 'in_progress')
        assert state()['next_available'] == []

        manager.update_pr_status('PR-1', 'completed')
        assert state()['completed_prs'] == ['PR-1']
        assert state()['next_available'] == ['PR-2']


if __name__ == "__main__":
    # Run tests with pytest
    sys.exit(pytest.main([__file__, "-v", "--tb=short"]))
