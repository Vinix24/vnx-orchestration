"""The early round's pytest plugin (ADR-122): end the run at the first failed test.

``--maxfail=1`` alone does not stop the other workers under ``--dist loadfile``: each finishes the file it runs and the next one in its queue.
Such a run also ends with exit 2 instead of 1.
"""
import os

import pytest


@pytest.hookimpl(trylast=True)  # after the JUnit writer has booked the failure
def pytest_runtest_logreport(report):
    if report.failed and "PYTEST_XDIST_WORKER" not in os.environ:
        pytest.exit("early round: first failure", returncode=1)
