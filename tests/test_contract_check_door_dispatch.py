"""The contract check finds the instruction of a door dispatch (OI-3509)."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))
sys.path.insert(0, str(SCRIPTS_DIR / "lib"))

import verify_claims
from contract_parser import find_dispatch_for_receipt, parse_contract_from_text
from dispatch_bridge import stage_spec_bundle

PROJECT_ID = "vnx-dev"
CONTRACT = "\n## Contract\n- file_exists: present.txt\n- file_exists: absent.txt\n"


@pytest.fixture
def store(tmp_path, monkeypatch):
    data = tmp_path / "data"
    project = tmp_path / "project"
    project.mkdir()
    (project / "present.txt").write_text("x", encoding="utf-8")
    paths = {
        "PROJECT_ROOT": str(project),
        "VNX_STATE_DIR": str(data / "state"),
        "VNX_DISPATCH_DIR": str(data / "dispatches"),
    }
    monkeypatch.setattr(verify_claims, "ensure_env", lambda: paths)
    return data


def _stage(data: Path, dispatch_id: str, text: str) -> Path:
    spec = stage_spec_bundle(
        instruction_text=text, dispatch_id=dispatch_id, project_id=PROJECT_ID,
        data_dir=data, role="backend-developer", target_slot="T1", gate="",
        provider="claude", model="sonnet",
    )
    return spec.parent / "instruction.md"


def _run(monkeypatch, capsys, *args: str):
    monkeypatch.setattr(sys, "argv", ["verify_claims.py", *args])
    rc = verify_claims.main()
    out, err = capsys.readouterr()
    return rc, json.loads(out), err


def test_staged_contract_gives_a_verdict(store, monkeypatch, capsys):
    _stage(store, "dlv-aaa", "Dispatch-ID: dlv-aaa · track t\n" + CONTRACT)
    rc, result, _ = _run(monkeypatch, capsys, "--dispatch-id", "dlv-aaa")
    assert (rc, result["verdict"], result["passed"], result["failed"]) == (1, "fail", 1, 1)
    assert result["dispatch_id"] == "dlv-aaa"


def test_staged_without_section_is_no_contract(store, monkeypatch, capsys):
    _stage(store, "dlv-bbb", "Just do it.\n")
    rc, result, _ = _run(monkeypatch, capsys, "--dispatch-id", "dlv-bbb")
    assert (rc, result["verdict"], result["dispatch_id"]) == (0, "no_contract", "dlv-bbb")


def test_absent_instruction_is_validation_error_with_one_warn(store, monkeypatch, capsys):
    rc, result, err = _run(monkeypatch, capsys, "--dispatch-id", "dlv-none")
    assert (rc, result["verdict"]) == (10, "error")
    assert len(err.splitlines()) == 1
    assert err.startswith("WARN") and "dlv-none" in err


def test_file_with_another_id_is_an_error_with_both_names(store, monkeypatch, capsys):
    _stage(store, "dlv-ccc", "Dispatch-ID: dlv-ddd · track t\n" + CONTRACT)
    rc, result, _ = _run(monkeypatch, capsys, "--dispatch-id", "dlv-ccc")
    assert (rc, result["verdict"]) == (10, "error")
    assert "dlv-ccc" in result["error"] and "dlv-ddd" in result["error"]


def test_unreadable_instruction_is_an_io_error(store, monkeypatch, capsys):
    _stage(store, "dlv-eee", "text\n").write_bytes(b"\xff\xfe\xfa")
    rc, result, _ = _run(monkeypatch, capsys, "--dispatch-id", "dlv-eee")
    assert rc == 20 and "failed to read dispatch" in result["error"]


def test_unsafe_id_with_explicit_file_stores_nothing(store, monkeypatch, capsys):
    file = _stage(store, "dlv-fff", CONTRACT)
    rc, result, _ = _run(monkeypatch, capsys, "--dispatch-id", "../x", "--dispatch-file", str(file))
    assert (rc, result["verdict"]) == (10, "error")
    assert not (store / "state" / "verification_results").exists()


def test_head_line_gives_the_id_alone():
    assert parse_contract_from_text("Dispatch-ID: dlv-0a1b · track x\n").dispatch_id == "dlv-0a1b"
    assert parse_contract_from_text("Dispatch-ID: <dispatch_id>\n").dispatch_id == ""


def _put(path: Path, text: str = "x") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


@pytest.mark.parametrize("name", ["pending/dlv-10.md", "pending/dlv-10/instruction.md"])
def test_shorter_id_does_not_find_longer(tmp_path, name):
    _put(tmp_path / name)
    assert find_dispatch_for_receipt("dlv-1", tmp_path) is None


@pytest.mark.parametrize("folder", ["pending", "completed", "failed", "abandoned"])
def test_each_door_folder_is_searched(tmp_path, folder):
    file = _put(tmp_path / folder / "dlv-1" / "instruction.md")
    assert find_dispatch_for_receipt("dlv-1", tmp_path) == file.resolve()


@pytest.mark.parametrize("folder", ["active", "completed", "staging", "pending"])
def test_exact_old_file_name_is_found(tmp_path, folder):
    file = _put(tmp_path / folder / "dlv-1.md")
    assert find_dispatch_for_receipt("dlv-1", tmp_path) == file.resolve()


def test_pending_wins_and_door_wins_over_old_file(tmp_path):
    _put(tmp_path / "active" / "dlv-1.md")
    _put(tmp_path / "completed" / "dlv-1" / "instruction.md")
    pending = _put(tmp_path / "pending" / "dlv-1" / "instruction.md")
    assert find_dispatch_for_receipt("dlv-1", tmp_path) == pending.resolve()


@pytest.mark.parametrize("bad", ["", "..", "../x", "a/b", "a\\b", "/abs", "a..b"])
def test_unsafe_id_finds_nothing(tmp_path, bad):
    root = tmp_path / "dispatches"
    (root / "pending").mkdir(parents=True)
    for path in (root / "x" / "instruction.md", root / "pending/a/b/instruction.md",
                 root / "pending/instruction.md", root / "instruction.md"):
        _put(path)
    assert find_dispatch_for_receipt(bad, root) is None


@pytest.mark.parametrize("link", ["pending/dlv-1", "pending/dlv-1/instruction.md", "pending/dlv-1.md"])
def test_symlink_leaving_the_folder_is_not_followed(tmp_path, link):
    outside = _put(tmp_path / "outside" / "instruction.md")
    root = tmp_path / "dispatches"
    path = root / link
    path.parent.mkdir(parents=True, exist_ok=True)
    path.symlink_to(outside.parent if link == "pending/dlv-1" else outside)
    assert find_dispatch_for_receipt("dlv-1", root) is None
