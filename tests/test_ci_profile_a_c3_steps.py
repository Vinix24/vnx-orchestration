"""The shell of two C3 workflow steps, run as GitHub runs it (``bash -eo pipefail``), read out of vnx-ci.yml itself.

``Profile A aggregate decision`` must put a mode in ``$GITHUB_OUTPUT`` only on a green decision; ``Select the
duration source`` must leave a file the shard plan accepts, or fail; ``Choose the duration source`` never fails.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

import ci_workflow_shape as shape

REPO = Path(__file__).resolve().parents[1]
WORKFLOW = REPO / ".github" / "workflows" / "vnx-ci.yml"
SHARDS = [f"profile-a-shard-{k}" for k in range(1, 5)]
sys.path.insert(0, str(REPO / "scripts" / "ci"))
import profile_a_shard  # noqa: E402  (a sibling script, not a package)
import test_shard_plan as tsp  # noqa: E402


def _run_block(step_name: str, role: str) -> str:
    return shape.profile_a(WORKFLOW).steps_named(step_name, role)[0].step["run"]


def _bash(script: str, tmp_path: Path, env: dict) -> subprocess.CompletedProcess:
    base = {k: v for k, v in os.environ.items() if not k.startswith(("GITHUB_", "RUNNER_"))}
    base.update(GITHUB_WORKSPACE=str(REPO), RUNNER_TEMP=str(tmp_path), GITHUB_OUTPUT=str(tmp_path / "output"),
                GITHUB_STEP_SUMMARY=str(tmp_path / "summary"))
    return subprocess.run(["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", script],
                          env={**base, **env}, capture_output=True, text=True, timeout=60)


def _decide(tmp_path, needs, xdist_off="false", profile="heavy", evidence=()):
    root = tmp_path / "evidence"
    for k in evidence:
        (root / f"shard-{k}").mkdir(parents=True)
        (root / f"shard-{k}" / "junit-shard.xml").write_text("<testsuites/>", encoding="utf-8")
    env = {"NEEDS_JSON": needs if isinstance(needs, str) else json.dumps(needs), "XDIST_OFF": xdist_off,
           "CI_PROFILE": profile, "PROFILE_A_EVIDENCE": str(root)}
    done = _bash(_run_block("Profile A aggregate decision", shape.ROLE_AGGREGATOR), tmp_path, env)
    output = tmp_path / "output"
    return done.returncode, output.read_text(encoding="utf-8") if output.exists() else ""


def _needs(result="success", profile="heavy", guards="success", **overrides):
    needs = {j: {"result": result, "outputs": {"profile": profile}} for j in SHARDS}
    needs["profile-a-guards"] = {"result": guards, "outputs": {}}
    needs.update(overrides)
    return needs


@pytest.mark.parametrize("needs, xdist_off, profile, evidence, mode", [
    (_needs(), "false", "heavy", (1, 2, 3, 4), "sharded"),
    (_needs(profile="light"), "false", "light", (), "light"),
    (_needs(result="skipped", profile=""), "true", "heavy", (), "serial"),
], ids=["sharded", "light", "serial"])
def test_a_green_decision_writes_exactly_its_mode(tmp_path, needs, xdist_off, profile, evidence, mode):
    assert _decide(tmp_path, needs, xdist_off, profile, evidence) == (0, f"mode={mode}\n")


@pytest.mark.parametrize("needs, xdist_off, profile, evidence, rc", [
    (_needs(), "false", "heavy", (1, 2, 4), 1),
    (_needs(**{"profile-a-shard-3": {"result": "failure", "outputs": {"profile": "heavy"}}}), "false", "heavy", (1, 2, 3, 4), 1),
    (_needs(result="skipped"), "false", "heavy", (1, 2, 3, 4), 1),
    (_needs(result="cancelled"), "false", "heavy", (1, 2, 3, 4), 1),
    (_needs(guards="failure"), "false", "heavy", (1, 2, 3, 4), 1),
    (_needs(), "true", "heavy", (1, 2, 3, 4), 1),
    (_needs(), "", "heavy", (1, 2, 3, 4), 2),
    (_needs(), "yes", "heavy", (1, 2, 3, 4), 2),
    (_needs(), "false", "", (1, 2, 3, 4), 2),
    ("", "false", "heavy", (1, 2, 3, 4), 2),
    ("{not json", "false", "heavy", (1, 2, 3, 4), 2),
], ids=["shard-without-evidence", "shard-failure", "shards-skipped-while-xdist-on", "shards-cancelled", "guards-failure",
        "shards-ran-while-xdist-off", "flag-empty", "flag-unknown", "profile-missing", "needs-empty", "needs-malformed"])
def test_a_red_or_unreadable_decision_writes_no_mode_and_fails_the_step(tmp_path, needs, xdist_off, profile, evidence, rc):
    assert _decide(tmp_path, needs, xdist_off, profile, evidence) == (rc, "")


FAKE_GH = """#!/usr/bin/env python3
import json, pathlib, sys
mode, log = sys.argv[0] + ".mode", sys.argv[0] + ".log"
with open(log, "a") as fh:
    fh.write(" ".join(sys.argv[1:]) + "\\n")
mode, args = pathlib.Path(mode).read_text().strip(), sys.argv[1:]
if mode == "down":
    sys.exit(1)
if args[:2] == ["api", "repos/o/r/actions/runs/7"]:
    print("2026-11-18T10:00:00Z")
elif mode == "no-list" and "runs?" in args[-1] or mode == "created-only":
    sys.exit(1)
elif args[0] == "api" and "/workflows/" in args[1]:
    print(json.dumps({"workflow_runs": [{"id": 5, "conclusion": "success", "created_at": "2026-11-18T09:00:00Z", "updated_at": "2026-11-18T09:05:00Z"}]}))
