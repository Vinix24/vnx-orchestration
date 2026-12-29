"""SV-4c: the crash sweep (orphan_sweep kind 4) for dispatch TMPDIRs a crashed close left behind.

The removal decision lands on the register as ``dispatch_tmp_removed`` before ``rmtree`` (ADR-005),
and a dir whose owner is unproven is never removed (the #3401 r3 blocker stays fixed).
"""
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "scripts" / "lib"))

import codex_review_argv  # noqa: E402
import dispatch_outcome_classifier  # noqa: E402
import dispatch_register  # noqa: E402
import orphan_sweep as osweep  # noqa: E402
import tmux_worktree  # noqa: E402
import worktree_location as wl  # noqa: E402
from test_orphan_sweep_worktree_pass import _git_repo  # noqa: E402

DID = "dlv-ccc333"
DAY = 24 * 3600
END = {"dispatch_id": DID, "event_type": "task_complete", "status": "success"}


def _key(monkeypatch, tmp_path, raw: str) -> None:
    monkeypatch.setenv("VNX_PROJECT_ID", "proj")
    monkeypatch.delenv("VNX_CURRENT_DISPATCH_ID", raising=False)
    monkeypatch.setattr(wl.config_runtime, "get",
                        lambda key, strict=False: raw if key == wl.DISPATCH_TMP_ROOT_KEY else None)
    monkeypatch.setattr(dispatch_register, "_resolve_central_data_dir", lambda pid: tmp_path / "central" / pid)
    (tmp_path / "repo").mkdir()


@pytest.fixture
def tmp_on(tmp_path, monkeypatch):
    """``VNX_DISPATCH_TMP_ROOT=<tmp>/vol/{project}``; returns this project's tmp root."""
    _key(monkeypatch, tmp_path, f"{tmp_path}/vol/{{project}}")
    (tmp_path / "vol" / "proj").mkdir(parents=True)
    return (tmp_path / "vol" / "proj").resolve()


@pytest.fixture
def shared_on(tmp_path, monkeypatch):
    """``VNX_DISPATCH_TMP_ROOT=<tmp>/shared`` without ``{project}``: every project's dirs side by side."""
    _key(monkeypatch, tmp_path, str(tmp_path / "shared"))
    (tmp_path / "shared").mkdir()
    return (tmp_path / "shared").resolve()


def _state(tmp_path, receipts: "list[dict] | None") -> Path:
    state = tmp_path / "data" / "state"
    state.mkdir(parents=True, exist_ok=True)
    if receipts is not None:
        (state / "t0_receipts.ndjson").write_text("".join(json.dumps(r) + "\n" for r in receipts))
    return state


def _mkdir(root: Path, did: str = DID, age: float = 0.0, owner: "str | None" = "proj") -> Path:
    d = root / did
    d.mkdir()
    (d / "scratch.txt").write_text("x")
    if owner is not None:
        (d / wl.TMP_OWNER_FILE).write_text(owner + "\n")
    if age:
        t = time.time() - age
        os.utime(d, (t, t))
    return d


def _registry(repo: Path, did: str, groups: "dict[int, list[int]]") -> None:
    path = repo / ".vnx-data" / "state" / "dispatch_pgids" / f"{did}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"dispatch_id": did, "groups": {str(k): v for k, v in groups.items()}}))


def _dead_group() -> int:
    proc = subprocess.Popen(["sleep", "0"], start_new_session=True)
    proc.wait(timeout=10)
    return proc.pid


def _sweep(tmp_path, *, dry_run=False, current=None):
    return osweep.sweep(repo_root=tmp_path / "repo", data_dir=tmp_path / "data", project_id="proj",
                        dry_run=dry_run, current_dispatch_id=current, pid_alive=lambda pid: False)


def _tmp_events(state: Path) -> "list[dict]":
    path = state / "dispatch_register.ndjson"
    if not path.exists():
        return []
    lines = [json.loads(line) for line in path.read_text().splitlines() if line.strip()]
    return [e for e in lines if e.get("event") == "dispatch_tmp_removed"]


