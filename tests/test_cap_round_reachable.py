"""B3-1 (OI-3197, OI-3199): the round a cap verdict grants can be fired from the CLI, and a parent that ran is refused."""
from __future__ import annotations

import json
import threading
import time
from argparse import Namespace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

import review_stack_support  # noqa: F401  (puts scripts/ and scripts/lib on sys.path)
from review_stack_support import BRANCH
from test_r2a_cap_tiebreaker import (  # noqa: F401  (fixtures + helpers of the cap suite)
    PID, PR, _answer, _capped, _cli, _clean_config_registry, _line, _vid, env, model,
)

PARENT = "dlv-0b48e01b02b9"
ROUND = f"{PARENT}-r2"


def _receipt(state_dir: Path, dispatch_id: str) -> None:
    with (state_dir / "t0_receipts.ndjson").open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"dispatch_id": dispatch_id, "status": "success"}) + "\n")


def _agent(root: Path) -> None:
    agent_dir = root / "examples" / "backend-developer"
    agent_dir.mkdir(parents=True, exist_ok=True)
    (agent_dir / "CLAUDE.md").write_text("# agent")
    (agent_dir / "config.yaml").write_text('governance_profile: minimal\ndefault_instruction: "Say hi"\n')


def _fire(root: Path, dispatch_id: str, **extra) -> int:
    from vnx_cli import _engine
    from vnx_cli.commands.dispatch_agent import vnx_dispatch_agent

    args = Namespace(
        agent="backend-developer", instruction=None, model="sonnet", project_dir=str(root), deadline_seconds=None,
        dispatch_id=dispatch_id, base_ref=None, work_ref=extra.get("work_ref"), pr_id=extra.get("pr_id"),
    )
    with patch.object(_engine, "engine_root", return_value=root), \
            patch.object(_engine, "derive_project_id", return_value=PID):
        return vnx_dispatch_agent(args)


@pytest.fixture
def door_run(env, monkeypatch):
    """The door's run step, replaced: it records each fire, checks the B3 plan, books receipt + consumption."""
    import dispatch_cli

    fired = []

    def run(spec_file, dry_run=False):
        spec = json.loads(Path(spec_file).read_text(encoding="utf-8"))
        capped = dispatch_cli._capped_prs_on_branch(env["state_dir"], spec["work_ref"], spec["dispatch_id"])
        fired.append((spec["dispatch_id"], spec["work_ref"], spec["pr_id"], [c.pr_number for c in capped]))
        time.sleep(0.2)
        _receipt(env["state_dir"], spec["dispatch_id"])
        _capped(env, _line("codex_gate", "d" * 40, "fail", 1, at=5, granted_by=_vid(env["cap_head"])))
        return 0

    monkeypatch.setattr(dispatch_cli, "run_dispatch", run)
    _agent(env["project_root"])
    return fired


