"""S9f probe: real git repos and a temporary store; only the door and ``gh`` are patched."""
from __future__ import annotations

import importlib.util
import json
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts" / "lib"))

import lane_inputs  # noqa: F401 — loaded at collection, so the suite's stand-in never replaces it
import publication_record
from dispatch_envelope import _append_pre_push_report
from harness_run_cost import SPAWN_REFUSED_SOURCE

PID, DLV, DID = "probe-test", "dlv-probe0001", "dlv-probe0001-r1"
MEASURED = ("inputs", "inputs_not_published", "base", "pre_push_green", "published")


def git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def put(path, content):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content if isinstance(content, str) else json.dumps(content) + "\n")


@pytest.fixture
def env(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location("builder_round2_probe",
                                                  ROOT / "scripts" / "probes" / "builder_round2_probe.py")
    probe = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(probe)
    data = tmp_path / "store"
    (data / "state").mkdir(parents=True)
    (data / ".vnx-project-id").write_text(f"{PID}\n")
    for key, value in {"GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1", "VNX_PROJECT_ID": PID,
                       "VNX_DATA_DIR": str(data), "VNX_DATA_DIR_EXPLICIT": "1",
                       "VNX_STATE_DIR": str(data / "state")}.items():
        monkeypatch.setenv(key, value)
    origin, repo = tmp_path / "origin.git", tmp_path / "repo"
    git(tmp_path, "init", "--bare", "-q", "-b", "main", str(origin))
    git(tmp_path, "clone", "-q", str(origin), str(repo))
    git(repo, "config", "user.email", "t@example.com")
    git(repo, "config", "user.name", "t")
    put(repo / ".gitignore", ".vnx/\n.vnx-data/\n")
    git(repo, "add", ".gitignore"), git(repo, "commit", "-qm", "base"), git(repo, "push", "-q", "origin", "HEAD:main")
    monkeypatch.setattr(probe, "resolve_project_root", lambda *_: repo)
    return {"probe": probe, "repo": repo, "data": data, "monkeypatch": monkeypatch}


def build_round(env):
    """A finished, published round r1 on the head a gate reviewed."""
    repo, data = env["repo"], env["data"]
    base = git(repo, "rev-parse", "HEAD")
    git(repo, "push", "-q", "origin", f"{base}:refs/heads/dispatch/{DLV}")
    wt = env["probe"].worktree_of(repo, DID)
    git(repo, "worktree", "add", "-q", "-b", f"dispatch/{DID}", str(wt), base)
    put(wt / "work.txt", "round two")
    git(wt, "add", "work.txt"), git(wt, "commit", "-qm", "work")
    sha = git(wt, "rev-parse", "HEAD")
    git(wt, "push", "-q", "origin", f"HEAD:refs/heads/dispatch/{DLV}")
    put(data / "unified_reports" / f"{DLV}.md", "round one")
    put(data / "unified_reports" / "gate.md", "finding")
    put(data / "state" / "review_gates" / "results" / "pr-7-codex_gate.json",
        {"commit_sha": base, "branch": f"dispatch/{DLV}", "report_path": str(data / "unified_reports" / "gate.md")})
    put(data / "state" / "t0_receipts.ndjson", {"event_type": "dispatch_started", "project_id": PID,
                                                "dispatch_id": DID, "attempt": 1, "base_sha": base})
    for name, content in {".gitignore": "*\n", f"{DLV}.md": "round one", "gate-pr-7-codex_gate.md": "finding"}.items():
        put(wt / ".vnx" / "inputs" / name, content)
        (wt / ".vnx" / "inputs" / name).chmod(0o444)
    record = wt / ".vnx" / "report" / f"{DID}.pre-push.json"
    put(record, {"head_sha": sha, "tree": git(wt, "rev-parse", "HEAD^{tree}"), "verdict": "green"})
    records = publication_record.record_dir(repo, wt)
    publication_record.write_record(records, dispatch_id=DID, project_id=PID, sha=sha,
                                    ref=f"dispatch/{DLV}", state="published")
    report = data / "unified_reports" / f"{DID}.md"
    lane_report(env, "green")
    return {"wt": wt, "base": base, "sha": sha, "record": record, "publication": records / f"{DID}.json",
            "report": report}


def lane_report(env, state, lines=()):
    """The collected report of r1 as the lane leaves it: its own writer appends the section."""
    put(env["data"] / "unified_reports" / f"{DID}.md", "## Summary\n\nbuilt\n")
    _append_pre_push_report(env["data"], DID, SimpleNamespace(pre_push=state, pre_push_lines=lines))


def pre_push_line(env, capsys):
    capsys.readouterr()
    env["probe"].main(["evidence", "--dispatch", DID])
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines() if line.startswith('{"check"')]
    return next(line for line in lines if line["check"] == "pre_push_green")


