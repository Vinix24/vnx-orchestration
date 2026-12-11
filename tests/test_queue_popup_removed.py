"""tests/test_queue_popup_removed.py — the queue popup is gone (tmux-laag-opruimen C3).

The tmux queue popup asked the operator to approve a dispatch from
``dispatches/queue/`` into ``pending/``. Since ADR-024 dispatches are staged
straight into ``pending/`` and go through the door, so the popup, its watcher
and the key ``VNX_QUEUE_POPUP_ENABLED`` with every reader are removed.

The popup was the default, so a human approved each queued dispatch. Nothing
may start ``queue_auto_accept.sh`` in its place: that would silently drop the
human step. The register keeps the ``queue_watcher`` row parked, naming only
the auto-accept script that stays on disk.
"""
from __future__ import annotations

import re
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
_REMOVED = ("queue_popup_watcher.sh", "queue_ui_enhanced.sh")
_SUPERVISOR = _ROOT / "scripts" / "vnx_supervisor_simple.sh"


def _code_lines(path: Path) -> list:
    return [
        line for line in path.read_text(encoding="utf-8").splitlines()
        if not line.lstrip().startswith("#")
    ]


def test_both_popup_scripts_are_removed() -> None:
    for name in _REMOVED:
        assert not (_ROOT / "scripts" / name).exists(), name


def test_key_is_not_in_config_registry() -> None:
    assert _KEY not in config_registry.CONFIG_REGISTRY


def test_queue_watcher_row_is_parked_and_names_only_auto_accept() -> None:
    parked = {spec.name: spec for spec in dr.read_daemon_register(("parked",))}
    row = parked["queue_watcher"]
    assert row.scripts == ("queue_auto_accept.sh",)
    assert row.state == dr.STATE_PARKED
    assert row.conditional is False
    active = {spec.name for spec in dr.read_daemon_register()}
    assert "queue_watcher" not in active


def test_supervisor_starts_no_queue_watcher() -> None:
    code = "\n".join(_code_lines(_SUPERVISOR))
    assert not re.search(r'start_process\s+"queue_watcher"', code)
    assert "queue_auto_accept" not in code
    assert "queue_popup" not in code
    assert "queue_ui_enhanced" not in code
    assert _KEY not in code


def test_process_list_carries_no_popup_watcher() -> None:
    for name in _REMOVED:
        assert name not in vnx_process_ux.MANAGED_PROCESSES.values()


def test_no_start_or_status_surface_names_the_popup_or_its_key() -> None:
    for rel in (
        "bin/vnx",
        "scripts/commands/start.sh",
        "scripts/vnx_supervisor_simple.sh",
        "scripts/update_dashboard_status.sh",
        "scripts/generate_valid_dashboard.sh",
        "scripts/lib/vnx_start_runtime.py",
        "scripts/lib/architecture_components.py",
        "scripts/lib/daemon_register.py",
        "scripts/queue_auto_accept.sh",
    ):
        text = (_ROOT / rel).read_text(encoding="utf-8")
        for needle in ("queue_popup_watcher", "queue_ui_enhanced", _KEY, "queue_popup_enabled"):
            assert needle not in text, f"{rel}: {needle}"
