"""permission_prompt_report: operator prompts counted from transcripts, unreadable evidence kept visible."""

import json
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "permission_prompt_report.py"
NOW = datetime.now(timezone.utc)
TS = NOW.isoformat().replace("+00:00", "Z")


def pair(tid, decision, *, tool="Bash", tool_input=None, ts=TS, **extra):
    use = {"type": "tool_use", "id": tid, "name": tool, "input": tool_input or {"command": f"rm -rf /x/{tid}"}}
    block = {"type": "tool_result", "tool_use_id": tid, "permissionDecision": decision, **extra}
    return [{"type": "assistant", "message": {"content": [use]}},
            {"type": "user", "timestamp": ts, "message": {"content": [block]}}]


def user(source="user_temporary", code="rule:userSettings"):
    return {"decision": "accept", "source": source, "reasonCode": code}


def cli(root, *args):
    return subprocess.run([sys.executable, str(SCRIPT), "--root", str(root), *args], capture_output=True, text=True, timeout=60)


def run(tmp_path, records, *args, project="-repo-terminals-T0"):
    folder = tmp_path / project
    folder.mkdir(exist_ok=True)
    text = "".join((r if isinstance(r, str) else json.dumps(r)) + "\n" for r in records)
    (folder / "s.jsonl").write_text(text, encoding="utf-8")
    return cli(tmp_path, *args)


def report(tmp_path, records, *args):
    out = run(tmp_path, records, "--json", *args)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


def test_only_operator_prompts_in_the_window_are_counted(tmp_path):
    records = pair("a", {"source": "classifier"}) + pair("o", user(), ts=(NOW - timedelta(days=9)).isoformat())
    records += pair("q", user(), tool="AskUserQuestion") + pair("r", {"decision": "reject", "source": "user_reject"})
    data = report(tmp_path, records, "--days", "7")
    assert [(p["outcome"], p["reasonCode"], p["count"]) for p in data["prompts"]] == [("rejected", "(none)", 1)]
    assert data["ask_user_question"] == {"-repo-terminals-T0": 1} and data["problems"] == {}


def test_json_holds_per_reason_counts_once_per_tool_use(tmp_path):
    records = ["{broken"] + pair("1", user()) + pair("2", user()) * 2 + pair("3", user(code="safetyCheck"))
    data = report(tmp_path, records)
    assert {p["reasonCode"]: p["count"] for p in data["prompts"]} == {"rule:userSettings": 2, "safetyCheck": 1}
    assert data["problems"] == {"malformed_json": 1}


def test_examples_match_the_exact_id_and_cut_at_120_characters(tmp_path):
    records = pair("t12", {"source": "config"}) + pair("t1", user())
    records += pair("w", user(), tool="Write", tool_input={"file_path": "/m/" + "a" * 200})
    data = report(tmp_path, records, "--examples")
    assert [e["detail"] for e in data["examples"]] == ["rm -rf /x/t1", "/m/" + "a" * 117]
    assert "rule:userSettings" in run(tmp_path, records).stdout


@pytest.mark.parametrize("decision,problem", [
    ({"decision": "accept"}, "unknown_source"),
    ({"source": None}, "unknown_source"),
    ({"source": ["user_temporary"]}, "unknown_source"),
    ({"source": "something_new"}, "unknown_source"),
    ({"source": "user_something_new"}, "unknown_user_source"),
    (None, "malformed_permission_decision"),
    ("accept", "malformed_permission_decision"),
])
def test_unreadable_source_is_never_an_approval(tmp_path, decision, problem):
    data = report(tmp_path, pair("x", decision))
    assert data["problems"] == {problem: 1}
    assert not [p for p in data["prompts"] if p["outcome"] in ("approved", "rejected")]


@pytest.mark.parametrize("ts", [None, "", "not a time", 12])
def test_bad_timestamp_is_reported_and_not_counted(tmp_path, ts):
    data = report(tmp_path, pair("x", user(), ts=ts))
    assert data["prompts"] == [] and data["problems"] == {"bad_timestamp": 1}


def test_rejection_without_a_user_source_is_reported_as_unproven(tmp_path):
    data = report(tmp_path, pair("x", {"source": "config"}, toolDenialKind="user-rejected"))
    assert data["prompts"] == [] and data["problems"] == {"unproven_user_rejection": 1}


def test_unreadable_transcript_fails_the_run(tmp_path):
    (tmp_path / "-repo-terminals-T0" / "dead.jsonl").mkdir(parents=True)
    out = run(tmp_path, pair("x", user()), "--json")
    [problem] = json.loads(out.stdout)["problems"]
    assert out.returncode == 1 and problem.startswith("unreadable_file ") and "dead.jsonl: [Errno" in problem


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads a 000 folder")
@pytest.mark.parametrize("locked", ["-repo-terminals-T0", "."])
def test_unreadable_folder_or_root_fails_the_run(tmp_path, locked):
    run(tmp_path, pair("x", user()))
    target = tmp_path / locked
    target.chmod(0)
    try:
        out, table = cli(tmp_path, "--json"), cli(tmp_path)
    finally:
        target.chmod(0o755)
    problem = f"unreadable_folder {target}: [Errno 13] Permission denied: '{target}'"
    assert out.returncode == table.returncode == 1 and json.loads(out.stdout)["problems"] == {problem: 1}
    assert 0 <= table.stdout.find(problem) < table.stdout.find("| project |")


def test_missing_root_and_unmatched_pattern_are_failures_not_zero(tmp_path):
    out = run(tmp_path, [], "--pattern", "nothing-*")
    assert out.returncode == 2 and "no project directory" in out.stderr and not out.stdout
    out = cli(tmp_path / "absent")
    assert out.returncode == 2 and "cannot read" in out.stderr and not out.stdout
