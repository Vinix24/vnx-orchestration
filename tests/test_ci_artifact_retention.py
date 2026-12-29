"""Every actions/upload-artifact step sets retention-days: 30 for profile-a-evidence, at most 7 otherwise."""
from pathlib import Path

import pytest
import yaml

WORKFLOWS = Path(__file__).resolve().parents[1] / ".github" / "workflows"

# A new upload-artifact step must be added to this mapping, so one without a retention period cannot slip in elsewhere.
EXPECTED_UPLOADS_PER_FILE = {
    "vnx-ci.yml": 10,
    "vnx-ci-serial-truth.yml": 5,
    "impact-shadow.yml": 1,
    "early-round.yml": 1,
    "red-on-base.yml": 1,
    "burn-in-headless.yml": 1,
    "test-stability.yml": 1,
}


def _upload_steps():
    found = []
    for path in sorted(WORKFLOWS.glob("*.yml")) + sorted(WORKFLOWS.glob("*.yaml")):
        doc = yaml.safe_load(path.read_text(encoding="utf-8"))
        for job_name, job in (doc.get("jobs") or {}).items():
            for step in job.get("steps") or []:
                if str(step.get("uses", "")).startswith("actions/upload-artifact"):
                    found.append((path.name, job_name, step))
    return found


STEPS = _upload_steps()
IDS = [f"{f}:{j}:{s.get('with', {}).get('name')}" for f, j, s in STEPS]


def test_walk_finds_the_expected_upload_steps():
    actual = {}
    for wf, _job, _step in STEPS:
        actual[wf] = actual.get(wf, 0) + 1
    assert actual == EXPECTED_UPLOADS_PER_FILE, (
        f"upload steps per file differ from EXPECTED_UPLOADS_PER_FILE: expected {EXPECTED_UPLOADS_PER_FILE}, "
        f"found {actual}; steps found (file:job:name): {IDS}"
    )


@pytest.mark.parametrize("wf,job,step", STEPS, ids=IDS)
def test_retention_days(wf, job, step):
    days = (step.get("with") or {}).get("retention-days")
    assert isinstance(days, int) and not isinstance(days, bool), "retention-days missing or not an integer"
    assert 1 <= days <= 90
    if (step["with"].get("name")) == "profile-a-evidence":
        assert days == 30
    else:
        assert days <= 7