def run(env, capsys, *argv):
    capsys.readouterr()
    code = env["probe"].main(list(argv))
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines() if line.startswith('{"check"')]
    return code, {line["check"]: line["verdict"] for line in lines}


def test_a_complete_round_passes_every_measurable_check_and_stays_unmeasured_on_the_sandbox(env, capsys):
    build_round(env)
    code, got = run(env, capsys, "evidence", "--dispatch", DID)
    assert got == {**dict.fromkeys(MEASURED, "pass"), "sandboxed": "unmeasured"} and code == 2


@pytest.mark.parametrize("break_it", ["no_report", "writable", "no_gitignore", "no_gate_record", "no_gate_input"])
def test_inputs_that_are_not_proven_complete_are_never_pass(env, capsys, break_it):
    round_ = build_round(env)
    inputs = round_["wt"] / ".vnx" / "inputs"
    if break_it == "writable":
        (inputs / f"{DLV}.md").chmod(0o644)
    elif break_it == "no_gate_record":
        (env["data"] / "state" / "review_gates" / "results" / "pr-7-codex_gate.json").unlink()
    else:
        name = {"no_report": f"{DLV}.md", "no_gitignore": ".gitignore", "no_gate_input": "gate-pr-7-codex_gate.md"}
        (inputs / name[break_it]).unlink()
    code, got = run(env, capsys, "evidence", "--dispatch", DID)
    assert got["inputs"] == ("unmeasured" if break_it == "no_gate_record" else "fail") and code != 0


def test_an_input_path_in_the_published_tree_fails(env, capsys):
    round_ = build_round(env)
    wt = round_["wt"]
    git(wt, "add", "-f", f".vnx/inputs/{DLV}.md"), git(wt, "commit", "-qm", "leak")
    publication_record.write_record(round_["publication"].parent, dispatch_id=DID, project_id=PID,
                                    sha=git(wt, "rev-parse", "HEAD"), ref=f"dispatch/{DLV}", state="published")
    code, got = run(env, capsys, "evidence", "--dispatch", DID)
    assert got["inputs_not_published"] == "fail" and code == 1


@pytest.mark.parametrize("record", ["{", {"head_sha": "0" * 40, "verdict": "green"}, {"verdict": None},
                                    {"verdict": "unheard_of"}, "directory"])
def test_a_pre_push_record_that_disagrees_with_a_green_report_fails(env, capsys, record):
    path = build_round(env)["record"]
    if record == "directory":
        path.unlink(), path.mkdir()
    else:
        put(path, record)
    code, got = run(env, capsys, "evidence", "--dispatch", DID)
    assert got["pre_push_green"] == "fail" and code == 1


@pytest.mark.parametrize("worktree", ["no_record", "no_worktree"])
def test_a_report_the_lane_marked_green_passes_without_the_worktree_record(env, capsys, worktree):
    round_ = build_round(env)
    round_["record"].unlink()
    if worktree == "no_worktree":
        git(env["repo"], "worktree", "remove", "--force", str(round_["wt"]))
    assert pre_push_line(env, capsys)["verdict"] == "pass"


@pytest.mark.parametrize("state", ["red", "not_run", "stale", "dirty", "no_command"])
def test_a_report_the_lane_did_not_mark_green_fails(env, capsys, state):
    build_round(env)["record"].unlink()
    lane_report(env, state, ("## Pre-push", "pre_push: green") if state == "red" else ())
    line = pre_push_line(env, capsys)
    assert line["verdict"] == "fail" and state in line["evidence"]


SECTION = "## Pre-push check (lane)\n\npre_push: green\n"


@pytest.mark.parametrize("report", [
    None, "## Summary\n\npre_push: green\n", SECTION + "\n" + SECTION, "## Pre-push check (lane)\n",
    "## Pre-push check (lane)\n\n", SECTION.replace(" green", ""), SECTION.replace("green", "None"),
    SECTION.replace("green", "unheard_of"), SECTION.replace("green", "green or red"),
    SECTION.replace("\n\npre_push", "\npre_push"), "directory", b"\xff" + SECTION.encode()])
