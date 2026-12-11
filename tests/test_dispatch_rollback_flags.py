"""The legacy entry point stays (ADR-106 Decision point 4).

ADR-106 retired the rollback keys that selected this route, but the ``__main__`` entry of
``scripts/lib/subprocess_dispatch.py`` and ``_pool_heartbeat_loop`` keep callers outside
the rollback (the benchmark lane adapter, the shipped T0 template). These tests pin that
the entry point still starts and that the heartbeat loop is still there.
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
LIB = ROOT / "scripts" / "lib"


def _lib_path() -> None:
    if str(LIB) not in sys.path:
        sys.path.insert(0, str(LIB))


@pytest.mark.parametrize("entry", [["-m", "scripts.lib.subprocess_dispatch"],
                                   [str(LIB / "subprocess_dispatch.py")]],
                         ids=["module", "path"])
def test_legacy_entrypoint_still_runs(entry):
    """The entry point the rollback route names still starts and prints its usage.

    PYTHONPATH is dropped: the pool route starts the module with no path help
    (``-m`` does not put the script's directory on ``sys.path``), so a builder's or
    CI's PYTHONPATH must not be able to hide a broken import here.
    """
    env = dict(os.environ)
    env.pop("PYTHONPATH", None)
    result = subprocess.run([sys.executable, *entry, "--help"], cwd=str(ROOT),
                            capture_output=True, text=True, timeout=120, env=env)

    assert result.returncode == 0, result.stderr
    assert "Deliver dispatch via SubprocessAdapter" in result.stdout


def test_pool_heartbeat_loop_stays_for_the_rollback_route():
    """The legacy lease renewal belongs to the legacy route and stays with it."""
    _lib_path()
    import subprocess_dispatch

    assert callable(subprocess_dispatch._pool_heartbeat_loop)