def test_an_end_receipt_dir_is_removed_after_its_decision_is_on_the_register(tmp_on, tmp_path, monkeypatch):
    state = _state(tmp_path, [END])
    d = _mkdir(tmp_on)
    real_rmtree = shutil.rmtree
    seen = []

    def rmtree(path, *a, **k):
        seen.append([e["dispatch_id"] for e in _tmp_events(state)])
        return real_rmtree(path, *a, **k)

    monkeypatch.setattr(shutil, "rmtree", rmtree)
    res = _sweep(tmp_path)
    assert seen == [[DID]], "the register held the decision before rmtree ran"
    assert not d.exists()
    [ev] = res.tmp_removed
    assert ev["end"] == "end_receipt" and ev["owner"] == "proj" and ev["process_groups"] == "none_live"
    [event] = _tmp_events(state)
    extra = event["extra"]
    assert extra["path"] == str(d) and extra["end"] == "end_receipt" and extra["owner"] == "proj"
    assert extra["process_groups"] == "none_live" and "age_seconds" in extra
    assert res.to_dict()["tmp_removed"] == [ev]


def test_a_decision_that_is_not_recorded_keeps_the_dir(tmp_on, tmp_path, monkeypatch):
    _state(tmp_path, [END])
    d = _mkdir(tmp_on)
    monkeypatch.setattr(dispatch_register, "append_event", lambda *a, **k: False)
    res = _sweep(tmp_path)
    assert d.exists() and res.tmp_removed == []
    assert res.tmp_kept[0]["reason"] == "decision not recorded"


def test_dry_run_appends_nothing_and_removes_nothing(tmp_on, tmp_path):
    state = _state(tmp_path, [END])
    d = _mkdir(tmp_on)
    res = _sweep(tmp_path, dry_run=True)
    assert d.exists() and len(res.tmp_removed) == 1 and _tmp_events(state) == []


def test_shared_root_keeps_another_projects_unmarked_dir_for_the_same_id(shared_on, tmp_path):
    state = _state(tmp_path, [END])
    d = _mkdir(shared_on, owner=None)
    (d / "b_output.txt").write_text("project B")
    res = _sweep(tmp_path)
    assert d.exists() and (d / "b_output.txt").read_text() == "project B"
    assert not (d / wl.TMP_OWNER_FILE).exists()
    assert res.tmp_removed == [] and res.tmp_kept[0]["reason"].startswith("owner unproven")
    assert _tmp_events(state) == []


def test_shared_root_keeps_a_dir_another_project_marked(shared_on, tmp_path):
    _state(tmp_path, [END])
    d = _mkdir(shared_on, owner="projb")
    res = _sweep(tmp_path)
    assert d.exists() and res.tmp_kept[0]["reason"] == "owned by 'projb'"


def test_an_old_no_receipt_dir_without_a_process_record_is_kept(tmp_on, tmp_path):
    _state(tmp_path, [])
    d = _mkdir(tmp_on, age=DAY + 60)
    res = _sweep(tmp_path)
    assert d.exists() and res.tmp_kept[0]["reason"] == wl.NO_PROCESS_RECORD_REFUSAL


def test_an_old_no_receipt_dir_whose_recorded_groups_are_all_dead_is_removed(tmp_on, tmp_path):
    state = _state(tmp_path, [])
    d = _mkdir(tmp_on, age=DAY + 60)
    pgid = _dead_group()
    _registry((tmp_path / "repo").resolve(), DID, {pgid: [pgid]})
    res = _sweep(tmp_path)
    assert not d.exists()
    assert res.tmp_removed[0]["end"] == "older_than_24h_no_receipt"
    assert _tmp_events(state)[0]["extra"]["process_groups"] == "recorded_all_dead"


def test_an_old_no_receipt_dir_with_an_empty_record_is_kept(tmp_on, tmp_path):
    _state(tmp_path, [])
    d = _mkdir(tmp_on, age=DAY + 60)
    _registry((tmp_path / "repo").resolve(), DID, {})
    res = _sweep(tmp_path)
    assert d.exists() and res.tmp_kept[0]["reason"] == wl.NO_PROCESS_RECORD_REFUSAL


