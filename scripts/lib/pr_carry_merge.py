"""Step 4 of the pr-carry chain (ADR-127): book the review obligation, then merge when the project switched that on.

One call of the merge door, without a way past any gate, pinned to the accepted head. What cannot be read never merges."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import config_registry
import config_store_db
import gate_obligations
import pr_carry
import pr_carry_seats as seats
import pr_size_policy
from secret_patterns import mask

DOOR, RUNNER = (Path(__file__).resolve().parents[1] / name for name in ("pr_merge.py", "gate_obligation_runner.py"))
RUNNER_LIMIT_S, DOOR_LIMIT_S = 600.0, 2400.0  # the door itself may wait 600 seconds for its lock on main


def _run(ctx: pr_carry.Context, command: List[str], limit_s: float, *held: int) -> Tuple[Optional[int], str]:
    """``(exit code, stdout)``; no code when it did not run or ran over its limit. Only masked text goes to the log.
    The one override the door reads from the environment is taken out."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("VNX_OVERRIDE_B3")} | {"VNX_PROJECT_ROOT": str(ctx.root)}
    try:
        done = subprocess.run(command, cwd=str(ctx.root), env=env, stdin=subprocess.DEVNULL, capture_output=True,
                              text=True, errors="replace", timeout=limit_s, pass_fds=held)
    except (OSError, subprocess.TimeoutExpired) as exc:
        pr_carry.say("no_answer", f"{Path(command[1]).name}: {type(exc).__name__}")
        return None, ""
    print(mask(done.stdout)[-4000:], mask(done.stderr)[-4000:], sep="\n", file=sys.stderr, flush=True)
    return done.returncode, done.stdout


def _registered(ctx: pr_carry.Context) -> bool:
    """Would the door find a review obligation for this PR? The runner books it; the reader of the door decides."""
    code, _ = _run(ctx, [sys.executable, str(RUNNER), "--state-dir", str(ctx.state_dir), "--dispatch-prefix",
                         ctx.state["dispatch_id"], "--no-review", "--json"], RUNNER_LIMIT_S)
    try:  # 11: one in this scope is still open, which can be of another round
        return code in (0, 11) and bool(gate_obligations.declared_gates_for_pr(ctx.state_dir, ctx.state["pr"]))
    except (ValueError, OSError) as exc:
        pr_carry.say("obligation_unregistered", exc)
        return False


def _held_back(ctx: pr_carry.Context, base: Optional[str]) -> str:
    """Why this PR is T0's to merge, or ``""``. A switch, class, size or path that cannot be read is a reason."""
    project, about = ctx.state["project_id"], (ctx.state["pr"], ctx.state["head"], base, ctx.root)
    resolver = config_store_db.make_db_resolver(lambda _project: ctx.state_dir, raise_on_error=True)
    value, source = config_registry.resolve_with_source("VNX_PR_CARRY_MERGE", project, resolver, strict_resolver=True)
    if value != "1":
        pr_carry.say("merge_off", f"the switch in {source} is " + ("0" if value == "0" else "not 0 or 1, so off"))
        return "merge_off"
    try:
        risk = seats._evaluate(ctx, base).required.risk["risk_class"]
        measured = pr_size_policy.measure(*about)
        size = pr_size_policy.verdict(*about, project_id=project, resolver=resolver, state_dir=ctx.state_dir,
                                      measurer=lambda *_about: measured)
        launchd = any("launchd" in path.lower() or path.lower().endswith(".plist") for path in measured.paths)
    except Exception as exc:  # vnx-silent-except: whatever fails here is said and holds the merge back
        pr_carry.say("merge_unmeasured", f"{type(exc).__name__}: {exc}")
        return "merge_unmeasured"
    if risk in ("high", "critical"):
        return "class_high"
    if risk not in ("low", "medium") or not (size.waived or type(size.lines) is type(size.limit) is int):
        return "merge_unmeasured"
    plain = size.outcome == "GO" and not (size.waived or size.reason or size.errors or size.grant_point_id)
    if not plain or size.lines > size.limit:
        return "above_limit"
    return "launchd_path" if launchd else ""


def _answer(ctx: pr_carry.Context, said: str) -> Dict[str, Any]:
    """The object the door prints last, after its lines per gate; empty when it is not whole or about another PR."""
    try:
        body = json.loads("{" + f"\n{said}".rpartition("\n{\n")[2])
    except (ValueError, RecursionError):  # vnx-silent-except: no answer, and then the caller asks GitHub
        return {}
    return body if body.get("pr_number") == ctx.state["pr"] else {}


def _merged_on_head(ctx: pr_carry.Context) -> bool:
    """One read of the PR: is it merged on the pinned head? A read that fails is no yes."""
    code, said = _run(ctx, ["gh", "pr", "view", str(ctx.state["pr"]), "--json", "state,headRefOid"], 20)
    try:
        return code == 0 and [json.loads(said)[k] for k in ("state", "headRefOid")] == ["MERGED", ctx.state["head"]]
    except (ValueError, KeyError, TypeError):  # vnx-silent-except: ends in ``merge_unknown``
        return False


def step_merge(ctx: pr_carry.Context) -> pr_carry.Outcome:
    if not _registered(ctx):
        return seats._stop("obligation_unregistered")
    # the door inherits this lock: one that outlives its killed chain keeps the next chain from calling a second
    if (alone := pr_carry.lock(ctx.state_dir, ctx.state["pr"], ".door")) is None:
        return seats._stop("merge_unknown")
    stop, base = seats._read_pr(ctx)  # the runner took time: once more, right before ``ready`` or the merge
    if stop:
        return stop
    if held := _held_back(ctx, base):
        return pr_carry.Outcome(False, pr_carry.READY, None, {"reason": held})
    if not pr_carry.record_step(ctx, "merge", "calling", mark="door"):  # a merge no line announces is not started
        return seats._stop("ledger_unwritable")
    answer = _answer(ctx, _run(ctx, [sys.executable, str(DOOR), "--pr", str(ctx.state["pr"]), "--dispatch-id",
                                     ctx.state["dispatch_id"], "--head", ctx.state["head"], "--json"], DOOR_LIMIT_S, alone)[1])
    if answer.get("success") is True:
        proven = answer.get("receipt_ok") is True
        return pr_carry.Outcome(True, pr_carry.MERGED) if proven else seats._stop("merge_unrecorded")
    refused = answer.get("refused_by")
    if answer.get("success") is False and isinstance(refused, str) and refused:
        pr_carry.say("door_refused", answer.get("error"))
        return seats._stop("door_refused", gates=[seats._code_of(refused, "unnamed")])
    return seats._stop("merge_unrecorded" if _merged_on_head(ctx) else "merge_unknown")
