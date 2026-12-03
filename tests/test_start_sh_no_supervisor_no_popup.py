"""`vnx start` launches no supervisor and binds no popup key (tmux-laag-opruimen C8a, P19).

The supervisor launch and the queue-popup keybindings were dead parts of the
T0 start path: `supervisor.log` was last written in 2026-06/07 and the popup
keys targeted a session layout that no longer exists. What stays is the T0
session start, the compact-window settings (#3256) and the launchd-guarded
receipt processor start at both the re-heal and the fresh-session site.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
START_SH = REPO / "scripts" / "commands" / "start.sh"


def _code_lines() -> list[str]:
    """Non-comment lines of start.sh: a comment naming the supervisor is not a launch."""
    return [
        line for line in START_SH.read_text(encoding="utf-8").splitlines()
        if not line.lstrip().startswith("#")
    ]


def test_start_sh_parses():
    result = subprocess.run(["bash", "-n", str(START_SH)], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


def test_start_sh_starts_no_supervisor():
    launches = [line for line in _code_lines() if "vnx_supervisor_simple.sh" in line]
    assert launches == [], f"start.sh still references the supervisor: {launches}"
    assert not any("supervisor.log" in line for line in _code_lines())


def test_start_sh_binds_no_popup_key():
    lines = _code_lines()
    binds = [line for line in lines if re.search(r"\bbind-key\b|\bdisplay-popup\b", line)]
    assert binds == [], f"start.sh still binds tmux keys: {binds}"
    assert not any("@vnx_popup_cmd" in line or "vnx_popup_resolver" in line for line in lines)
    assert not any("Ctrl+G" in line for line in lines), "status output still advertises the popup key"


def test_start_sh_starts_no_supervisor_fallback_daemons():
    """The fallback branch only ran without the supervisor; it leaves with it."""
    lines = _code_lines()
    for script in ("smart_tap_json_translator.sh", "dispatcher_minimal.sh",
                   "generate_valid_dashboard.sh", "unified_state_manager.py"):
        assert not any("nohup" in line and script in line for line in lines), script


def test_start_sh_keeps_t0_start_and_compact_window():
    text = START_SH.read_text(encoding="utf-8")
    assert 't0_compact_window="$(python3 "$VNX_HOME/scripts/lib/t0_context_budget.py" --compact-window' in text
    assert "t0_compact_window=700000" in text
    assert "--settings '{\\\"autoCompactWindow\\\":$t0_compact_window}'" in text
    assert 'tmux new-session -d -s "$session_name" -n main -c "$terms_dir/T0"' in text
    assert text.count('_vnx_maybe_start_receipt_processor "$scripts_dir" "$log_dir"') == 2
