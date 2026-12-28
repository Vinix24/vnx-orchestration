"""The ``merge_result`` preflight of the merge door (ADR-109 MR-3a): the gate and its mode."""
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / name) for name in ("scripts/lib", "tests")]

import merge_preflight_merge_result as preflight  # noqa: E402
import merge_result_gate as mrg  # noqa: E402
from test_merge_result_gate import world  # noqa: E402,F401

PR = 7


def tree_of(world):
    return world.git(world.root, "merge-tree", "--write-tree", world.base, world.head)


def row(world, state="pass", project="p1"):
    store = preflight.MergeResultStore(world.state, project, lambda: datetime.now(timezone.utc), timedelta(1), 1, "h")
    run_id = store.create(PR, world.head, world.base)
    if state != "pending" and (claim := store.claim(run_id)) and state != "running":
        assert store.finish(run_id, claim, state, reason="why", result_tree=tree_of(world), command_digest="d", live_head=world.head)
    return run_id


def look(world, **changes):
    gate = preflight.check_merge_result(**{**dict(
        project_root=world.root, state_dir=world.state, project_id="p1", pr_number=PR, head_sha=world.head, base_branch="main", mode="enforce",
        read_tip=lambda root, base: mrg._read_pair(root, lambda: mrg.PullRequest(world.head, base, True))[1], read_tree=mrg.read_merged_tree), **changes})
    assert gate["verdict"] == ("NO-GO" if gate["reason_code"] else "GO")
    assert not gate["reason_code"] or gate["message"].endswith(f"run `vnx merge-result run {changes.get('pr_number', PR)}`")
    return gate


def boom(*args):
    raise OSError("private")


@pytest.mark.parametrize("state", ["pass", "pending", "running", "fail", "timeout", "cancelled", "runner_error", "merge_conflict", "superseded"])
def test_every_state_and_each_project_reads_its_own_row(world, state):
    run_id, other = row(world, state), "fail" if state == "pass" else "pass"
    row(world, other, project="p2")
    gate = look(world)
    assert gate["reason_code"] == {"pass": "", "pending": "run_open", "running": "run_open"}.get(state, state)
    tree = None if state in ("pending", "running") else tree_of(world)
    assert gate["evidence"] == dict(run_id=run_id, head_sha=world.head, base_sha=world.base, mode="enforce", state=state, result_tree=tree)
    assert look(world, project_id="p2")["reason_code"] == other.replace("pass", "")


@pytest.mark.parametrize("name, values, code", [
    ("read_tip", (boom, lambda *a: None, lambda *a: "main", lambda *a: 1), "base_unreadable"), ("base_branch", ("gone", "", None), "base_unreadable"),
    ("read_tree", (boom, lambda *a: None, lambda *a: "x"), "tree_unreadable"), ("read_tree", (lambda *a: "e" * 40,), "tree_mismatch"),
    ("state_dir", (Path("/nowhere"),), "not_tested"), ("head_sha", ("", None, "x"), "evidence_unreadable"),
    ("project_id", ("", None), "evidence_unreadable"), ("pr_number", ("7", None, 0), "evidence_unreadable")])
def test_what_cannot_be_read_refuses(world, name, values, code):
    row(world)
    gates = [look(world, **{name: value}) for value in values]
    assert {gate["reason_code"] for gate in gates} == {code} and "private" not in str(gates)


@pytest.mark.parametrize("field", ["state", "run_id", "result_tree"])
def test_each_field_of_the_evidence_must_be_right(world, monkeypatch, field):
    good = dict(state="pass", run_id="a" * 32, result_tree=tree_of(world), reason=None)
    for value in ("missing", None, 1, "unknown", "PASS"):
        fields = {k: v for k, v in {**good, field: value}.items() if v != "missing"}
        monkeypatch.setattr(preflight.MergeResultStore, "evidence", lambda *a: SimpleNamespace(**fields))
        assert look(world)["reason_code"] == "evidence_unreadable", value


def test_no_run_a_moved_base_a_missing_commit_and_a_damaged_store(world):
    assert look(world)["reason_code"] == "not_tested"
    row(world)
    old, world.base = world.base, world.commit({"c.txt": "new\n"})
    gate = look(world)
    assert (gate["reason_code"], gate["evidence"]["state"]) == ("main_moved", "missing")
    assert all(text in gate["message"] for text in (old[:12], world.base[:12], "review stays valid"))
    row(world)
    world.git(world.tmp, "init", "-q", "bare")
    world.git(world.tmp / "bare", "remote", "add", "origin", str(world.origin))
    assert look(world, project_root=world.tmp / "bare")["verdict"] == "GO" and world.git(world.tmp / "bare", "for-each-ref") == ""
    with sqlite3.connect(world.state / "runtime_coordination.db") as conn:
        conn.execute("UPDATE merge_result_runs SET record_digest = NULL")
    assert look(world)["reason_code"] == "evidence_unreadable"
    (world.state / "runtime_coordination.db").write_text("no database")
    assert look(world)["reason_code"] == "evidence_unreadable"


def test_only_off_is_off(tmp_path, monkeypatch):
    monkeypatch.delenv(preflight.MODE_KEY, raising=False)
    assert preflight.read_mode(lambda: (tmp_path, "p1")) == ("off", "")
    for word in ("off", "enforce", "Enforce", "", "shadow", "odd"):
        monkeypatch.setenv(preflight.MODE_KEY, word)
        mode, note = preflight.read_mode(lambda: (tmp_path, "p1"))
        assert mode == ("off" if word == "off" else "enforce") and (f"unknown value {word!r}" in note) == (word not in ("off", "enforce"))
    monkeypatch.setattr(preflight.config_store_db, "make_db_resolver", lambda *a, **k: boom)
    for store, cause in ((lambda: (tmp_path, "p1"), "project_config_error"), (boom, "OSError")):
        mode, note = preflight.read_mode(store)
        assert mode == "enforce" and f"cannot be read ({cause})" in note