class TestTheGrantedRoundIsReachable:
    def test_cap_verdict_then_dispatch_agent_fires_the_round_once_without_override(self, env, model, door_run, capsys):
        import dispatch_cli

        _capped(env)
        model["answers"].append(_answer("verkleinen", "split the parser out"))
        assert _cli("--for-dispatch", ROUND) == 0

        spec = SimpleNamespace(work_ref=BRANCH, dispatch_id="some-other-id")
        with patch.object(dispatch_cli, "_spec_is_writing", return_value=True):
            refused = dispatch_cli._check_b3_cap_verdict(spec, state_dir=env["state_dir"])
        assert refused.code == "b3-cap-reached" and f"dispatch id {ROUND}" in refused.message

        assert _fire(env["project_root"], ROUND, work_ref=BRANCH, pr_id="42") == 0
        assert door_run == [(ROUND, BRANCH, "42", [])], "the plan for the granted id names no capped PR"
        assert _fire(env["project_root"], ROUND, work_ref=BRANCH, pr_id="42") == 1
        assert len(door_run) == 1
        assert "already used (receipt)" in capsys.readouterr().err

    def test_two_overlapping_fires_of_one_id_stage_exactly_once(self, env, door_run):
        results = []
        barrier = threading.Barrier(2)

        def go():
            barrier.wait()
            results.append(_fire(env["project_root"], "dlv-aaaaaaaaaaaa", work_ref=BRANCH, pr_id="42"))

        threads = [threading.Thread(target=go) for _ in range(2)]
        [t.start() for t in threads]
        [t.join() for t in threads]

        assert sorted(results) == [0, 1]
        assert len(door_run) == 1

    def test_an_interrupted_stage_leaves_no_bundle_and_a_retry_is_allowed(self, env, door_run, monkeypatch):
        import dispatch_bridge

        monkeypatch.setattr(dispatch_bridge, "atomic_write_json", lambda *a, **k: (_ for _ in ()).throw(OSError("disk")))
        assert _fire(env["project_root"], "dlv-bbbbbbbbbbbb", work_ref=BRANCH) == 1
        assert not (env["state_dir"].parent / "dispatches" / "pending" / "dlv-bbbbbbbbbbbb").exists()
        monkeypatch.undo()
        assert door_run == []

    @pytest.mark.parametrize("bad", ["../x", "/abs/x", "a b", ""])
    def test_an_unsafe_id_is_refused_by_the_claim(self, env, bad):
        import dispatch_bridge

        with pytest.raises(ValueError):
            dispatch_bridge.claim_dispatch_id(bad, PID)

    def test_an_id_with_a_row_or_a_pending_bundle_is_refused(self, env, door_run):
        import sqlite3

        import dispatch_bridge

        conn = sqlite3.connect(str(env["state_dir"] / "runtime_coordination.db"))
        conn.execute("CREATE TABLE dispatches (project_id TEXT, dispatch_id TEXT, state TEXT)")
        conn.execute("INSERT INTO dispatches VALUES (?, ?, 'running')", (PID, "dlv-cccccccccccc"))
        conn.commit()
        conn.close()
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


class TestCapVerdictRefusesAParentThatRan:
    def test_a_parent_with_a_receipt_exits_2_names_the_round_and_records_nothing(self, env, model, capsys):
        import review_cap_verdicts

        _capped(env)
        _receipt(env["state_dir"], PARENT)
        model["answers"].append(_answer("verkleinen", "split"))

        assert _cli("--for-dispatch", PARENT) == 2
        assert f"--for-dispatch {ROUND}" in capsys.readouterr().err
        assert review_cap_verdicts.read_verdicts(env["state_dir"], PR) == ()
        assert model["instructions"] == []

    def test_the_next_free_round_skips_a_round_that_ran(self, env, model, capsys):
        _capped(env)
        _receipt(env["state_dir"], PARENT)
        _receipt(env["state_dir"], ROUND)

        assert _cli("--for-dispatch", PARENT) == 2
        assert f"--for-dispatch {PARENT}-r3" in capsys.readouterr().err

    def test_a_receipt_of_a_similar_id_does_not_count(self, env, model):
        _capped(env)
        _receipt(env["state_dir"], PARENT + "9")
        model["answers"].append(_answer("verkleinen", "split"))

        assert _cli("--for-dispatch", PARENT) == 0

    def test_an_unreadable_ledger_refuses(self, env, model, capsys):
        _capped(env)
        (env["state_dir"] / "t0_receipts.ndjson").mkdir()

        assert _cli("--for-dispatch", PARENT) == 2
        assert "receipt ledger" in capsys.readouterr().err


class TestStageTakesTheRefFlags:
    def test_base_work_and_pr_reach_the_spec(self, tmp_path, monkeypatch):
        import dispatch_bridge

        monkeypatch.setenv("VNX_PROJECT_ID", "p1")

        instruction = tmp_path / "i.md"
        instruction.write_text("do it")
        rc = dispatch_bridge.main([
            "stage", "--instruction", str(instruction), "--dispatch-id", "dlv-ffffffffffff", "--role",
            "backend-developer", "--slot", "T1", "--data-dir", str(tmp_path / "d"), "--base-ref", "origin/main",
            "--work-ref", BRANCH, "--pr-id", "42",
        ])
        spec = json.loads((tmp_path / "d" / "dispatches" / "pending" / "dlv-ffffffffffff" / "dispatch-spec.json").read_text())

        assert rc == 0
        assert (spec["base_ref"], spec["work_ref"], spec["pr_id"]) == ("origin/main", BRANCH, "42")
