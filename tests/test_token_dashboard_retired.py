"""O1 (opruimronde-voor-2-0, dispatch dlv-d2a2d8b97910): the Next.js token
dashboard and its CI lint job are gone, and nothing still requires the job."""

from __future__ import annotations

from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parents[1]
WORKFLOW = REPO / ".github" / "workflows" / "vnx-ci.yml"
BRANCH_PROTECTION = REPO / "scripts" / "forge" / "branch_protection.yaml"
LINT_JOB = "dashboard-lint"
LINT_CONTEXT = "Dashboard TS Lint (fixture-gate + typecheck)"


def _jobs() -> dict:
    data = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    jobs = data.get("jobs")
    assert isinstance(jobs, dict) and jobs, "vnx-ci.yml has no jobs mapping"
    return jobs


def test_token_dashboard_subtree_is_absent():
    assert not (REPO / "dashboard" / "token-dashboard").exists()


def test_ci_has_no_dashboard_lint_job():
    assert LINT_JOB not in _jobs()


def test_no_job_needs_dashboard_lint():
    for name, job in _jobs().items():
        needs = job.get("needs") or []
        needs = [needs] if isinstance(needs, str) else needs
        assert LINT_JOB not in needs, f"job {name} still needs {LINT_JOB}"


def test_branch_protection_does_not_require_dashboard_lint():
    data = yaml.safe_load(BRANCH_PROTECTION.read_text(encoding="utf-8"))
    contexts = [c["context"] for c in data["required_status_checks"]["checks"]]
    assert contexts, "branch_protection.yaml lists no required checks"
    assert LINT_CONTEXT not in contexts