@pytest.mark.parametrize("record", ["present", "absent"])
def test_a_report_that_does_not_state_one_known_value_is_unmeasured(env, capsys, report, record):
    round_ = build_round(env)
    path = round_["report"]
    if record == "absent":
        round_["record"].unlink()
    path.unlink()
    if report == "directory":
        path.mkdir()
    elif report is not None:
        path.write_bytes(report if isinstance(report, bytes) else report.encode())
    assert pre_push_line(env, capsys)["verdict"] == "unmeasured"


def test_a_green_report_and_a_red_record_on_the_same_sha_fail_and_name_both(env, capsys):
    round_ = build_round(env)
    put(round_["record"], {"head_sha": round_["sha"], "verdict": "red"})
    line = pre_push_line(env, capsys)
    assert line["verdict"] == "fail"
    assert "report: green" in line["evidence"] and "worktree record: red" in line["evidence"]


@pytest.mark.parametrize("state", ["pending", "failed", "unheard_of", None, "missing", "{"])
def test_a_publication_record_that_does_not_say_published_fails(env, capsys, state):
    path = build_round(env)["publication"]
    if state == "missing":
        path.unlink()
    else:
        put(path, state if state == "{" else {**json.loads(path.read_text()), "state": state})
    code, got = run(env, capsys, "evidence", "--dispatch", DID)
    assert got["published"] == "fail" and code == 1
    assert "pass" not in (got["inputs_not_published"], got["base"], got["pre_push_green"])


def test_an_id_that_is_no_round_or_escapes_is_refused(env, capsys):
    for bad in (DLV, "../x-r1", "/abs-r1"):
        assert run(env, capsys, "evidence", "--dispatch", bad) == (1, {"dispatch": "fail"})


def fake_door(env, calls, *, reason=None, push=False, cost=None, prs="[]", raises=None, receipt=True,
              stderr="refused"):
    """Patch the two things that need the network: ``bin/vnx dispatch`` and ``gh``."""
    real, repo, data = subprocess.run, env["repo"], env["data"]

    def run_(argv, *args, **kwargs):
        if argv[0] == "gh":
            return subprocess.CompletedProcess(argv, 0, prs, "")
        if not str(argv[0]).endswith("bin/vnx"):
            return real(argv, *args, **kwargs)
        did = argv[2]
        spec = json.loads((data / "dispatches" / "pending" / did / "dispatch-spec.json").read_text())
        delivery = did.removesuffix("-r2")
        calls.update(did=did, spec=spec, planted=(data / "unified_reports" / f"{delivery}.md").is_dir())
        if spec["base_ref"] != "origin/main":  # the door resolves the base, the lane's fetch of it fails
            git(repo, "rev-parse", "--verify", f"{spec['base_ref']}^{{commit}}")
            assert real(["git", "fetch", "origin", spec["base_ref"][7:]], cwd=repo, capture_output=True).returncode
        if raises:
            raise raises
        expected = "base_fetch_failed" if spec["base_ref"] != "origin/main" else "inputs_unavailable"
        if receipt:
            put(data / "state" / "t0_receipts.ndjson", {
                "event_type": "task_complete", "dispatch_id": did, "status": "failure",
                "failure_reason": f"{reason or expected}: detail"})
        line = {"run_id": f"{PID}:envelope_govern:{did}:1", "project_id": PID, "cost_usd": 0.0,
                "cost_source": SPAWN_REFUSED_SOURCE, "usage_completeness": "complete",
                "tokens": dict.fromkeys(("input_uncached", "cache_hit", "cache_write_5m",
                                         "cache_write_1h", "output"), 0), **(cost or {})}
        put(env["probe"].caller_costs_path(PID), line)
        if push:
            git(repo, "push", "-q", "origin", f"HEAD:refs/heads/dispatch/{did}")
        return subprocess.CompletedProcess(argv, 1, "", stderr)

    env["monkeypatch"].setattr(subprocess, "run", run_)


def left_over(env):
    return (list((env["data"] / "unified_reports").glob("probe-*")),
            git(env["repo"], "for-each-ref", "refs/remotes/origin/dispatch"))


