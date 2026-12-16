"""permission_prompt_report: operator prompts counted from transcripts, unreadable evidence kept visible."""

import json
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


def run(tmp_path, records, *args, project="-repo-terminals-T0"):
    folder = tmp_path / project
    folder.mkdir(exist_ok=True)
    text = "".join((r if isinstance(r, str) else json.dumps(r)) + "\n" for r in records)
    (folder / "s.jsonl").write_text(text, encoding="utf-8")
    return subprocess.run([sys.executable, str(SCRIPT), "--root", str(tmp_path), *args],
                          capture_output=True, text=True, timeout=60)


def report(tmp_path, records, *args):
    out = run(tmp_path, records, "--json", *args)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


def test_classifier_accept_is_not_counted(tmp_path):
    data = report(tmp_path, pair("a", {"decision": "accept", "source": "classifier"}))
    assert data["prompts"] == [] and data["problems"] == {}


def test_user_accept_is_counted_with_its_command(tmp_path):
    data = report(tmp_path, pair("b", user()), "--examples")
    assert data["prompts"] == [{"project": "-repo-terminals-T0", "reasonCode": "rule:userSettings",
                                "outcome": "approved", "count": 1}]
    assert data["examples"][0]["detail"] == "rm -rf /x/b"


def test_ask_user_question_is_counted_separately(tmp_path):
    data = report(tmp_path, pair("q", user(), tool="AskUserQuestion", tool_input={"questions": []}))
    assert data["prompts"] == [] and data["ask_user_question"] == {"-repo-terminals-T0": 1}


def test_rejection_is_counted_as_rejected(tmp_path):
    data = report(tmp_path, pair("r", {"decision": "reject", "source": "user_reject"}))
    assert [(p["outcome"], p["reasonCode"]) for p in data["prompts"]] == [("rejected", "(none)")]


def test_record_outside_days_is_not_counted(tmp_path):
    old = (NOW - timedelta(days=9)).isoformat()
    assert report(tmp_path, pair("o", user(), ts=old), "--days", "7")["prompts"] == []


def test_json_holds_per_reason_counts_once_per_tool_use(tmp_path):
    records = pair("1", user()) + pair("2", user()) + pair("2", user()) + pair("3", user(code="safetyCheck"))
    counts = {p["reasonCode"]: p["count"] for p in report(tmp_path, records)["prompts"]}
    assert counts == {"rule:userSettings": 2, "safetyCheck": 1}


def test_tool_use_is_matched_on_the_exact_id(tmp_path):
    records = pair("t12", {"source": "config"}) + pair("t1", user())
    data = report(tmp_path, records, "--examples")
    assert [e["detail"] for e in data["examples"]] == ["rm -rf /x/t1"]


def test_path_example_is_cut_at_120_characters(tmp_path):
    data = report(tmp_path, pair("w", user(), tool="Write", tool_input={"file_path": "/m/" + "a" * 200}), "--examples")
    assert data["examples"][0]["tool"] == "Write" and len(data["examples"][0]["detail"]) == 120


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


def test_corrupt_line_is_reported(tmp_path):
    assert report(tmp_path, ["{broken"] + pair("x", user()))["problems"] == {"malformed_json": 1}


def test_unreadable_transcript_fails_the_run(tmp_path):
    (tmp_path / "-repo-terminals-T0" / "dead.jsonl").mkdir(parents=True)
    out = run(tmp_path, pair("x", user()), "--json")
    assert out.returncode == 1 and json.loads(out.stdout)["problems"] == {"unreadable_file": 1}


def test_missing_root_and_unmatched_pattern_are_failures_not_zero(tmp_path):
    out = run(tmp_path, [], "--pattern", "nothing-*")
    assert out.returncode == 2 and "no project directory" in out.stderr and not out.stdout
    out = subprocess.run([sys.executable, str(SCRIPT), "--root", str(tmp_path / "absent")],
                         capture_output=True, text=True, timeout=60)
    assert out.returncode == 2 and "cannot read" in out.stderr and not out.stdout


def test_table_output_names_the_reason(tmp_path):
    out = run(tmp_path, pair("x", user()))
    assert out.returncode == 0 and "rule:userSettings" in out.stdout
