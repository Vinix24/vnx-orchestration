"""``vnx change list|show``: real stores in tmp_path, written by ``change_store``; results as the gate writers shape them."""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest
from review_seat_support import VNX_ROOT as ROOT, pin_review_stack

import change_store as cs

sys.path.insert(0, str(ROOT))
A, B, C, FIRST = "a" * 40, "b" * 40, "c" * 40, 900000001


def _open(state, project="proj-a", branch="work", title="a title", head=B):
    return cs.open_local_change(state, project, branch=branch, base_sha=A, head_sha=head, title=title)["change_number"]


def _tree(root):
    return {str(p.relative_to(root)): p.read_bytes() if p.is_file() else None for p in sorted(root.rglob("*"))}


@pytest.fixture
def desk(tmp_path, monkeypatch, capsys):
    pin_review_stack(monkeypatch, "codex_gate")
    state = tmp_path / "state"
    state.mkdir()
    for name, value in {"HOME": tmp_path, "VNX_STATE_DIR": state, "VNX_PROJECT_ID": "proj-a"}.items():
        monkeypatch.setenv(name, str(value))
    monkeypatch.chdir(tmp_path)

    def run(*argv):
        import change_cli
        capsys.readouterr()  # what the store writer said while the test filled the store
        try:
            code = change_cli.main(list(argv))
        except SystemExit as stop:
            code = stop.code
        return (code, *capsys.readouterr())
    run.state = state
    return run

def _result(state, number, head, **over):
    results = state / "review_gates" / "results"
    results.mkdir(parents=True, exist_ok=True)
    (report := state / "report.md").write_text("# Report\n")
    record = {"gate": "codex_gate", "pr_id": str(number), "pr_number": number, "branch": "work", "commit_sha": head,
              "status": "completed", "contract_hash": "h1", "report_path": str(report), "blocking_findings": [], **over}
    (results / f"pr-{number}-codex_gate.json").write_text(json.dumps(record))


def test_list_shows_each_state_counts_the_others_and_keeps_projects_apart(desk):
    assert desk("list")[:2] == (0, "No local changes.\n")
    first = _open(desk.state)
    cs.close_local_change(desk.state, "proj-a", first)
    _open(desk.state)
    _open(desk.state, "proj-ab", branch="other")
    out = desk("list")[1].splitlines()
    assert out == [f"L-2  open  work  {B[:9]}  a title", "1 more in another state (merged or closed)"]
    assert desk("list", "--state", "closed")[1] == f"L-1  closed  work  {B[:9]}  a title\n"
    assert desk("list", "--state", "merged")[1] == "No merged changes.\n"
    data = json.loads(desk("list", "--json")[1])
    assert (len(data["changes"]), data["others"], data["differences"]) == (1, 1, [])
    with sqlite3.connect(desk.state / "runtime_coordination.db") as conn:  # the writer refuses it, a file can hold it
        conn.execute("UPDATE local_changes SET title=?, state='unresolved' WHERE change_number=?", ("red\x1b[31m", first))
    assert desk("list")[1].splitlines()[0] == f"L-1  unresolved  work  {B[:9]}  red?[31m"


def test_show_gives_the_row_the_lines_and_the_verdict_for_this_head_only(desk):
    number = _open(desk.state)

    def verdict():
        return json.loads(desk("show", "L-1", "--json")[1])["verdicts"]

    assert verdict() == [{"seat": "codex_gate", "verdict": "none"}]
    _result(desk.state, number, B)
    assert verdict()[0]["verdict"] == "pass"
    _result(desk.state, number, B, blocking_findings=[{"message": "no"}])
    assert verdict()[0]["verdict"] == "fail"
    cs.move_head(desk.state, "proj-a", number, C)
    assert verdict()[0]["verdict"] == "other head"
    out = desk("show", str(number))[1]
    assert f"head_sha: {C}" in out and f"base_sha: {A}" in out and "codex_gate: other head" in out
    assert out.index(f"open, head {B[:9]}") < out.index(f"head {B[:9]} -> {C[:9]}")


