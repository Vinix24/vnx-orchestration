"""ADR-122: early-round.yml starts only with the switch, always ends green and is never skipped."""
import json, os, re, subprocess, sys
from pathlib import Path
import pytest, yaml
REPO = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(REPO / "scripts"), str(REPO / "scripts" / "lib")]
import closure_verifier, deterministic_gate, pre_merge_gate
def load(name):
    return yaml.safe_load((REPO / ".github" / "workflows" / name).read_text(encoding="utf-8"))
DOC = load("early-round.yml")
JOB = DOC["jobs"]["early-round"]
SWITCH, *STEPS = JOB["steps"]
def test_frame():
    assert list(DOC[True]) == ["pull_request"] and list(DOC["jobs"]) == ["early-round"] and "if" not in JOB
    assert JOB["permissions"] == {"contents": "read", "actions": "read"}
    assert DOC["concurrency"] == {"group": "early-round-${{ github.event.pull_request.number }}", "cancel-in-progress": True}
    for other in map(load, ("vnx-ci.yml", "impact-shadow.yml")):
        assert not any("concurrency" in part for part in (other, *other["jobs"].values()))
    scripts = re.findall(r"scripts/[\w/.-]+\.(?:py|sh)", "".join(s.get("run", "") for s in STEPS))
    assert scripts and all((REPO / s).is_file() for s in scripts)
@pytest.mark.parametrize("value,written", [("1", "on=true\n"), (None, ""), ("", ""), ("0", ""), ("true", ""), ("11", "")])
def test_only_the_value_1_switches_on(tmp_path, value, written):
    env = {"PATH": os.environ["PATH"], "GITHUB_OUTPUT": str(tmp_path / "out"), **({} if value is None else {"SWITCH": value})}
    (tmp_path / "out").touch()
    subprocess.run(["bash", "-e", "-c", SWITCH["run"]], env=env, check=True)
    assert (tmp_path / "out").read_text() == written
def test_no_later_step_can_turn_the_check_red_or_run_without_the_switch():
    assert SWITCH["id"] == "switch" and "if" not in SWITCH
    assert STEPS[0]["if"] == "steps.switch.outcome == 'success' && steps.switch.outputs.on == 'true'"
    seen = {"switch"}
    for step in STEPS:
        assert step["continue-on-error"] is True, step["name"]
        assert "conclusion" not in step["if"]
        followed = re.findall(r"steps\.(\w+)\.outcome", step["if"])
        assert followed and set(followed) <= seen, step["name"]  # only earlier steps, so every chain ends at the switch
        assert step["name"].startswith("Signal: ") or step["timeout-minutes"] > 0
        seen.add(step.get("id", "switch"))
    assert sum(s.get("timeout-minutes", 0) for s in STEPS) < JOB["timeout-minutes"]
def rollup(*conclusions):
    return [{"__typename": "CheckRun", "name": n, "status": "COMPLETED", "conclusion": c} for n, c in zip(("Profile A guards", JOB["name"]), conclusions)]
def test_only_a_green_early_check_changes_no_answer(monkeypatch):
    for conclusion in ("SKIPPED", "CANCELLED", "FAILURE"):  # why the job has no `if` and never turns red
        assert closure_verifier._rollup_all_green(rollup("SUCCESS", conclusion)) is False
    assert closure_verifier._rollup_all_green(rollup("SUCCESS")) is closure_verifier._rollup_all_green(rollup("SUCCESS", "SUCCESS")) is True
    checks = [{"name": n, "bucket": "pass"} for n in ("Profile A guards", JOB["name"])]
    verdicts = [deterministic_gate.ci_classification(deterministic_gate.LocalContext(checks=c))["verdict"] for c in (checks[:1], checks)]
    assert verdicts == ["pass", "pass"]
    runs = {pre_merge_gate.DEFAULT_CI_WORKFLOW_NAME: [{"headSha": "head1", "conclusion": "success", "databaseId": 1}]}
    monkeypatch.setattr(pre_merge_gate.subprocess, "run", lambda cmd, **_: subprocess.CompletedProcess(
        cmd, 0, json.dumps(runs.get(cmd[cmd.index("--workflow") + 1], [])), ""))
    ask = lambda: pre_merge_gate.check_ci_workflow(REPO, branch="b", head_sha="head1", workflow_name=pre_merge_gate.DEFAULT_CI_WORKFLOW_NAME)
    before = ask()
    runs[DOC["name"]] = [{"headSha": "head1", "conclusion": "success", "databaseId": 2}]
    assert ask() == before and before["status"] == "GO"
