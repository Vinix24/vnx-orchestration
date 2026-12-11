"""Regression: test_dashboard_feature's attention class must not leave scripts/ off sys.path.

On 889782a6 (PR #3045) test_dashboard_feature.py followed by a test that
imports a scripts/ module lazily failed with ModuleNotFoundError, because
TestComputeTerminalAttention.setUpClass removed scripts/ and never restored it.
The original partner (test_heartbeat_subprocess_cleanup.py) went with the ACK
monitor in P14; test_sec_hardening_20260530.py imports verify_claims and
contract_parser lazily inside its tests in the same way.
"""

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def test_dashboard_then_heartbeat_pair_passes():
    proc = subprocess.run(
        [
            sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider",
            "tests/test_dashboard_feature.py",
            "tests/test_sec_hardening_20260530.py",
        ],
        cwd=ROOT, capture_output=True, text=True, timeout=300,
    )
    assert proc.returncode == 0, proc.stdout[-2000:] + proc.stderr[-1000:]