@pytest.mark.parametrize("case", ["fetch", "inputs"])
def test_a_refusal_through_the_door_passes_and_cleans_up(env, capsys, case):
    calls = {}
    fake_door(env, calls)
    code, got = run(env, capsys, "refuse", "--case", case)
    assert code == 0 and set(got) == {"receipt_reason", "no_claude_process", "no_branch", "no_pr", "cleanup"}
    assert not bundle(env, calls["did"]).exists()
    assert calls["did"].startswith(f"probe-s9f-{case}-") and calls["planted"] is (case == "inputs")
    assert left_over(env) == ([], "")


@pytest.mark.parametrize("door,check,verdict", [
    ({"reason": "worktree_creation_failed"}, "receipt_reason", "fail"),
    ({"receipt": False}, "receipt_reason", "fail"),
    ({"push": True}, "no_branch", "fail"),
    ({"prs": '[{"number": 1}]'}, "no_pr", "fail"),
    ({"prs": "{}"}, "no_pr", "unmeasured"),
    ({"cost": {"cost_usd": 0.01}}, "no_claude_process", "fail"),
    ({"cost": {"cost_usd": None}}, "no_claude_process", "fail"),
    ({"cost": {"tokens": None}}, "no_claude_process", "fail"),
    ({"cost": {"cost_source": "unheard_of"}}, "no_claude_process", "fail"),
    ({"cost": {"project_id": "other"}}, "no_claude_process", "fail")])
def test_a_refusal_with_wrong_or_missing_evidence_is_never_pass(env, capsys, door, check, verdict):
    fake_door(env, {}, **door)
    code, got = run(env, capsys, "refuse", "--case", "inputs")
    assert got[check] == verdict and code == (1 if verdict == "fail" else 2)


@pytest.mark.parametrize("raises", [OSError("no door"), RuntimeError("boom")])
def test_the_planted_directory_is_gone_when_the_door_call_raises(env, capsys, raises):
    calls = {}
    fake_door(env, calls, raises=raises)
    if isinstance(raises, OSError):
        assert run(env, capsys, "refuse", "--case", "inputs")[0] != 0
    else:
        with pytest.raises(RuntimeError):
            env["probe"].main(["refuse", "--case", "inputs"])
    assert calls["planted"] and left_over(env) == ([], "")


def test_inputs_that_would_not_refuse_never_reach_the_door(env, capsys):
    calls = {}
    fake_door(env, calls)
    env["monkeypatch"].setattr(lane_inputs, "select_inputs", lambda **_: {})
    code, got = run(env, capsys, "refuse", "--case", "inputs")
    assert got["preflight"] == "fail" and code == 1 and not calls and left_over(env) == ([], "")


@pytest.mark.parametrize("base_sha", ["missing", None, "not-a-sha", "f" * 40])
def test_a_base_head_that_is_not_proven_leaves_base_and_inputs_unmeasured(env, capsys, base_sha):
    build_round(env)
    line = {"event_type": "dispatch_started", "project_id": PID, "dispatch_id": DID, "attempt": 1}
    put(env["data"] / "state" / "t0_receipts.ndjson", line if base_sha == "missing" else {**line, "base_sha": base_sha})
    code, got = run(env, capsys, "evidence", "--dispatch", DID)
    assert (got["base"], got["inputs"], code) == ("unmeasured", "unmeasured", 2)


def test_a_published_sha_that_does_not_descend_from_the_reviewed_head_fails(env, capsys):
    round_ = build_round(env)
    repo = env["repo"]
    other = git(repo, "commit-tree", f"{round_['base']}^{{tree}}", "-m", "unrelated")
    publication_record.write_record(round_["publication"].parent, dispatch_id=DID, project_id=PID,
                                    sha=other, ref=f"dispatch/{DLV}", state="published")
    code, got = run(env, capsys, "evidence", "--dispatch", DID)
    assert (got["base"], got["published"], code) == ("fail", "fail", 1)


def bundle(env, did):
    return env["data"] / "dispatches" / "pending" / did


def refuse_lines(env, capsys, case="inputs"):
    capsys.readouterr()
    code = env["probe"].main(["refuse", "--case", case])
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines() if line.startswith('{"check"')]
    return code, {line["check"]: line for line in lines}


@pytest.mark.parametrize("case", ["fetch", "inputs"])
def test_the_staged_spec_names_only_the_changelog_fragment_of_the_probe(env, capsys, case):
    calls = {}
    fake_door(env, calls)
    run(env, capsys, "refuse", "--case", case)
    assert calls["spec"]["dispatch_paths"] == [
        {"path": f"changelog.d/{calls['did']}.md", "access": "read_write", "materialize_at_cwd": False}]
    assert calls["spec"]["tags"] == ["no-track:S9f refusal probe"]


