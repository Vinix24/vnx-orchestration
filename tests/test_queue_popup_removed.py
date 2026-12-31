"""tests/test_queue_popup_removed.py — the queue popup and the queue watcher are gone.

The tmux queue popup asked the operator to approve a dispatch from
``dispatches/queue/`` into ``pending/``. Since ADR-024 dispatches are staged
straight into ``pending/`` and go through the door, so the popup, its watcher
and the key ``VNX_QUEUE_POPUP_ENABLED`` with every reader are removed.

The popup was the default, so a human approved each queued dispatch.
``queue_auto_accept.sh`` moved the same files without that human step. Nothing
started it and nothing writes to ``queue/`` any more, so the script and its
``queue_watcher`` register row are removed too.
"""
from __future__ import annotations

import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
for _p in (_ROOT / "scripts" / "lib", _ROOT / "scripts"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import config_registry  # noqa: E402
import daemon_register as dr  # noqa: E402
import vnx_process_ux  # noqa: E402

_KEY = "VNX_QUEUE_POPUP_ENABLED"
_REMOVED = ("queue_popup_watcher.sh", "queue_ui_enhanced.sh", "queue_auto_accept.sh")


def test_queue_scripts_are_removed() -> None:
    for name in _REMOVED:
        assert not (_ROOT / "scripts" / name).exists(), name


def test_key_is_not_in_config_registry() -> None:
    assert _KEY not in config_registry.CONFIG_REGISTRY


def test_register_has_no_queue_watcher_row_in_any_state() -> None:
    rows = dr.read_daemon_register(sorted(dr.VALID_STATES))
    assert "queue_watcher" not in {spec.name for spec in rows}
    assert not {script for spec in rows for script in spec.scripts} & set(_REMOVED)


def test_process_list_carries_no_queue_script() -> None:
    for name in _REMOVED:
        assert name not in vnx_process_ux.MANAGED_PROCESSES.values()


def test_no_start_or_status_surface_names_a_removed_script_or_the_key() -> None:
    for rel in (
        "bin/vnx",
        "scripts/commands/start.sh",
        "scripts/commands/resume.sh",
        "scripts/update_dashboard_status.sh",
        "scripts/generate_valid_dashboard.sh",
        "scripts/lib/vnx_start_runtime.py",
        "scripts/lib/architecture_components.py",
        "scripts/lib/daemon_register.py",
    ):
        text = (_ROOT / rel).read_text(encoding="utf-8")
        for needle in (
            "queue_popup_watcher", "queue_ui_enhanced", "queue_auto_accept", _KEY, "queue_popup_enabled",
        ):
            assert needle not in text, f"{rel}: {needle}"
