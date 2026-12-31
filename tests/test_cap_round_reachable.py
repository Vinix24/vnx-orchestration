"""B3-1a (OI-3197): `dispatch-agent --dispatch-id` claims the id atomically; `stage` takes the ref flags."""
from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from argparse import Namespace
from pathlib import Path

import pytest

from review_stack_support import BRANCH  # also puts scripts/ and scripts/lib on sys.path
from test_r2a_cap_tiebreaker import PID, _clean_config_registry, env, model  # noqa: F401  (cap-suite fixtures)


pytestmark = pytest.mark.usefixtures("git_ready")

def _pending(env, name: str) -> Path:
    return env["state_dir"].parent / "dispatches" / "pending" / name


def _stale(env, name: str, mark) -> Path:
    d = _pending(env, name)
    d.mkdir(parents=True)
    if mark is not None:
        (d / ".claim").write_text(mark)
    return d


def _fire(root: Path, dispatch_id: str) -> int:
    from vnx_cli import _engine
    from vnx_cli.commands.dispatch_agent import vnx_dispatch_agent

    args = Namespace(agent="backend-developer", instruction=None, model="sonnet", project_dir=str(root),
                     deadline_seconds=None, dispatch_id=dispatch_id, base_ref=None, work_ref=BRANCH, pr_id="42")
    return vnx_dispatch_agent(args)


def _patch_engine(monkeypatch, root: Path) -> None:
    """Patch once, in the calling thread: a patch made inside two racing threads saves a mock as the original."""
    from vnx_cli import _engine
    monkeypatch.setattr(_engine, "derive_project_id", lambda *a, **k: PID)
    monkeypatch.setattr(_engine, "engine_root", lambda *a, **k: root)


def _fire_twice(env, dispatch_id: str, monkeypatch) -> list:
    _patch_engine(monkeypatch, env["project_root"])
    barrier = threading.Barrier(2)
    with ThreadPoolExecutor(2) as pool:
        return sorted(pool.map(lambda _: (barrier.wait(), _fire(env["project_root"], dispatch_id))[1], range(2)))


@pytest.fixture
def door_run(env, monkeypatch):
    import dispatch_cli  # the door's run step is replaced: it records each fire and books a receipt
    fired = []

    def run(spec_file, dry_run=False):
        spec = json.loads(Path(spec_file).read_text(encoding="utf-8"))
        fired.append(spec["dispatch_id"])
        (env["state_dir"] / "t0_receipts.ndjson").write_text(json.dumps({"dispatch_id": spec["dispatch_id"]}) + "\n")
        return 0

    monkeypatch.setattr(dispatch_cli, "run_dispatch", run)
    agent = env["project_root"] / "examples" / "backend-developer"
    agent.mkdir(parents=True, exist_ok=True)
    (agent / "CLAUDE.md").write_text("# agent")
    (agent / "config.yaml").write_text('governance_profile: minimal\ndefault_instruction: "Say hi"\n')
    return fired


class TestDispatchIdIsClaimed:
    def test_two_overlapping_fires_of_one_id_stage_exactly_once(self, env, door_run, monkeypatch):
        assert _fire_twice(env, "dlv-aaaaaaaaaaaa", monkeypatch) == [0, 1]
        assert door_run == ["dlv-aaaaaaaaaaaa"]

    def test_an_interrupted_stage_leaves_no_bundle_and_a_retry_is_allowed(self, env, door_run, monkeypatch):
        import dispatch_bridge
        monkeypatch.setattr(dispatch_bridge, "atomic_write_json", lambda *a, **k: (_ for _ in ()).throw(OSError("disk")))
        _patch_engine(monkeypatch, env["project_root"])
        assert _fire(env["project_root"], "dlv-bbbbbbbbbbbb") == 1
        assert not _pending(env, "dlv-bbbbbbbbbbbb").exists()
        assert door_run == []

    @pytest.mark.parametrize("bad", ["../x", "/abs/x", ""])
    def test_an_unsafe_id_is_refused_by_the_claim(self, env, bad):
        import dispatch_bridge
        with pytest.raises(ValueError):
            dispatch_bridge.claim_dispatch_id(bad, PID)

    def test_an_id_with_a_row_or_a_pending_bundle_is_refused(self, env):
        import dispatch_bridge
        with sqlite3.connect(str(env["state_dir"] / "runtime_coordination.db")) as conn:
            conn.execute("CREATE TABLE dispatches (project_id TEXT, dispatch_id TEXT, state TEXT)")
            conn.execute("INSERT INTO dispatches VALUES (?, ?, 'running')", (PID, "dlv-cccccccccccc"))
        with pytest.raises(ValueError, match="row running"):
            dispatch_bridge.claim_dispatch_id("dlv-cccccccccccc", PID)
        dispatch_bridge.claim_dispatch_id("dlv-dddddddddddd", PID)
        with pytest.raises(ValueError, match="pending bundle"):
            dispatch_bridge.claim_dispatch_id("dlv-dddddddddddd", PID)
        assert dispatch_bridge.claim_dispatch_id("dlv-cccccccccccc-r2", PID).is_dir(), "a similar id is another id"

    def test_an_unreadable_receipt_ledger_refuses_the_claim(self, env):
        import dispatch_bridge
        (env["state_dir"] / "t0_receipts.ndjson").mkdir()
        with pytest.raises(ValueError, match="cannot tell"):
            dispatch_bridge.claim_dispatch_id("dlv-eeeeeeeeeeee", PID)

    def test_an_id_that_only_stands_in_a_damaged_line_is_refused(self, env):
        import dispatch_bridge
        (env["state_dir"] / "t0_receipts.ndjson").write_text('{"dispatch_id": "dlv-eeeeeeeeeeee", "sta\n')
        with pytest.raises(ValueError, match=r"already used \(receipt\)"):
            dispatch_bridge.claim_dispatch_id("dlv-eeeeeeeeeeee", PID)

    @pytest.mark.parametrize("lines, by_default, strict", [
        (['{"dispatch_id": "dlv-a"}'], True, True), (['{"dispatch_id": "dlv-ab"}', '{"dispatch_id": "x-dlv-a"}'], False, False),
        (['{"dispatch_id": "dlv-a", "sta'], True, False), (['{"dispatch_id": "dlv-a", "sta', '{"dispatch_id": "dlv-a"}'], True, True),
        (['{"dispatch_id": "dlv-b", "parent": "dlv-a"}', '["dlv-a"]', '{"dispatch_id": ["dlv-a"]}'], False, False), (None, False, False)])
    def test_what_counts_as_a_receipt_of_an_id(self, tmp_path, lines, by_default, strict):
        import dispatch_id_use
        if lines is not None:
            (tmp_path / "t0_receipts.ndjson").write_text("\n".join(lines))
        assert dispatch_id_use.has_receipt(tmp_path, "dlv-a") is dispatch_id_use.has_receipt(tmp_path, "dlv-a", corrupt_counts=True) is by_default
        assert dispatch_id_use.has_receipt(tmp_path, "dlv-a", corrupt_counts=False) is strict


