"""tests/test_smart_tap_removed.py — smart_tap is gone (tmux-laag-opruimen C2).

The smart_tap pane daemon turned T0 manager blocks into dispatches. Since
ADR-024 every dispatch goes through the door, so the daemon, its register
row, its kill-list entry and every start/stop/status reader are removed.
These tests pin that no start, stop or list surface names it again.
"""
from __future__ import annotations

import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
for _p in (_ROOT / "scripts" / "lib", _ROOT / "scripts"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import daemon_register as dr  # noqa: E402
import vnx_process_ux  # noqa: E402

# Built from its stem so this absence test is not itself a reference for
# scripts/ci/retired_paths.d/dlv-22390c03ba5a.txt.
_STEM = "smart_tap_json_translator"
_SCRIPT = f"{_STEM}.sh"


def test_register_carries_no_smart_tap_row() -> None:
    names = {spec.name for spec in dr.read_daemon_register()}
    scripts = {s for spec in dr.read_daemon_register() for s in spec.scripts}
    assert "smart_tap" not in names
    assert _SCRIPT not in scripts
    assert "smart_tap" not in dr.NOT_EXPECTED_DAEMONS


def test_process_list_carries_no_smart_tap() -> None:
    assert "smart_tap" not in vnx_process_ux.MANAGED_PROCESSES
    assert _SCRIPT not in vnx_process_ux.MANAGED_PROCESSES.values()


def test_script_file_is_removed() -> None:
    assert not (_ROOT / "scripts" / _SCRIPT).exists()


def test_no_start_stop_or_kill_surface_names_it() -> None:
    for rel in (
        "bin/vnx",
        "scripts/vnx_supervisor_simple.sh",
        "scripts/update_dashboard_status.sh",
        "scripts/generate_valid_dashboard.sh",
    ):
        text = (_ROOT / rel).read_text(encoding="utf-8")
        assert "smart_tap" not in text, rel
