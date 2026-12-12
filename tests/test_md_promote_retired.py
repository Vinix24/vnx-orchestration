"""tests/test_md_promote_retired.py — the legacy .md promote flow is retired (T-A10).

Track ``terminal-binding-afbouwen``, deliverable P20a. A staged spec bundle
(``dispatches/pending/<id>/dispatch-spec.json``, fired with ``vnx dispatch <id>``)
is the only queue. What this file pins:

A. (gone) the delivery half left with the markdown dispatcher's lifecycle
   library; ``scripts/ci/retired_paths.d`` keeps that file away.
B. ``pr_queue_manager.py promote`` refuses instead of moving a staged ``.md``
   into ``dispatches/queue/`` (or auto-approved ``pending/``). **Red run**: on
   the base commit the command exits 0 and the file appears in ``pending/``.
C. a staged spec bundle is still the door's queue: ``stage_spec_bundle`` writes
   ``pending/<id>/dispatch-spec.json`` and the door's own staged-form predicate
   (``staging_validator._exists_in_dir``) still sees it.
D. the retired promote entry is in the retired-paths fragments, the check is
   clean on this tree, and it fails on a tree that still carries the symbol.
"""

from __future__ import annotations

import importlib
import os
import subprocess
import sys
from pathlib import Path

import pytest

TESTS_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = TESTS_DIR.parent
PR_QUEUE_MANAGER = PROJECT_ROOT / "scripts" / "pr_queue_manager.py"
FRAGMENT = PROJECT_ROOT / "scripts" / "ci" / "retired_paths.d" / "dlv-fa8064ffd4cf.txt"

sys.path.insert(0, str(PROJECT_ROOT / "scripts" / "ci"))
retired_check = importlib.import_module("check_retired_paths")


# ---------------------------------------------------------------------------
# B. the promote entry refuses instead of building a .md queue
# ---------------------------------------------------------------------------

def _promote_env(tmp_path: Path) -> dict:
    data_dir = tmp_path / "data"
    (data_dir / "dispatches" / "staging").mkdir(parents=True)
    (data_dir / "dispatches" / "queue").mkdir(parents=True)
    (data_dir / "dispatches" / "pending").mkdir(parents=True)
    (data_dir / "state").mkdir(parents=True)
    env = dict(os.environ)
    env.update(
        {
            "VNX_DATA_DIR": str(data_dir),
            "VNX_STATE_DIR": str(data_dir / "state"),
            "VNX_DISPATCH_DIR": str(data_dir / "dispatches"),
            "VNX_HOME": str(PROJECT_ROOT),
        }
    )
    return env


def test_promote_cli_refuses_and_writes_no_queue_file(tmp_path):
    env = _promote_env(tmp_path)
    staging_md = Path(env["VNX_DISPATCH_DIR"]) / "staging" / "staged-md-001.md"
    staging_md.write_text(
        "# Staged dispatch\n\n**Role**: backend-developer\n**Track**: A\n", encoding="utf-8"
    )
    proc = subprocess.run(
        [sys.executable, str(PR_QUEUE_MANAGER), "promote", "staged-md-001"],
        capture_output=True,
        text=True,
        check=False,
        env=env,
        cwd=str(PROJECT_ROOT),
    )
    output = (proc.stdout + proc.stderr).lower()
    assert proc.returncode != 0, f"promote must refuse, got rc=0:\n{proc.stdout}"
    assert "retired" in output, output
    dispatches = Path(env["VNX_DISPATCH_DIR"])
    assert list((dispatches / "queue").iterdir()) == []
    assert list((dispatches / "pending").iterdir()) == []
    assert staging_md.exists(), "the staged file must be left where it is"


# ---------------------------------------------------------------------------
# C. a staged spec bundle is still the queue the door fires
# ---------------------------------------------------------------------------

def test_staged_spec_bundle_is_still_dispatchable(tmp_path):
    from dispatch_bridge import stage_spec_bundle
    from staging_validator import _exists_in_dir

    dispatch_id = "dlv-md-promote-retired-001"
    stage_spec_bundle(
        instruction_text="Retired promote flow test.\n",
        project_id="test-project",
        dispatch_id=dispatch_id,
        role="backend-developer",
        target_slot="T1",
        provider="claude",
        model="sonnet",
        data_dir=tmp_path,
    )
    bundle = tmp_path / "dispatches" / "pending" / dispatch_id
    assert (bundle / "dispatch-spec.json").is_file()
    assert (bundle / "instruction.md").is_file()
    assert _exists_in_dir(tmp_path / "dispatches" / "pending", dispatch_id) is True


# ---------------------------------------------------------------------------
# D. the retirement is pinned by scripts/ci/retired_paths.d
# ---------------------------------------------------------------------------

OLD_MODULE = """\
class PRQueueManager:
    def promote_dispatch(self, dispatch_id, force=False):
        return True
"""


def _make_tree(tmp_path: Path, files: dict) -> Path:
    root = tmp_path / "repo"
    root.mkdir(parents=True)
    for rel, content in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    subprocess.run(["git", "-C", str(root), "add", "-A"], check=True)
    return root


def test_fragment_names_the_retired_promote_entry():
    text = FRAGMENT.read_text(encoding="utf-8")
    assert "scripts/pr_queue_manager.py::PRQueueManager.promote_dispatch" in text


def test_retired_paths_check_is_clean_on_this_tree():
    assert retired_check.main(["--root", str(PROJECT_ROOT), "--list", str(FRAGMENT)]) == 0


def test_retired_paths_check_fails_on_a_tree_that_still_carries_promote(tmp_path):
    """The fragment has teeth: the pre-change module fails the check."""
    old_tree = _make_tree(tmp_path, {"scripts/pr_queue_manager.py": OLD_MODULE})
    rc = retired_check.main(["--root", str(old_tree), "--list", str(FRAGMENT)])
    assert rc == 1, "a tree that still defines promote_dispatch must fail the retired-paths check"