elif args[0] == "api":
    print(json.dumps({"artifacts": [{"name": "profile-a-evidence", "expired": False}]}))
elif args[:2] == ["run", "download"] and mode != "no-download":
    dest = pathlib.Path(args[args.index("-D") + 1]) / "shard-1"
    dest.mkdir(parents=True)
    cases = "".join(f'<testcase file="tests/test_{n}.py" time="{t}"/>' for n, t in (("a", 9), ("b", 5), ("c", 1)))
    (dest / "junit-shard.xml").write_text(f"<testsuites>{cases}</testsuites>")
else:
    sys.exit(1)
"""


def _step_run(tmp_path: Path, script: str, mode: str, **extra):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(parents=True)
    (bin_dir / "gh").write_text(FAKE_GH, encoding="utf-8")
    (bin_dir / "gh.mode").write_text(mode, encoding="utf-8")
    (bin_dir / "sleep").write_text("#!/bin/sh\necho \"$@\" >> \"$0.log\"\n", encoding="utf-8")
    for name in ("gh", "sleep"):
        (bin_dir / name).chmod(0o755)
    env = {"PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}", "GITHUB_REPOSITORY": "o/r", "GITHUB_RUN_ID": "7"}
    done = _bash(script, tmp_path, {**env, **extra})
    calls, sleeps = (p.read_text() if p.exists() else "" for p in (bin_dir / "gh.log", bin_dir / "sleep.log"))
    return done, calls, sleeps.split()


def _choose(tmp_path: Path, mode: str):
    job = shape.load_workflow(WORKFLOW)["jobs"]["profile-a-source"]
    [script] = [s["run"] for s in job["steps"] if s.get("id") == "choose"]
    done, calls, sleeps = _step_run(tmp_path, script, mode)
    outputs = dict(line.split("=", 1) for line in (tmp_path / "output").read_text().splitlines())
    return done, outputs, calls.count("api repos/o/r/actions/runs/7 "), sleeps


def _shard(tmp_path: Path, mode: str, run_id: str, reason: str = ""):
    script = _run_block("Select the duration source", shape.ROLE_SHARD)
    return _step_run(tmp_path, script, mode, SOURCE_RUN_ID=run_id, SOURCE_REASON=reason)


def test_a_found_source_gives_its_run_id_at_the_first_try(tmp_path):
    done, outputs, reads, sleeps = _choose(tmp_path, "up")
    assert done.returncode == 0, done.stderr
    assert (outputs, reads, sleeps) == ({"run_id": "5", "reason": ""}, 1, [])


@pytest.mark.parametrize("mode, why", [("down", "created_at of run 7 unreadable"), ("created-only", "gh api")],
                         ids=["created-at-unreadable", "no-source"])
def test_no_source_is_three_tries_ten_seconds_apart_and_a_green_empty_answer(tmp_path, mode, why):
    done, outputs, reads, sleeps = _choose(tmp_path, mode)
    assert done.returncode == 0, done.stderr
    assert (outputs["run_id"], reads, sleeps) == ("", 3, ["10", "10"])
    assert why in outputs["reason"]


def test_four_shards_with_one_run_id_ask_for_no_list_and_make_one_plan(tmp_path):
    files, mine = [f"tests/test_{n}.py" for n in "abcdefgh"], []
    for k in range(1, 5):
        done, calls, _ = _shard(tmp_path / str(k), "no-list", "5")
        assert done.returncode == 0 and "runs" not in calls.replace("run download", ""), done.stderr + calls
        source, xmls, reason = profile_a_shard.read_source(str(tmp_path / str(k) / "shard-source.json"))
        plan = tsp.build_result(files, 4, xmls, source, reason)
        assert plan["source"] == "junit:5"
        mine += [f for f, shard in plan["assignment"].items() if shard == k]
    assert sorted(mine) == files


@pytest.mark.parametrize("mode, run_id", [("no-download", "5"), ("up", "five"), ("up", "None")],
                         ids=["download-fails", "malformed-run-id", "none-as-text"])
def test_a_chosen_run_that_does_not_download_ends_the_shard_red_and_leaves_no_source(tmp_path, mode, run_id):
    done, _, sleeps = _shard(tmp_path, mode, run_id)
    assert (done.returncode, sleeps) == (1, ["10", "10"]), done.stderr
    assert f"::error::the durations of run {run_id} " in done.stdout and "rerun" in done.stdout
    assert not (tmp_path / "shard-source.json").exists()


@pytest.mark.parametrize("reason, told", [("no successful run", "no successful run"), ("", "gave no answer")],
                         ids=["source-job-reason", "source-job-failed"])
def test_an_empty_run_id_is_the_hash_split_with_the_reason_in_all_four_shards(tmp_path, reason, told):
    for k in range(1, 5):
        done, calls, _ = _shard(tmp_path / str(k), "down", "", reason)
        assert (done.returncode, calls) == (0, ""), done.stderr
        source, xmls, why = profile_a_shard.read_source(str(tmp_path / str(k) / "shard-source.json"))
        assert (source, xmls) == ("none", []) and told in why


def test_the_shards_need_the_source_job_and_still_run_when_it_failed():
    jobs = shape.load_workflow(WORKFLOW)["jobs"]
    source = jobs["profile-a-source"]
    assert source["permissions"] == {"contents": "read", "actions": "read"} and "needs" not in source
    assert "profile-a-source" not in jobs["profile-a"]["needs"]
    for job_id in SHARDS:
        assert jobs[job_id]["needs"] == ["profile-a-source"]
        assert jobs[job_id]["if"] == source["if"].replace("${{ ", "${{ !cancelled() && ")