class TestThePatchDoesNotLeak:
    def test_after_two_threaded_fires_the_engine_functions_are_the_originals(self, env, door_run):
        from vnx_cli import _engine
        original = (_engine.derive_project_id, _engine.engine_root)
        with pytest.MonkeyPatch.context() as mp:
            assert _fire_twice(env, "dlv-kkkkkkkkkkkk", mp) == [0, 1]
        assert (_engine.derive_project_id, _engine.engine_root) == original


class TestAStaleClaimIsTakenOver:
    def test_two_retries_over_a_claim_of_a_killed_call_stage_once(self, env, door_run, monkeypatch):
        _stale(env, "dlv-gggggggggggg", "99999999")
        assert _fire_twice(env, "dlv-gggggggggggg", monkeypatch) == [0, 1]
        assert door_run == ["dlv-gggggggggggg"]

    def test_two_takeovers_that_both_saw_the_dead_owner_leave_one_winner(self, env, monkeypatch):
        import dispatch_bridge
        _stale(env, "dlv-llllllllllll", "99999999")
        real = dispatch_bridge._claimer_is_dead
        barrier = threading.Barrier(2, timeout=1)

        def dead_seen_by_both(bundle_dir):
            answer = real(bundle_dir)
            try:
                # both observe the dead owner before either renames; the later one then renames only after
                # the first has re-claimed the dir (serialized by the lock: the barrier times out instead)
                if barrier.wait() == 1:
                    time.sleep(0.4)
            except threading.BrokenBarrierError:
                pass
            return answer

        monkeypatch.setattr(dispatch_bridge, "_claimer_is_dead", dead_seen_by_both)

        def claim(_):
            try:
                return dispatch_bridge.claim_dispatch_id("dlv-llllllllllll", PID)
            except ValueError as exc:
                return exc

        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(claim, range(2)))
        wins = [r for r in results if isinstance(r, Path)]
        losses = [r for r in results if isinstance(r, ValueError)]
        assert len(wins) == 1 and len(losses) == 1 and "claimed" in str(losses[0])
        assert (wins[0] / ".claim").read_text() == str(os.getpid())
        assert (wins[0].parent / ".dlv-llllllllllll.claim.lock").exists(), "the lock file stays"

    @pytest.mark.parametrize("mark", ["live-pid", "not-a-pid", None], ids=["live-pid", "not-a-pid", "no-marker"])
    def test_a_live_claimer_an_unreadable_marker_or_a_fresh_unmarked_dir_is_kept(self, env, mark):
        import dispatch_bridge
        if mark == "live-pid":
            mark = str(os.getpid())
        _stale(env, "dlv-hhhhhhhhhhhh", mark)
        with pytest.raises(ValueError, match="pending bundle"):
            dispatch_bridge.claim_dispatch_id("dlv-hhhhhhhhhhhh", PID)

    def test_a_dead_claim_with_a_spec_is_kept(self, env):
        import dispatch_bridge
        (_stale(env, "dlv-jjjjjjjjjjjj", "99999999") / "dispatch-spec.json").write_text("{}")
        with pytest.raises(ValueError, match="pending bundle"):
            dispatch_bridge.claim_dispatch_id("dlv-jjjjjjjjjjjj", PID)