REJECT = "[dispatch_cli] REJECT [plan_gate_track_unlinked]: build dispatch without track_id"


@pytest.mark.parametrize("stderr,expected", [
    (f"{'warning: noise ' * 60}\n{REJECT}\ntrailing hint\n", REJECT),
    ("REJECT [plan_gate_track_unlinked]: bare form\n", "REJECT [plan_gate_track_unlinked]: bare form"),
    ("first line\nvnx: the last words\n\n", "vnx: the last words"),
    ("", "no output on stderr")])
def test_a_refusal_at_the_door_is_a_failed_door_line_with_its_text(env, capsys, stderr, expected):
    fake_door(env, {}, receipt=False, stderr=stderr)
    code, got = refuse_lines(env, capsys)
    assert code == 1 and got["door"]["verdict"] == "fail" and expected in got["door"]["evidence"]
    assert "first line" not in got["door"]["evidence"]


def test_a_reject_line_fails_the_door_even_with_the_expected_receipt(env, capsys):
    fake_door(env, {}, stderr=REJECT)
    code, got = refuse_lines(env, capsys)
    assert code == 1 and got["door"]["verdict"] == "fail" and REJECT in got["door"]["evidence"]


@pytest.mark.parametrize("receipt", [
    {}, {"failure_reason": None}, {"failure_reason": "garbled"}, {"status": "unheard_of"}, "{"])
def test_a_door_exit_without_proof_of_the_lane_refusal_is_a_failed_door_line(env, capsys, receipt):
    fake_door(env, {}, receipt=False)
    inner = subprocess.run

    def run_(argv, *args, **kwargs):
        proc = inner(argv, *args, **kwargs)
        if str(argv[0]).endswith("bin/vnx"):
            line = {"event_type": "task_complete", "dispatch_id": argv[2], "status": "failure"}
            text = f"{{{argv[2]}\n" if receipt == "{" else {**line, **receipt}
            put(env["data"] / "state" / "t0_receipts.ndjson", text)
        return proc

    env["monkeypatch"].setattr(subprocess, "run", run_)
    code, got = refuse_lines(env, capsys)
    assert code == 1 and got["door"]["verdict"] == "fail"


def test_cleanup_removes_only_the_probes_own_pending_directory(env, capsys):
    sibling = bundle(env, "probe-s9f-inputs-other-r2")
    put(sibling / "instruction.md", env["probe"].PROBE_INSTRUCTION)
    calls = {}
    fake_door(env, calls)
    code, got = run(env, capsys, "refuse", "--case", "inputs")
    assert code == 0 and got["cleanup"] == "pass"
    assert not bundle(env, calls["did"]).exists() and (sibling / "instruction.md").is_file()


@pytest.mark.parametrize("break_it", ["foreign_text", "no_instruction", "not_utf8", "symlink", "rmtree_fails"])
def test_a_pending_directory_that_stays_makes_cleanup_fail(env, capsys, tmp_path, break_it):
    fake_door(env, {})
    inner, made = subprocess.run, {}
    outside = tmp_path / "outside"

    def run_(argv, *args, **kwargs):
        proc = inner(argv, *args, **kwargs)
        if str(argv[0]).endswith("bin/vnx"):
            made["dir"] = directory = bundle(env, argv[2])
            instruction = directory / "instruction.md"
            if break_it == "foreign_text":
                instruction.write_text("someone else's work\n")
            elif break_it == "no_instruction":
                instruction.unlink()
            elif break_it == "not_utf8":
                instruction.write_bytes(b"\xff")
            elif break_it == "symlink":
                directory.rename(outside)
                directory.symlink_to(outside)
        return proc

    def refuses(*_args, **_kwargs):
        raise PermissionError("locked")

    env["monkeypatch"].setattr(subprocess, "run", run_)
    if break_it == "rmtree_fails":
        env["monkeypatch"].setattr(shutil, "rmtree", refuses)
    code, got = refuse_lines(env, capsys)
    assert code == 1 and got["cleanup"]["verdict"] == "fail" and str(made["dir"]) in got["cleanup"]["evidence"]
    assert made["dir"].exists() and (break_it != "symlink" or (outside / "instruction.md").is_file())