def test_a_live_group_keeps_the_dir_even_with_an_end_receipt(tmp_on, tmp_path):
    _state(tmp_path, [END])
    d = _mkdir(tmp_on)
    proc = subprocess.Popen(["sleep", "60"], start_new_session=True)
    try:
        _registry((tmp_path / "repo").resolve(), DID, {proc.pid: [proc.pid]})
        res = _sweep(tmp_path)
    finally:
        proc.kill()
        proc.wait(timeout=10)
    assert d.exists() and "process group" in res.tmp_kept[0]["reason"]


def test_a_young_or_non_final_dir_is_kept(tmp_on, tmp_path):
    _state(tmp_path, [{"dispatch_id": DID, "event_type": "task_started", "status": "running"}])
    d = _mkdir(tmp_on, age=3 * DAY)
    young = _mkdir(tmp_on, did="dlv-young1", age=60)
    res = _sweep(tmp_path)
    assert d.exists() and young.exists() and res.tmp_removed == []
    reasons = {k["dispatch_id"]: k["reason"] for k in res.tmp_kept}
    assert reasons == {DID: "receipts but no end receipt", "dlv-young1": "no end receipt and younger than 24 h"}


@pytest.mark.parametrize("ledger", ["directory", "missing"])
def test_an_unread_receipt_ledger_keeps_every_dir_with_one_error(tmp_on, tmp_path, ledger):
    state = _state(tmp_path, None)
    if ledger == "directory":
        (state / "t0_receipts.ndjson").mkdir()
    dirs = [_mkdir(tmp_on, age=3 * DAY), _mkdir(tmp_on, did="dlv-other2", age=3 * DAY)]
    res = _sweep(tmp_path)
    assert all(d.exists() for d in dirs) and res.tmp_removed == []
    assert len(res.tmp_kept) == 2 and all("unread" in k["reason"] for k in res.tmp_kept)
    assert len([e for e in res.errors if e.get("kind") == "tmp"]) == 1


def test_the_current_dispatch_the_review_scratch_and_symlinks_are_kept(tmp_on, tmp_path):
    _state(tmp_path, [END, {**END, "dispatch_id": wl.REVIEW_SCRATCH_ID}, {**END, "dispatch_id": "dlv-link1"}])
    d = _mkdir(tmp_on)
    scratch = _mkdir(tmp_on, did=wl.REVIEW_SCRATCH_ID)
    target = tmp_path / "elsewhere"
    target.mkdir()
    (tmp_on / "dlv-link1").symlink_to(target)
    res = _sweep(tmp_path, current=DID)
    assert d.exists() and scratch.exists() and target.exists() and res.tmp_removed == []
    reasons = {k["dispatch_id"]: k["reason"] for k in res.tmp_kept}
    assert reasons[DID] == "current dispatch, fenced off"
    assert "scratch" in reasons[wl.REVIEW_SCRATCH_ID] and "symlink" in reasons["dlv-link1"]


def test_with_the_key_unset_there_is_no_tmp_kind(tmp_on, tmp_path, monkeypatch):
    _state(tmp_path, [END])
    d = _mkdir(tmp_on)
    monkeypatch.setattr(wl.config_runtime, "get", lambda key, strict=False: None)
    res = _sweep(tmp_path)
    assert d.exists() and res.tmp_removed == [] and res.tmp_kept == []


def test_the_review_scratch_name_matches_the_codex_scratch_parent():
    # conftest stubs default_scratch_parent for every test, so the literal is read from the source
    source = Path(codex_review_argv.__file__).read_text(encoding="utf-8")
    [name] = re.findall(r'dispatch_tmp_dir\(project_id or "default", "([^"]+)"\)', source)
    assert name == wl.REVIEW_SCRATCH_ID


def test_load_receipts_index_keeps_its_default_for_other_callers(tmp_path):
    assert dispatch_outcome_classifier.load_receipts_index(tmp_path) == {}
    with pytest.raises(OSError):
        dispatch_outcome_classifier.load_receipts_index(tmp_path, strict=True)


