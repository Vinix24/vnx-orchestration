"""Pytest plugin of the test-stability runs: shuffle the order, record the outcomes.

``--shuffle-seed N`` sorts the items by a hash of seed and node id, the same in every xdist worker.
``--outcome-file PATH`` writes what was collected and how each node ended. Both are off by default.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest


def pytest_addoption(parser) -> None:
    parser.addoption("--shuffle-seed", default=None, help="Sort the tests by a hash of this seed.")
    parser.addoption("--outcome-file", default=None, help="Write collected ids and outcomes (JSON).")


@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(config, items) -> None:
    seed = config.getoption("shuffle_seed")
    if seed is not None:
        ranked = sorted((hashlib.sha256(f"{seed}:{i.nodeid}".encode()).hexdigest(), i.nodeid, n) for n, i in enumerate(items))
        items[:] = [items[n] for _, _, n in ranked]


class _Recorder:
    def __init__(self, path: Path) -> None:
        self.path, self.collected, self.outcomes = path, set(), {}

    def pytest_collection_finish(self, session) -> None:
        self.collected.update(item.nodeid for item in session.items)

    @pytest.hookimpl(optionalhook=True)
    def pytest_xdist_node_collection_finished(self, node, ids) -> None:
        self.collected.update(ids)

    def pytest_collectreport(self, report) -> None:
        if report.failed:
            self.outcomes[report.nodeid] = "failed"

    def pytest_runtest_logreport(self, report) -> None:
        # A failure in any phase stays; "passed" only comes from the call phase.
        if report.failed:
            self.outcomes[report.nodeid] = "failed"
        elif report.skipped:
            self.outcomes.setdefault(report.nodeid, "skipped")
        elif report.when == "call":
            self.outcomes.setdefault(report.nodeid, "passed")

    @pytest.hookimpl(trylast=True)
    def pytest_sessionfinish(self, session, exitstatus) -> None:
        record = {"exitstatus": int(exitstatus), "collected": sorted(self.collected), "outcomes": self.outcomes}
        self.path.write_text(json.dumps(record), encoding="utf-8")  # vnx-atomic-write: scratch file, read after exit


def pytest_configure(config) -> None:
    path = config.getoption("outcome_file")
    if path and not hasattr(config, "workerinput"):
        config.pluginmanager.register(_Recorder(Path(path)), "vnx-outcome-recorder")
