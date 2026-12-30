"""``vnx receipt show``: the evidence of one dispatch, read from a ledger the real writer wrote."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "scripts" / "lib"))

import governance_emit
from vnx_cli.commands import receipt as receipt_cmd

PROJECT = "demo-proj"
DISPATCH = "dlv-aaa111"


@pytest.fixture
def project(tmp_path, monkeypatch) -> Path:
    for name in [n for n in os.environ if n.startswith("VNX_")]:
        monkeypatch.delenv(name)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("VNX_DATA_HOME", str(tmp_path / "data"))
    root = tmp_path / "project"
    root.mkdir()
    (root / ".vnx-project-id").write_text(PROJECT + "\n", encoding="utf-8")
    return root


def _state(tmp_path: Path) -> Path:
    return tmp_path / "data" / PROJECT / "state"


def _emit(tmp_path: Path, status: str = "success", **extra) -> Path:
    state = _state(tmp_path)
    state.mkdir(parents=True, exist_ok=True)
    fields = dict(
        dispatch_id=DISPATCH, terminal_id="T1", provider="claude", model="sonnet-5", pr_id="42",
        status=status, completion_pct=100, risk=0.0, findings=[], duration_seconds=1.0,
        cost_usd=None, state_dir=state,
        receipt_kind="dispatch", report_path="/reports/a.md",
    )
    fields.update(extra)
    fields["token_usage"] = {"input_tokens": 1, "output_tokens": 1}
    return governance_emit.emit_dispatch_receipt(**fields)


def _lines(ledger: Path) -> list:
    return [json.loads(line) for line in ledger.read_text(encoding="utf-8").splitlines()]


def _append(ledger: Path, *raw: str) -> None:
    with ledger.open("a", encoding="utf-8") as fh:
        fh.write("".join(line + "\n" for line in raw))


def _show(project: Path, capsys, dispatch_id: str = DISPATCH, *flags: str):
    parser = argparse.ArgumentParser()
    receipt_cmd.register_receipt_subparser(parser.add_subparsers())
    args = parser.parse_args(
        ["receipt", "show", dispatch_id, "--project-dir", str(project), *flags])
    code = args.func(args)
    out = capsys.readouterr()
    return code, out.out, out.err


def test_found_prints_head_line_and_facts(project, tmp_path, capsys):
    ledger = _emit(tmp_path)
    code, out, _ = _show(project, capsys)
    assert code == 0
    written = _lines(ledger)[0]
    assert out.splitlines()[0] == f"{written['timestamp']} task_complete success"
    for fact in ("  provider: claude", f"  model: {written['model']}", "  pr: 42",
                 "  report: /reports/a.md"):
        assert fact in out.splitlines()
    assert "reason:" not in out and "commit:" not in out and "branch:" not in out


def test_two_receipts_in_ledger_order_with_reason_on_failure(project, tmp_path, capsys):
    ledger = _emit(tmp_path, status="failure", failure_reason="no_pr_created")
    second = dict(_lines(ledger)[0], status="success", event_type="second_event",
                  provenance={"git_ref": "abc1234", "branch": "dispatch/x"})
    _append(ledger, json.dumps(second))
    code, out, _ = _show(project, capsys)
    heads = [line for line in out.splitlines() if not line.startswith("  ")]
    assert code == 0
    assert [h.split()[1:] for h in heads] == [["task_complete", "failure"], ["second_event", "success"]]
    assert out.count("  reason: no_pr_created") == 1
    assert "  commit: abc1234" in out and "  branch: dispatch/x" in out


@pytest.mark.parametrize("status", [None, "", "bogus"])
def test_a_status_that_is_not_a_success_shows_the_reason(project, tmp_path, capsys, status):
    ledger = _emit(tmp_path)
    _append(ledger, json.dumps({"dispatch_id": "d2", "status": status, "failure_reason": "why"}))
    code, out, _ = _show(project, capsys, "d2")
    assert code == 0 and "  reason: why" in out


def test_git_placeholders_are_not_printed(project, tmp_path, capsys):
    ledger = _emit(tmp_path)
    _append(ledger, json.dumps({"dispatch_id": "d3", "status": "success",
                                "provenance": {"git_ref": "not_a_repo", "branch": "unknown"}}))
    _, out, _ = _show(project, capsys, "d3")
    assert "commit:" not in out and "branch:" not in out


def test_not_found_is_exit_1_and_excludes_near_and_foreign_ids(project, tmp_path, capsys):
    ledger = _emit(tmp_path)
    _append(ledger, json.dumps({"dispatch_id": "dlv-aaa", "project_id": "other-proj", "status": "success"}))
    code, out, err = _show(project, capsys, "dlv-aaa")
    assert code == 1 and out == ""
    assert str(ledger) in err and PROJECT in err


def test_no_ledger_is_exit_2_and_creates_nothing(project, tmp_path, capsys):
    code, out, err = _show(project, capsys)
    assert code == 2 and out == ""
    assert str(_state(tmp_path) / "t0_receipts.ndjson") in err
    assert not (tmp_path / "data").exists()
    assert [p.name for p in project.iterdir()] == [".vnx-project-id"]


@pytest.mark.parametrize("payload", [None, b"\xff\xfe\n"])
def test_unreadable_ledger_is_exit_2(project, tmp_path, capsys, payload):
    ledger = _state(tmp_path) / "t0_receipts.ndjson"
    if payload is None:
        ledger.mkdir(parents=True)
    else:
        ledger.parent.mkdir(parents=True)
        ledger.write_bytes(payload)
    code, out, err = _show(project, capsys)
    assert code == 2 and out == ""
    assert "cannot read the receipt ledger" in err and str(ledger) in err


def test_missing_project_dir_is_exit_2(tmp_path, project, capsys):
    code, _, err = _show(tmp_path / "nope", capsys)
    assert code == 2 and "project directory not found" in err


def test_unreadable_line_between_two_good_ones(project, tmp_path, capsys):
    ledger = _emit(tmp_path)
    good = ledger.read_text(encoding="utf-8").strip()
    _append(ledger, "{not json", good)
    code, out, _ = _show(project, capsys)
    assert code == 0
    assert out.count("task_complete success") == 2


def test_json_equals_the_input(project, tmp_path, capsys):
    ledger = _emit(tmp_path, status="failure", failure_reason="bad\x1b[31m\u202e")
    code, out, _ = _show(project, capsys, DISPATCH, "--json")
    assert code == 0
    assert json.loads(out) == _lines(ledger)
    assert "\x1b" not in out and "\u202e" not in out


@pytest.mark.parametrize("dispatch_id", ["../" + DISPATCH, "/etc/passwd", "  "])
def test_an_id_is_never_a_path(project, tmp_path, capsys, dispatch_id):
    _emit(tmp_path)
    code, out, _ = _show(project, capsys, dispatch_id)
    assert code in (1, 2) and out == ""


def test_control_characters_are_stripped_from_every_field(project, tmp_path, capsys):
    ledger = _emit(tmp_path)
    nasty = "a\x1b[2J\r\n\u202e\u2028b"
    _append(ledger, json.dumps({key: nasty for key in (
        "timestamp", "event_type", "status", "provider", "model", "branch", "pr_id",
        "report_path", "failure_reason", "head_sha")} | {"dispatch_id": "d4"}))
    code, out, _ = _show(project, capsys, "d4")
    assert code == 0
    assert not any(ch in out for ch in "\x1b\r\u202e\u2028")
    assert len(out.splitlines()) == 8
    assert "  model: a[2Jb" in out


def test_cli_in_a_folder_without_a_store_leaves_it_empty(project, tmp_path):
    empty = tmp_path / "empty"
    empty.mkdir()
    env = dict(os.environ, PYTHONPATH=str(REPO), PYTHONDONTWRITEBYTECODE="1",
               VNX_CLI_RECORDED=str(os.getpid()))  # the call ledger (ADR-075) is off: not this command
    proc = subprocess.run(
        [sys.executable, "-m", "vnx_cli.main", "receipt", "show", DISPATCH],
        cwd=empty, env=env, capture_output=True, text=True, timeout=60)
    assert proc.returncode == 2, proc.stderr
    assert "no project id" in proc.stderr and str(empty) in proc.stderr
    assert list(empty.iterdir()) == []
    assert not (tmp_path / "data").exists()