def test_the_register_accepts_the_event(tmp_path, monkeypatch):
    monkeypatch.setattr(dispatch_register, "_resolve_central_data_dir", lambda pid: tmp_path / "central" / pid)
    assert "dispatch_tmp_removed" in dispatch_register.VALID_EVENTS
    assert dispatch_register.append_event("dispatch_tmp_removed", dispatch_id=DID, extra={"path": "/x"},
                                          project_id="proj", state_dir=tmp_path)



def _crashed(tmp_on, tmp_path) -> "tuple[Path, Path]":
    """A worktree and an old tmp dir of one dispatch, without any receipt."""
    _state(tmp_path, [])
    (tmp_path / "repo").rmdir()
    _git_repo(tmp_path).rename(tmp_path / "repo")
    wt = tmux_worktree.allocate(DID, repo_root=(tmp_path / "repo").resolve()).path
    return wt, _mkdir(tmp_on, age=DAY + 60)


def _dead_record(tmp_path) -> None:
    pgid = _dead_group()
    _registry((tmp_path / "repo").resolve(), DID, {pgid: [pgid]})


def test_one_run_removes_the_worktree_and_the_dir_of_a_crashed_dispatch(tmp_on, tmp_path):
    wt, d = _crashed(tmp_on, tmp_path)
    _dead_record(tmp_path)
    dry = _sweep(tmp_path, dry_run=True)
    assert wt.exists() and d.exists() and len(dry.tmp_removed) == 1
    res = _sweep(tmp_path)
    assert not wt.exists() and not d.exists(), res.tmp_kept
    [event] = _tmp_events(tmp_path / "data" / "state")
    assert event["extra"]["process_groups"] == "recorded_all_dead"
    again = _sweep(tmp_path)
    assert again.worktrees_removed == again.tmp_removed == again.errors == []
    assert len(_tmp_events(tmp_path / "data" / "state")) == 1


@pytest.mark.parametrize("in_flight", [True, False])
def test_a_living_process_keeps_the_dir(tmp_on, tmp_path, in_flight):
    """In flight on the register the worktree stays too; unknown to it, kind 2 kills and reaps."""
    wt, d = _crashed(tmp_on, tmp_path)
    if in_flight:
        (tmp_path / "data" / "state" / "dispatch_register.ndjson").write_text(
            json.dumps({"event": "dispatch_created", "dispatch_id": DID}) + "\n")
    proc = subprocess.Popen(["sleep", "60"], start_new_session=True)
    # Collect it as soon as the reap kills it: a zombie would keep its group alive.
    threading.Thread(target=proc.wait, daemon=True).start()
    try:
        _registry((tmp_path / "repo").resolve(), DID, {proc.pid: [proc.pid]})
        res = _sweep(tmp_path)
    finally:
        proc.kill()
        proc.wait(timeout=10)
    assert d.exists() and res.tmp_removed == [] and wt.exists() is in_flight


def test_a_dirty_worktree_keeps_the_dir_of_a_crashed_dispatch(tmp_on, tmp_path):
    """The preserved worktree keeps its tmp dir: it may hold what the uncommitted work needs."""
    wt, d = _crashed(tmp_on, tmp_path)
    (wt / "uncommitted.txt").write_text("work")
    _dead_record(tmp_path)
    res = _sweep(tmp_path)
    assert wt.exists() and d.exists()
    assert res.tmp_kept[0]["reason"] == "no end receipt and its dirty worktree is kept"


def test_an_unread_process_record_is_no_proof_of_death(tmp_path, monkeypatch, caplog):
    import dispatch_process_registry

    def unread(*a, **k):
        raise OSError("record unread")

    monkeypatch.setattr(dispatch_process_registry, "live_process_groups", unread)
    assert osweep._proven_dead(DID, tmp_path) is False
    assert "record unread" in caplog.text


def test_a_missing_process_record_is_no_proof_of_death(tmp_path):
    assert osweep._proven_dead(DID, tmp_path) is False
