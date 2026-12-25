"""OI-3567: a file stamped by the coarse clock right after the start is not older."""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts" / "lib"))
from governance_emit import time_predates_attempt  # noqa: E402

START = 1_800_000_000.0


@pytest.mark.parametrize(
    ("mtime", "older"),
    [(START - 0.005, False), (START, False), (START - 1.0, True), (None, False)],
    ids=["5ms-before", "at-start", "1s-before", "no-time-read"],
)
def test_time_predates_attempt(mtime, older):
    assert time_predates_attempt(mtime, START) is older
