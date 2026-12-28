"""The ``merge_result`` preflight of the merge door (ADR-109 MR-3a): the gate, its mode and the door."""
import json
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / name) for name in ("scripts", "scripts/lib", "tests")]

import merge_preflight_merge_result as preflight  # noqa: E402
import merge_result_gate as mrg  # noqa: E402
import pr_merge  # noqa: E402
from append_receipt_internals.payload import _CHAIN_LINK_ENV_FIELDS  # noqa: E402
from test_merge_result_gate import world  # noqa: E402,F401
from test_pr_merge_door_permit import GO, PR, PR_DATA, SHA, _merged, _refusal, _run, door  # noqa: E402,F401
from test_pr_merge_main_gate import _lock_is_free, _lock_path  # noqa: E402

EXAMPLE = ROOT / "tests" / "data" / "merge_door_mode_off.json"  # recorded with the door before MR-3a
# Another value in every run, checkout or environment. The log lines of the config reader are left out for the same reason.
VOLATILE = {"timestamp", "integrity_sha256", "door_version", "published_at", "ingested_at", "outcome_id", "writer_sha", "actor_class",
            "merge_tree_unavailable"}


def plain(value):
    if isinstance(value, dict):
        return {k: "*" if k in VOLATILE else plain(v) for k, v in value.items()}
    if isinstance(value, str):
        return "\n".join(line for line in value.split("\n") if not line.startswith('{"code":'))
    return [plain(v) for v in value] if isinstance(value, list) else value


def off_example(door, capsys, tmp_path):
    seen = {}
    for name, merged, read in (("merged", True, _merged), ("refused", False, _refusal)):
        door.merge = lambda merged=merged: (merged, "" if merged else "closed")
        seen[name] = {"exit": _run(), "printed": plain([*capsys.readouterr()]), "receipt": plain(read(door))}
    pr_merge._run_review_gate = lambda pr, **k: (dict(GO, verdict="NO-GO", message="review"), {})  # the fixture restores it
    seen["json"] = {"exit": _run("--json", "--dry-run"), "printed": plain([*capsys.readouterr()])}
    return json.loads(json.dumps(seen).replace(SHA, "HEAD").replace(str(tmp_path), "TMP"))


def test_mode_off_leaves_output_and_receipts_as_they_were(door, capsys, monkeypatch, tmp_path):
    monkeypatch.setattr(pr_merge, "check_merge_result", lambda *a: pytest.fail("mode off looks at nothing"))
    for name, _field in _CHAIN_LINK_ENV_FIELDS:  # a builder's lane sets these and the receipt writer copies them
        monkeypatch.delenv(name, raising=False)
    assert off_example(door, capsys, tmp_path) == json.loads(EXAMPLE.read_text()) and not _lock_path(door).exists()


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


@pytest.fixture
def on(door, world, monkeypatch):
    monkeypatch.setenv(preflight.MODE_KEY, "Enforce")
    for name, value in {"resolve_merge_target": lambda root, **k: pr_merge.MergeTarget(project_root=world.root, repo="acme/widgets"),
                        "active_store": lambda: (world.state, "p1"), "_run_pr_size_gate": lambda *a: dict(GO),
                        "_run_ci_gate": lambda pr, **k: (dict(GO), dict(PR_DATA, headRefOid=world.head))}.items():
        monkeypatch.setattr(pr_merge, name, value)
    monkeypatch.setattr("forge_check_run._owner_repo_from_remote", lambda root: "acme/widgets")
    return door


def test_enforce_merges_a_tested_pair_under_the_lock(on, world):
    run_id, free = row(world), []
    assert _run("--dry-run") == 0 and not _lock_path(on).exists()
    on.merge = lambda: free.append(_lock_is_free(on)) or (True, "")
    assert _run() == 0 and free == [False] and len(on.of("POST")) == 1
    receipt = _merged(on)
    record = receipt["preflight_gates"][3]
    assert (receipt["merge_result"]["run_id"], receipt["merge_result"]["base_sha"]) == (run_id, world.base)
    assert (record["gate"], record["verdict"], record["mode"]) == ("merge_result", "GO", "enforce") and "'Enforce'" in record["mode_note"]


@pytest.mark.parametrize("waiting", [False, True])
def test_a_moved_main_refuses_without_a_permit_and_no_flag_opens_it(on, world, monkeypatch, waiting):
    row(world)
    pause = pr_merge._run_pause_gate

    def moving(*args, **again):  # it runs after the first look, and once more under the lock
        again or world.commit({"c.txt": "new\n"})
        return pause(*args, **again)

    monkeypatch.setattr(pr_merge, "_run_pause_gate", moving) if waiting else world.commit({"c.txt": "new\n"})
    assert _run("--override-reason", "please") == 1 and on.of("POST") == [] and on.receipts("pr_merged") == []
    receipt = _refusal(on)
    (record,) = [gate for gate in receipt["preflight_gates"] if gate["gate"] == "merge_result"]
    assert (receipt["refused_by"], record["reason_code"], receipt["merge_result"]["state"]) == ("merge_result", "main_moved", "missing")


def test_an_untested_pr_is_refused_in_a_dry_run_too_and_the_help_says_no_flag_opens_it(on, world, capsys):
    assert _run("--dry-run", "--override-reason", "please") == 1 and not _lock_path(on).exists()
    assert "vnx merge-result run 7" in "".join(capsys.readouterr())
    with pytest.raises(SystemExit):
        pr_merge.main(["--help"])
    assert "Never opens merge_result" in " ".join(capsys.readouterr().out.split())
    assert {f"scripts/lib/{name}.py" for name in ("merge_preflight_merge_result", "merge_result_gate", "merge_result_store")} <= set(
        pr_merge._DOOR_INTEGRITY_PATHS)


def test_a_gate_that_refuses_earlier_leaves_the_record_not_evaluated(on, monkeypatch):
    monkeypatch.setattr(pr_merge, "_run_review_gate", lambda pr, **k: (dict(GO, verdict="NO-GO", message="review"), {}))
    assert _run() == 1
    receipt = _refusal(on)
    record = receipt["preflight_gates"][3]
    assert (record["gate"], record["verdict"], record["mode"]) == ("merge_result", "not_evaluated", "enforce")
    assert "review" in record["message"] and "merge_result" not in receipt


def test_a_lost_record_is_not_told_as_mode_off(on, world, monkeypatch):
    row(world)
    ledger = pr_merge._preflight_ledger
    monkeypatch.setattr(pr_merge, "_merge_result_record", lambda evaluated: None)
    monkeypatch.setattr(pr_merge, "_preflight_ledger", lambda evaluated, **k: [r for r in ledger(evaluated, **k) if r["gate"] != "merge_result"])
    assert _run() == 1 and on.of("POST") == [] and _refusal(on)["refused_by"] == "door"
