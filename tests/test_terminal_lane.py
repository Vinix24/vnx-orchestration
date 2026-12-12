"""The terminal transport rule (T-G1): workers have no selector, T0 opts in on one value.

Replaces the shell contract test of the removed ``deliver_dispatch_to_terminal``.
"""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts" / "lib"))

from terminal_lane import is_headless_terminal


@pytest.mark.parametrize("terminal", ["T1", "T2", "T3"])
@pytest.mark.parametrize("value", [None, "", "tmux", "subprocess"])
def test_worker_is_headless_whatever_the_selector_says(monkeypatch, terminal, value):
    monkeypatch.delenv(f"VNX_ADAPTER_{terminal}", raising=False)
    if value is not None:
        monkeypatch.setenv(f"VNX_ADAPTER_{terminal}", value)
    assert is_headless_terminal(terminal) is True


@pytest.mark.parametrize("value,headless", [
    (None, False), ("", False), ("tmux", False), ("subproces", False), ("subprocess", True),
])
def test_t0_is_headless_only_on_the_exact_value(monkeypatch, value, headless):
    monkeypatch.delenv("VNX_ADAPTER_T0", raising=False)
    if value is not None:
        monkeypatch.setenv("VNX_ADAPTER_T0", value)
    assert is_headless_terminal("T0") is headless
