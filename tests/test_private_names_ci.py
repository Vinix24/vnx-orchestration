"""PN-3b: the private-name guard in the commit-msg hook, in vnx-ci.yml and in the trusted fork job.

Only invented names appear here; the temporary list lives in tmp_path.
"""
import os
import re
import subprocess
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[1]
TARGET = REPO / ".github/workflows/private-names-target.yml"
CI = REPO / ".github/workflows/vnx-ci.yml"
INVENTED = "zorblax-quuxington"


def _on(doc):  # PyYAML reads the key `on` as True
    return doc.get("on", doc.get(True))


def _steps(doc, job):
    return doc["jobs"][job]["steps"]


# --- the hook, a real git commit through the installed commit-msg --------------------------------

@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    for args in (["init", "-q"], ["config", "user.email", "t@t"], ["config", "user.name", "t"]):
        subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)
    (root / ".git/hooks/commit-msg").symlink_to(REPO / "hooks/git/commit-msg")
    names = tmp_path / "names.txt"
    names.write_text(f"# invented\n{INVENTED}\n", encoding="utf-8")
    return root, {**os.environ, "VNX_PRIVATE_NAMES_FILE": str(names)}


def _commit(root, env, message, files):
    for rel, text in files.items():
        (root / rel).write_text(text, encoding="utf-8")
    subprocess.run(["git", "-C", str(root), "add", "-A"], check=True, capture_output=True)
    return subprocess.run(["git", "-C", str(root), "commit", "-q", "-m", message],
                          env=env, capture_output=True, text=True)


def test_hook_blocks_a_name_in_the_message(repo):
    root, env = repo
    res = _commit(root, env, f"feat: about {INVENTED}\n\nDispatch-ID: x", {"a.txt": "clean\n"})
    assert res.returncode != 0
    assert "private-name guard blocked" in res.stderr and INVENTED not in res.stderr + res.stdout


def test_hook_blocks_a_name_in_a_staged_file(repo):
    root, env = repo
    res = _commit(root, env, "feat: clean\n\nDispatch-ID: x", {"a.txt": f"owner {INVENTED}\n"})
    assert res.returncode != 0
    assert "a.txt:1: private name #2" in res.stderr + res.stdout and INVENTED not in res.stderr + res.stdout


def test_hook_passes_a_clean_commit(repo):
    root, env = repo
    res = _commit(root, env, "feat: clean\n\nDispatch-ID: x", {"a.txt": "clean\n"})
    assert res.returncode == 0, res.stderr


def test_hook_only_warns_on_a_missing_list_even_in_ci(repo, tmp_path):
    root, env = repo
    env = {**env, "CI": "true", "VNX_PRIVATE_NAMES_FILE": str(tmp_path / "absent.txt")}
    env.pop("VNX_PRIVATE_NAMES_FORK_PR", None)
    res = _commit(root, env, "feat: clean\n\nDispatch-ID: x", {"a.txt": "clean\n"})
    assert res.returncode == 0, res.stderr
    assert "private names list missing" in res.stderr


# --- private-names-target.yml ---------------------------------------------------------------------

@pytest.fixture(scope="module")
def target():
    return yaml.safe_load(TARGET.read_text(encoding="utf-8"))


def test_target_trigger_and_permissions(target):
    assert set(_on(target)) == {"pull_request_target"}
    assert set(_on(target)["pull_request_target"]["types"]) == {"opened", "synchronize", "reopened", "edited"}
    assert target["permissions"] == {"contents": "read"}
    job = target["jobs"]["private-names-trusted"]
    assert job["permissions"] == {"contents": "read"} and job["name"] == "Private names (trusted)"
    assert list(target["jobs"]) == ["private-names-trusted"]


def test_target_checks_out_only_the_base_sha_without_credentials(target):
    steps = _steps(target, "private-names-trusted")
    checkouts = [s for s in steps if str(s.get("uses", "")).startswith("actions/checkout")]
    assert len(checkouts) == 1
    assert checkouts[0]["with"]["ref"] == "${{ github.event.pull_request.base.sha }}"
    assert checkouts[0]["with"]["persist-credentials"] is False


def test_target_runs_nothing_from_the_head(target):
    steps = _steps(target, "private-names-trusted")
    for s in steps:
        assert "head.ref" not in str(s) and "head.repo" not in str(s)
        assert not re.search(r"\b(npm|pip|make|bash \./|sh \./)\b", s.get("run", ""))
    run = "\n".join(s.get("run", "") for s in steps)
    assert 'python3 scripts/ci/private_names.py --rev "${HEAD_SHA}"' in run
    assert 'git fetch --no-tags --depth=1 origin "refs/pull/${PR_NUMBER}/head"' in run
    assert "git rev-parse FETCH_HEAD" in run and "checkout" not in run and "git switch" not in run


def test_target_run_steps_are_strict_and_expression_free(target):
    for s in _steps(target, "private-names-trusted"):
        if "run" in s:
            assert "${{" not in s["run"]
            assert s["run"].lstrip().startswith("set -euo pipefail")


def test_target_posts_no_comment_and_prints_no_annotation(target):
    text = TARGET.read_text(encoding="utf-8")
    assert not re.search(r"gh pr comment|issues/|pulls/.*comments|github-script|::error|::warning", text)
    assert "pull-requests: write" not in text and "issues: write" not in text


# --- the vnx-ci.yml step ----------------------------------------------------------------------------

def test_ci_private_names_step_takes_secret_and_texts_only_through_env():
    ci = yaml.safe_load(CI.read_text(encoding="utf-8"))
    steps = _steps(ci, "lint-patterns")
    names = [s.get("name") for s in steps]
    assert names.index("Private names") == names.index("Run lint gate") + 1
    step = steps[names.index("Private names")]
    assert "${{" not in step["run"] and step["run"].lstrip().startswith("set -euo pipefail")
    env = step["env"]
    assert env["VNX_PRIVATE_NAMES"] == "${{ secrets.VNX_PRIVATE_NAMES }}"
    assert "--text-only --stdin" in step["run"] and "scripts/ci/private_names.py" in step["run"]
    assert "secrets." not in step["run"] and "RUNNER_TEMP" in step["run"]


# --- PR title and body never enter a step environment (GitHub prints `env:` in the step log) -------

_PR_TEXT_EXPR = re.compile(r"\$\{\{[^}]*pull_request\.(title|body)[^}]*\}\}")


def _all_steps(doc):
    return [s for job in doc["jobs"].values() for s in job["steps"]]


@pytest.mark.parametrize("path", [CI, TARGET])
def test_no_step_env_carries_the_pr_title_or_body(path):
    doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    for s in _all_steps(doc):
        for key, value in (s.get("env") or {}).items():
            assert not _PR_TEXT_EXPR.search(str(value)), f"{s.get('name')}: env {key}"
    for s in _all_steps(doc):
        if s.get("name") in ("Private names", "Scan head as data"):
            assert "PR_TITLE" not in str(s) and "PR_BODY" not in str(s)
            assert "set -x" not in s["run"] and "xtrace" not in s["run"]


@pytest.mark.parametrize("path,step_name", [(CI, "Private names"), (TARGET, "Scan head as data")])
def test_text_scan_reads_the_event_file(path, step_name):
    doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    step = next(s for s in _all_steps(doc) if s.get("name") == step_name)
    run = step["run"]
    assert "GITHUB_EVENT_PATH" in run and "--text-only --stdin" in run
    assert "${{" not in run