def _old_unmarked_dir(parent: Path, name: str) -> Path:
    d = parent / name
    d.mkdir(parents=True)
    (d / "keep.txt").write_text("precious")
    old = time.time() - 3600
    os.utime(d, (old, old))
    return d


def _linked_pending(env, outside: Path) -> Path:
    pending = _pending(env, "x").parent
    pending.parent.mkdir(parents=True, exist_ok=True)
    if pending.exists():
        pending.rmdir()
    pending.symlink_to(outside, target_is_directory=True)
    return pending


class TestContainmentPrecedesEveryClaimMutation:
    def test_a_pending_root_linked_outside_is_refused_and_nothing_there_changes(self, env, tmp_path):
        import dispatch_bridge
        victim = _old_unmarked_dir(tmp_path / "outside", "dlv-mmmmmmmmmmmm")
        _linked_pending(env, victim.parent)
        with pytest.raises(ValueError, match="resolves outside data root"):
            dispatch_bridge.claim_dispatch_id(victim.name, PID)
        assert (victim / "keep.txt").read_text() == "precious"
        assert os.listdir(victim.parent) == [victim.name], "no lock file, no rename"

    def test_a_bundle_dir_linked_outside_is_refused(self, env, tmp_path):
        import dispatch_bridge
        victim = _old_unmarked_dir(tmp_path / "outside", "target")
        link = _pending(env, "dlv-nnnnnnnnnnnn")
        link.parent.mkdir(parents=True, exist_ok=True)
        link.symlink_to(victim, target_is_directory=True)
        with pytest.raises(ValueError, match="escapes pending root"):
            dispatch_bridge.claim_dispatch_id(link.name, PID)
        assert link.is_symlink() and os.listdir(victim) == ["keep.txt"]

    def test_a_bundle_dir_linked_inside_pending_is_not_taken_over(self, env):
        import dispatch_bridge
        other = _old_unmarked_dir(_pending(env, "x").parent, "dlv-oooooooooooo")
        link = other.with_name("dlv-pppppppppppp")
        link.symlink_to(other, target_is_directory=True)
        with pytest.raises(ValueError, match="pending bundle"):
            dispatch_bridge.claim_dispatch_id(link.name, PID)
        assert link.is_symlink() and (other / "keep.txt").exists()

    def test_a_lock_file_linked_outside_is_refused(self, env, tmp_path):
        import dispatch_bridge
        pending = _pending(env, "x").parent
        pending.mkdir(parents=True, exist_ok=True)
        (pending / ".dlv-qqqqqqqqqqqq.claim.lock").symlink_to(tmp_path / "planted")
        with pytest.raises(ValueError, match="escapes pending root"):
            dispatch_bridge.claim_dispatch_id("dlv-qqqqqqqqqqqq", PID)
        assert not (tmp_path / "planted").exists()

    @pytest.mark.parametrize("spec", [False, True], ids=["unstaged", "with-spec"])
    def test_release_of_a_linked_bundle_dir_deletes_nothing(self, env, tmp_path, caplog, spec):
        import dispatch_bridge
        victim = _old_unmarked_dir(tmp_path / "outside", "target")
        (victim / ".claim").write_text("1")
        if spec:
            (victim / "dispatch-spec.json").write_text("{}")
        before = sorted(os.listdir(victim))
        link = _pending(env, "dlv-rrrrrrrrrrrr")
        link.parent.mkdir(parents=True, exist_ok=True)
        link.symlink_to(victim, target_is_directory=True)
        dispatch_bridge.release_unstaged_claim(link)
        assert link.is_symlink() and sorted(os.listdir(victim)) == before
        assert "nothing deleted" in caplog.text

    def test_release_under_a_pending_root_linked_outside_deletes_nothing(self, env, tmp_path, caplog):
        import dispatch_bridge
        victim = _old_unmarked_dir(tmp_path / "outside", "dlv-ssssssssssss")
        pending = _linked_pending(env, victim.parent)
        dispatch_bridge.release_unstaged_claim(env["state_dir"].parent.resolve() / "dispatches/pending" / victim.name)
        assert (victim / "keep.txt").exists()
        assert "nothing deleted" in caplog.text


class TestStageTakesTheRefFlags:
    def test_base_work_and_pr_reach_the_spec(self, tmp_path, monkeypatch):
        import dispatch_bridge
        monkeypatch.setenv("VNX_PROJECT_ID", "p1")
        (tmp_path / "i.md").write_text("do it")
        rc = dispatch_bridge.main([
            "stage", "--instruction", str(tmp_path / "i.md"), "--dispatch-id", "dlv-ffffffffffff", "--role",
            "backend-developer", "--slot", "T1", "--data-dir", str(tmp_path / "d"), "--base-ref", "origin/main",
            "--work-ref", BRANCH, "--pr-id", "42",
        ])
        spec = json.loads((tmp_path / "d/dispatches/pending/dlv-ffffffffffff/dispatch-spec.json").read_text())

        assert rc == 0 and (spec["base_ref"], spec["work_ref"], spec["pr_id"]) == ("origin/main", BRANCH, "42")