def test_the_history_cuts_a_sha_and_no_other_value(desk):
    _open(desk.state, branch="dispatch/first")
    ledger = desk.state / cs.LEDGER
    line = json.loads(ledger.read_text())
    line["change"].update(branch="dispatch/second", title="another title", state="unresolved", base_sha=C)
    with ledger.open("a") as file:
        file.write(json.dumps(line) + "\n")
    assert (f"state open -> unresolved, base {A[:9]} -> {C[:9]}, branch dispatch/first -> dispatch/second, "
            "title a title -> another title\n") in desk("show", "L-1")[1]


def test_a_result_that_cannot_be_read_is_named_and_nothing_passes(desk):
    number = _open(desk.state)
    _result(desk.state, number, B)
    (desk.state / "review_gates" / "results" / f"pr-{number}-glm_gate.json").write_text("{torn")
    code, out, _ = desk("show", "L-1")
    assert code == 0 and "codex_gate: unreadable" in out and f"pr-{number}-glm_gate.json" in out


def test_a_row_and_a_line_that_differ_are_named_with_both_states_and_left_alone(desk):
    _open(desk.state)
    db = desk.state / "runtime_coordination.db"
    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE local_changes SET state='merged'")
    out = desk("list", "--state", "merged")[1]
    assert "L-1 differs from the ledger (row_differs_from_line): row merged, ledger open" in out
    with sqlite3.connect(db) as conn:
        conn.execute("DELETE FROM local_changes")
    assert "(line_without_row): row none, ledger open" in desk("list")[1]
    code, out, _ = desk("show", "L-1")
    assert code == 0 and "open, head" in out and "row none, ledger open" in out
    (desk.state / cs.LEDGER).unlink()
    with sqlite3.connect(db) as conn:
        conn.execute("INSERT INTO local_changes VALUES ('proj-a',900000001,'work',?,?,'t','open','now','x')", (A, B))
    assert json.loads(desk("list", "--json")[1])["differences"][0]["problem"] == "row_without_line"


@pytest.mark.parametrize("broken,code", [("runtime_coordination.db", "store_unreadable"), (cs.LEDGER, "ledger_unreadable")])
def test_what_cannot_be_read_is_one_line_and_exit_1(desk, broken, code):
    _open(desk.state)
    (desk.state / broken).write_bytes(b'{"source": "vnx_change_store", torn\n' * 99)
    for argv in (["list"], ["show", "L-1"]):
        got, out, err = desk(*argv)
        assert (got, out, err.count("\n")) == (1, "", 1) and code in err


def test_the_forms_of_a_number_and_wrong_arguments(desk):
    _open(desk.state)
    assert [desk("show", form)[0] for form in ("L-1", "l-1", "900000001")] == [0, 0, 0]
    code, _, err = desk("show", "L-2")
    assert code == 1 and err == "vnx change: unknown_change: this project has no L-2\n"
    for form in ("L-0", "L-12a", "12", "#12", "PR-12", "900000000"):
        assert desk("show", form)[0] == 2, form
    assert [desk(*argv)[0] for argv in (["merge", "L-1"], ["list", "--nope"], ["list", "--stat", "open"])] == [2, 2, 2]


def test_reading_changes_nothing_in_the_state_dir(desk):
    assert desk("list")[0] == 0 and desk("show", "L-1")[0] == 1 and _tree(desk.state) == {}
    number = _open(desk.state)
    _result(desk.state, number, B)
    before = _tree(desk.state)
    assert desk("list")[0] == 0 and desk("show", "L-1")[0] == 0
    assert _tree(desk.state) == before


def test_both_entries_give_the_same_answer(tmp_path):
    state = tmp_path / ".vnx-data" / "proj-a" / "state"
    state.mkdir(parents=True)
    (tmp_path / ".vnx-project-id").write_text("proj-a")
    _open(state)
    env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path), "TMPDIR": str(tmp_path), "PYTHONPATH": str(ROOT),
           "VNX_STATE_DIR": str(state), "VNX_PROJECT_ID": "proj-a"}
    said = [subprocess.run([*entry, "change", "list"], cwd=tmp_path, env=env, capture_output=True, text=True, timeout=120)
            for entry in ([sys.executable, "-m", "vnx_cli.main"], ["bash", str(ROOT / "bin" / "vnx")])]
    assert [(done.returncode, done.stdout) for done in said] == [(0, f"L-1  open  work  {B[:9]}  a title\n")] * 2, [
        done.stderr for done in said]
