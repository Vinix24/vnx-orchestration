"""Every actions/upload-artifact step sets retention-days: 30 for profile-a-evidence, at most 7 otherwise."""
from pathlib import Path

import pytest
import yaml

WORKFLOWS = Path(__file__).resolve().parents[1] / ".github" / "workflows"


def _upload_steps():
    found = []
    for path in sorted(WORKFLOWS.glob("*.yml")):
        doc = yaml.safe_load(path.read_text(encoding="utf-8"))
        for job_name, job in (doc.get("jobs") or {}).items():
            for step in job.get("steps") or []:
                if str(step.get("uses", "")).startswith("actions/upload-artifact"):
                    found.append((path.name, job_name, step))
    return found


STEPS = _upload_steps()
IDS = [f"{f}:{j}:{s.get('with', {}).get('name')}" for f, j, s in STEPS]


def test_walk_finds_the_upload_steps():
    assert len(STEPS) >= 14


@pytest.mark.parametrize("wf,job,step", STEPS, ids=IDS)
def test_retention_days(wf, job, step):
    days = (step.get("with") or {}).get("retention-days")
    assert isinstance(days, int) and not isinstance(days, bool), "retention-days missing or not an integer"
    assert 1 <= days <= 90
    if (step["with"].get("name")) == "profile-a-evidence":
        assert days == 30
    else:
        assert days <= 7
