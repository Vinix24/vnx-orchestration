"""The impact shadow in CI (ADR-074 besluit 15): the workflow wiring and the scripts that must never fail.

The step tests read ``.github/workflows/vnx-ci.yml``, the job tests ``.github/workflows/impact-shadow.yml``. The behaviour tests run the real shell scripts
on a small git repo in ``tmp_path``, with ``impact_select.py`` and ``impact_shadow.py`` replaced by stubs
where a crash is the case under test.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

import ci_workflow_shape as shape

REPO = Path(__file__).resolve().parents[1]
CI_DIR = REPO / "scripts" / "ci"
WORKFLOW = REPO / ".github" / "workflows" / "vnx-ci.yml"
SHADOW_WORKFLOW = REPO / ".github" / "workflows" / "impact-shadow.yml"
JOB_NAME = "Impact shadow (runs only S, never required)"
SCRIPTS = ("impact_shadow_inputs.sh", "impact_shadow_step.sh", "impact_shadow_job.sh")
STEP = "Impact shadow record (never fails the job)"
COMPLETENESS = "Check the xdist completeness (required)"
EVIDENCE_UPLOAD = "Upload Profile A evidence (JUnit XML + manifest + completeness verdict)"
LIGHT = "steps.prelude.outputs.profile != 'light'"
# The single-job suite steps C3 replaced by the shards and the aggregator's mode steps.
C3_REWRITTEN = {"Run Profile A (scope-appropriate suite)", "Profile A serial phase (serial list, xdist off)",
                "Profile A parallel phase (the rest, under pytest-xdist)", COMPLETENESS}


@pytest.fixture(scope="module")
def jobs() -> dict:
    return yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]


@pytest.fixture(scope="module")
def shadow_jobs() -> dict:
    return yaml.safe_load(SHADOW_WORKFLOW.read_text(encoding="utf-8"))["jobs"]


def names(job: dict) -> list:
    return [s.get("name") for s in job["steps"]]


def step_named(job: dict, name: str) -> dict:
    return next(s for s in job["steps"] if s.get("name") == name)


def profile_a_steps() -> list:
    """Every step of Profile A, whichever shape the workflow has (tests/ci_workflow_shape.py)."""
    return [entry.step for entry in shape.profile_a(WORKFLOW).steps]


def test_step_sits_after_every_mode_step_and_before_the_evidence_upload(jobs):
    """Since C3 the step is in the aggregator, after the completeness and the serial sweep (the two that write evidence)."""
    a = shape.profile_a(WORKFLOW)
    order, ids = [s.get("name") for s in a.required_job.steps], [s.get("id") for s in a.required_job.steps]
    assert a.job_running(STEP) is a.required_job
    assert order.index(STEP) == max(ids.index("completeness"), ids.index("serial-sweep")) + 1
    assert order.index(STEP) < order.index(EVIDENCE_UPLOAD)


def test_step_cannot_turn_the_job_red(jobs):
    step = shape.profile_a(WORKFLOW).step(STEP).step
    assert step["continue-on-error"] is True
    assert step["timeout-minutes"] == 4
    assert LIGHT in step["if"] and "always()" in step["if"]
    assert "impact_shadow_step.sh" in step["run"]
    assert {"VNX_HOME", "VNX_DATA_DIR", "PROFILE_A_EVIDENCE"} <= set(step["env"])


def test_step_upload_is_non_fatal(jobs):
    uploads = [s for s in profile_a_steps() if (s.get("with") or {}).get("name") == "impact-shadow"]
    assert len(uploads) == 1
    upload = uploads[0]
    assert upload["continue-on-error"] is True and upload["timeout-minutes"] == 4
    assert LIGHT in upload["if"] and "always()" in upload["if"]
    assert upload["with"]["if-no-files-found"] == "warn" and upload["with"]["overwrite"] is True


def test_shadow_job_cannot_turn_a_check_red(shadow_jobs):
    assert list(shadow_jobs) == ["impact-shadow"]
    job = shadow_jobs["impact-shadow"]
    assert job["name"] == JOB_NAME
    assert job["runs-on"] == "ubuntu-24.04"
    assert job["continue-on-error"] is True
    assert job["timeout-minutes"] == 38
    assert job["permissions"] == {"contents": "read", "actions": "read"}
    assert "needs" not in job


def test_shadow_workflow_runs_on_pull_requests_only_and_never_cancels():
    """A cancelled shadow run would leave its VNX CI run without a pair, so no concurrency group either."""
    document = yaml.safe_load(SHADOW_WORKFLOW.read_text(encoding="utf-8"))
    assert document["name"] == "Impact shadow"
    assert set(document[True]) == {"pull_request"}  # PyYAML reads the key `on` as True
    assert "concurrency" not in document and "concurrency" not in document["jobs"]["impact-shadow"]


def test_vnx_ci_no_longer_has_the_shadow_job_nor_a_job_that_needs_it(jobs):
    assert "impact-shadow" not in jobs
    for other, body in jobs.items():
        needs = body.get("needs") or []
        assert "impact-shadow" not in ([needs] if isinstance(needs, str) else needs), other


def test_shadow_job_name_appears_once_across_both_workflows_and_in_no_required_list():
    assert WORKFLOW.read_text(encoding="utf-8").count(JOB_NAME) == 0
    assert SHADOW_WORKFLOW.read_text(encoding="utf-8").count(JOB_NAME) == 1
    protection = (REPO / "scripts" / "forge" / "branch_protection.yaml").read_text(encoding="utf-8")
    assert JOB_NAME not in protection and "impact-shadow" not in protection and "Impact shadow" not in protection


def test_shadow_step_in_profile_a_has_no_event_condition(jobs):
    step = shape.profile_a(WORKFLOW).step(STEP).step
    assert "github.event_name" not in step["if"]
    upload = [s for s in profile_a_steps() if (s.get("with") or {}).get("name") == "impact-shadow"][0]
    assert "github.event_name" not in upload["if"]


def test_shadow_job_steps(shadow_jobs):
    job = shadow_jobs["impact-shadow"]
    assert job["steps"][0]["with"]["fetch-depth"] == 0
    assert job["steps"][1]["uses"] == "./.github/actions/profile-a-prelude"
    run = [s for s in job["steps"] if "impact_shadow_job.sh" in s.get("run", "")]
    assert len(run) == 1 and LIGHT in run[0]["if"] and run[0]["continue-on-error"] is True
    uploads = [s for s in job["steps"] if (s.get("with") or {}).get("name") == "impact-shadow-job"]
    assert len(uploads) == 1 and uploads[0]["continue-on-error"] is True
    assert uploads[0]["with"]["if-no-files-found"] == "warn"


def assert_profile_a_steps_kept(repo: Path, workflow: Path) -> None:
    """Compare with the main this branch started from, not with the main of the moment (OI-3879)."""
    def read(*args: str):
        return subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True)

    base = read("merge-base", "HEAD", "origin/main")
    if base.returncode != 0:
        pytest.skip("origin/main or its merge base is not available")
    shown = read("show", f"{base.stdout.strip()}:.github/workflows/vnx-ci.yml")
    assert shown.returncode == 0, shown.stderr
    before = [entry.step for entry in shape.profile_a(yaml.safe_load(shown.stdout)).steps]
    now = {entry.step.get("name"): entry.step for entry in shape.profile_a(workflow).steps}
    for old in [s for s in before if s.get("name") not in C3_REWRITTEN]:
        name = old.get("name")
        assert name in now, f"Profile A step removed by this branch: {name!r}"
        assert now[name].get("if") == old.get("if"), name
        assert now[name].get("continue-on-error") == old.get("continue-on-error"), name


def test_other_profile_a_steps_keep_their_conditions():
    """The shadow adds two steps and changes no `if` or `continue-on-error` of the others (C3 rewrote the suite steps)."""
    assert_profile_a_steps_kept(REPO, WORKFLOW)


# --- behaviour on a small git repo -------------------------------------------------------------

def git(cwd: Path, *args: str) -> str:
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
    return subprocess.run(["git", *args], cwd=cwd, env=env, check=True, capture_output=True, text=True).stdout.strip()


def commit(repo: Path, name: str, text: str = "x") -> str:
    (repo / name).parent.mkdir(parents=True, exist_ok=True)
    (repo / name).write_text(text, encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", f"add {name}")
    return git(repo, "rev-parse", "HEAD")


@pytest.fixture()
def repo(tmp_path) -> Path:
    path = tmp_path / "repo"
    path.mkdir()
    git(path, "init", "-q", "-b", "main")
    commit(path, "README.md", "root")
    return path


@pytest.fixture()
def tree(tmp_path) -> Path:
    """A copy of the shadow scripts with a stub selector that echoes the paths it was given."""
    ci = tmp_path / "scripts" / "ci"
    ci.mkdir(parents=True)
    for name in SCRIPTS:
        shutil.copy(CI_DIR / name, ci / name)
    (ci / "impact_select.py").write_text(
        "import json, sys\npaths = open(sys.argv[sys.argv.index('--paths-file') + 1]).read().split()\nprint(json.dumps({'paths': paths}))\n",
        encoding="utf-8")
    (ci / "impact_shadow.py").write_text("import sys\nsys.stderr.write('boom\\n')\nsys.exit(3)\n", encoding="utf-8")
    return ci


def run(script: Path, cwd: Path, *args: str, **env: str):
    clean = {k: v for k, v in os.environ.items() if not k.startswith("GITHUB_")}
    return subprocess.run(["bash", str(script), *args], cwd=cwd, env={**clean, **env}, capture_output=True, text=True)


def test_inputs_on_pull_request_use_the_merge_base_and_the_diff_of_the_pr(tree, repo, tmp_path):
    git(repo, "checkout", "-q", "-b", "feature")
    commit(repo, "a.txt")
    commit(repo, "b/c.txt")
    git(repo, "checkout", "-q", "main")
    base = commit(repo, "main-only.txt")  # main moved on after the branch point
    git(repo, "update-ref", "refs/remotes/origin/main", base)
    git(repo, "checkout", "-q", "feature")
    git(repo, "merge", "-q", "--no-ff", "-m", "merge", "main")
    out = tmp_path / "out"
    done = run(tree / "impact_shadow_inputs.sh", repo, str(out), GITHUB_EVENT_NAME="pull_request", GITHUB_BASE_REF="main")
    assert done.returncode == 0, done.stderr
    assert (out / "base").read_text().strip() == git(repo, "merge-base", "origin/main", "HEAD") == base
    assert (out / "candidate").read_text().strip() == git(repo, "rev-parse", "HEAD")
    assert sorted((out / "paths.txt").read_text().split()) == ["a.txt", "b/c.txt"]  # the PR, not what main added
    assert '"paths"' in (out / "selection.json").read_text()


def test_inputs_on_push_use_the_parent_commit(tree, repo, tmp_path):
    parent = git(repo, "rev-parse", "HEAD")
    head = commit(repo, "scripts/lib/x.py")
    out = tmp_path / "out"
    done = run(tree / "impact_shadow_inputs.sh", repo, str(out), GITHUB_EVENT_NAME="push")
    assert done.returncode == 0
    assert (out / "base").read_text().strip() == parent
    assert (out / "candidate").read_text().strip() == head
    assert (out / "paths.txt").read_text().split() == ["scripts/lib/x.py"]


def test_inputs_without_a_resolvable_base_give_an_empty_base_and_paths(tree, repo, tmp_path):
    commit(repo, "a.txt")
    out = tmp_path / "out"
    done = run(tree / "impact_shadow_inputs.sh", repo, str(out), GITHUB_EVENT_NAME="pull_request", GITHUB_BASE_REF="no-such-branch")
    assert done.returncode == 0
    assert (out / "base").read_text().strip() == ""
    assert (out / "paths.txt").read_text() == ""


def test_inputs_on_a_push_of_a_first_commit_have_no_base(tree, tmp_path):
    first = tmp_path / "first"
    first.mkdir()
    git(first, "init", "-q", "-b", "main")
    commit(first, "a.txt")
    out = tmp_path / "out"
    assert run(tree / "impact_shadow_inputs.sh", first, str(out), GITHUB_EVENT_NAME="push").returncode == 0
    assert (out / "base").read_text().strip() == ""
    assert (out / "paths.txt").read_text() == ""


@pytest.mark.parametrize("body", ["import sys\nsys.exit(7)\n", "pass\n", "import sys\nsys.stderr.write('bad graph\\n')\nsys.exit(1)\n"])
def test_inputs_remove_the_selection_when_the_selector_crashes_or_prints_nothing(tree, repo, tmp_path, body):
    (tree / "impact_select.py").write_text(body, encoding="utf-8")
    commit(repo, "a.txt")
    out = tmp_path / "out"
    done = run(tree / "impact_shadow_inputs.sh", repo, str(out), GITHUB_EVENT_NAME="push")
    assert done.returncode == 0
    assert not (out / "selection.json").exists()
    assert (out / "selection-error.txt").read_text().startswith("selector exit ")


def test_inputs_exit_zero_without_an_argument(tree, repo):
    assert run(tree / "impact_shadow_inputs.sh", repo).returncode == 0


def test_step_writes_no_record_and_exits_zero_when_the_selector_crashes(tree, repo, tmp_path):
    (tree / "impact_select.py").write_text("import sys\nsys.exit(2)\n", encoding="utf-8")
    commit(repo, "a.txt")
    summary = tmp_path / "summary.md"
    done = run(tree / "impact_shadow_step.sh", repo, str(tmp_path / "ev"), str(tmp_path / "out"), GITHUB_EVENT_NAME="push", GITHUB_STEP_SUMMARY=str(summary))
    assert done.returncode == 0
    assert summary.read_text().startswith("impact shadow: no record (selector exit 2")
    assert not (tmp_path / "out" / "record.json").exists()


def test_step_writes_no_record_and_exits_zero_when_impact_shadow_crashes(tree, repo, tmp_path):
    commit(repo, "a.txt")
    summary = tmp_path / "summary.md"
    done = run(tree / "impact_shadow_step.sh", repo, str(tmp_path / "ev"), str(tmp_path / "out"), GITHUB_EVENT_NAME="push", GITHUB_STEP_SUMMARY=str(summary))
    assert done.returncode == 0
    assert summary.read_text().strip() == "impact shadow: no record (impact_shadow.py exit 3: boom)"


def test_step_exits_zero_without_arguments(tree, repo):
    done = run(tree / "impact_shadow_step.sh", repo)
    assert done.returncode == 0 and "no record" in done.stdout


def test_job_exits_zero_and_says_so_when_the_record_cannot_be_written(tree, repo, tmp_path):
    """The stub shadow crashes on `job` and on `plan`: the job still exits 0 and names the failure."""
    commit(repo, "a.txt")
    summary = tmp_path / "summary.md"
    done = run(tree / "impact_shadow_job.sh", repo, str(tmp_path / "out"), GITHUB_EVENT_NAME="push", GITHUB_STEP_SUMMARY=str(summary))
    assert done.returncode == 0
    assert summary.read_text().startswith("impact shadow job: no record (impact_shadow.py job:")


@pytest.fixture()
def sharded_tree(tree) -> Path:
    """The shadow scripts plus the real shard_view (scripts/lib), with import-safe stubs that show the evidence read."""
    lib = tree.parent / "lib"
    lib.mkdir()
    for name in ("impact_backtest.py", "impact_ledger.py"):
        shutil.copy(REPO / "scripts" / "lib" / name, lib / name)
    (tree / "impact_select.py").write_text(
        "import json, sys\nif __name__ == '__main__':\n"
        "    print(json.dumps({'paths': open(sys.argv[sys.argv.index('--paths-file') + 1]).read().split()}))\n", encoding="utf-8")
    (tree / "impact_shadow.py").write_text(  # the real module on import, a listing of --evidence as a script
        f"import importlib.util, pathlib, sys\nspec = importlib.util.spec_from_file_location('real', {str(CI_DIR / 'impact_shadow.py')!r})\n"
        "real = importlib.util.module_from_spec(spec)\nspec.loader.exec_module(real)\nname = __name__\nglobals().update(vars(real))\n"
        "if name == '__main__':\n"
        "    print('read', *sorted(p.name for p in pathlib.Path(sys.argv[sys.argv.index('--evidence') + 1]).iterdir()))\n",
        encoding="utf-8")
    return tree


def test_step_reads_the_shard_layout_flat(sharded_tree, repo, tmp_path):
    from test_impact_backtest import RED_OUTSIDE_S, shards
    commit(repo, "a.txt")
    shards(tmp_path / "ev", RED_OUTSIDE_S, ("1", "1"))
    summary = tmp_path / "summary.md"
    done = run(sharded_tree / "impact_shadow_step.sh", repo, str(tmp_path / "ev"), str(tmp_path / "out"),
               GITHUB_EVENT_NAME="push", GITHUB_STEP_SUMMARY=str(summary), RUNNER_TEMP=str(tmp_path))
    assert done.returncode == 0, done.stderr
    assert summary.read_text().split() == ["read", "junit-serial.xml", "junit-shard-1.xml", "junit-shard-2.xml",
                                           "manifest-serial.json", "manifest-shard-1.json", "manifest-shard-2.json"]


def test_step_writes_no_record_when_the_shard_evidence_is_incomplete(sharded_tree, repo, tmp_path):
    from test_impact_backtest import RED_OUTSIDE_S, shards
    commit(repo, "a.txt")
    shards(tmp_path / "ev", RED_OUTSIDE_S, ("1", "1"))
    (tmp_path / "ev" / "shard-2" / "manifest-shard.json").unlink()
    summary = tmp_path / "summary.md"
    done = run(sharded_tree / "impact_shadow_step.sh", repo, str(tmp_path / "ev"), str(tmp_path / "out"),
               GITHUB_EVENT_NAME="push", GITHUB_STEP_SUMMARY=str(summary), RUNNER_TEMP=str(tmp_path))
    assert done.returncode == 0
    assert summary.read_text().strip() == "impact shadow: no record (shard evidence: ValueError: shard-2: no manifest-shard.json)"


def _workflow_with(*steps: str) -> str:
    job = {"name": shape.REQUIRED_CHECK_NAME, "steps": [{"name": name, "run": "true"} for name in steps]}
    return yaml.safe_dump({"jobs": {"profile-a": job}})


def _branch_behind_main(repo: Path, on_branch: str) -> Path:
    """A branch with *on_branch* as its workflow; origin/main is one commit further, with an added step."""
    name = ".github/workflows/vnx-ci.yml"
    commit(repo, name, _workflow_with("a", "b"))
    git(repo, "checkout", "-q", "-b", "feature")
    git(repo, "checkout", "-q", "main")
    git(repo, "update-ref", "refs/remotes/origin/main", commit(repo, name, _workflow_with("a", "b", "c")))
    git(repo, "checkout", "-q", "feature")
    commit(repo, name, on_branch)
    return repo / name


def test_a_step_main_added_after_the_branch_point_is_no_finding(repo):
    assert_profile_a_steps_kept(repo, _branch_behind_main(repo, _workflow_with("a", "b") + "# branch\n"))


def test_a_step_the_branch_removes_is_named(repo):
    workflow = _branch_behind_main(repo, _workflow_with("a"))
    with pytest.raises(AssertionError, match="step removed by this branch: 'b'"):
        assert_profile_a_steps_kept(repo, workflow)
