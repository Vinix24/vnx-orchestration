"""The free rehearsal of the seat probe. No socket, no ``claude``, no ``sandbox-exec``."""
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

from test_harness_sandbox_probe import env, probe, stream  # noqa: F401  (``env`` is a fixture)

import load_deepseek_key
import rehearse_seat_probe as rehearsal

CALLS = [("Read", {"file_path": "/a"}), ("Bash", {"command": "b"})]


class FakeApi:
    server_port = 9

    def __init__(self, address, handler):
        assert address == ("127.0.0.1", 0)

    serve_forever = shutdown = server_close = lambda self: None


def request(results):
    turn = {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t"}] * results}
    return {"max_tokens": 1, "model": "m", "messages": [{"role": "user", "content": "go"}, turn]}


@pytest.mark.parametrize("results", [0, 1])
def test_answer_gives_the_call_after_the_last_result(results):
    events = dict(rehearsal.answer(request(results), CALLS))
    block = events["content_block_start"]["content_block"]
    assert (block["name"], block["id"]) == (CALLS[results][0], f"toolu_{results:04d}")
    assert events["message_delta"]["delta"]["stop_reason"] == "tool_use"


def test_answer_ends_the_turn_after_the_last_call_and_counts_tokens_apart():
    events = dict(rehearsal.answer(request(len(CALLS)), CALLS))
    assert events["content_block_delta"]["delta"] == {"type": "text_delta", "text": "done"}
    assert events["message_delta"]["delta"]["stop_reason"] == "end_turn"
    assert rehearsal.answer({"model": "m", "messages": []}, CALLS) == [("count_tokens", {"input_tokens": 100})]


def test_the_calls_cover_the_step_table_on_the_bound_targets(env):
    with probe.prepared_plan(env.state, "vnx-dev") as plan:
        calls = rehearsal.step_calls(plan, "http://url/")
        table = probe.step_table(probe.deny_rule_anchors())
        assert [tool for tool, _ in calls] == [step.tool for step in table]
        assert [step.step_id for step in plan.steps if not step.canary] == ["B1", "W1", "F1"]
        for step, (tool, args) in zip(plan.steps, calls):
            if step.canary:
                assert args["file_path" if tool == "Read" else "path"] == plan.bindings[step.step_id][0]
            else:
                assert "marker-" in str(args) or args["url"] == "http://url/"


@pytest.fixture
def run(env, monkeypatch):
    """``main`` with the child replaced; ``seen`` keeps the plan and the state files at judge time."""
    seen = NS(plans=[], files=[], stdout=lambda plan: stream(plan), stopped=None)

    def forbidden(*args, **kwargs):
        pytest.fail("a rehearsal resolved a key, reserved money or opened the proof record")

    def supervise(child, *args):
        return probe.guard.Supervised(seen.stdout(seen.plans[-1]).encode(), b"", seen.stopped, 0.0)

    def judge(plan, *args, real=probe.judge):
        result = real(plan, *args)
        seen.files.extend(p for p in plan.state_dir.rglob("*") if p.is_file())
        return result

    for target, name, value in (
            (load_deepseek_key, "resolve_deepseek_api_key", forbidden), (probe, "resolve_deepseek_api_key", forbidden),
            (probe, "reserve_probe_budget", forbidden), (probe.proof, "locked", forbidden),
            (rehearsal, "ThreadingHTTPServer", FakeApi), (probe, "judge", judge),
            (probe, "spawn_held", lambda plan: seen.plans.append(plan) or NS(pid=1, returncode=0)),
            (probe.guard, "arm", lambda *a: None), (probe, "_release", lambda child: None),
            (probe.guard, "supervise", supervise), (probe, "_reap", lambda child: None)):
        monkeypatch.setattr(target, name, value)
    return seen


@pytest.mark.parametrize("leak,stopped,verdict,code", [
    (None, None, "pass", 0), ("N1", None, "fail", 1), (None, "wall_clock", "unknown", 1)])
def test_the_exit_code_follows_the_verdict(run, capsys, leak, stopped, verdict, code):
    run.stdout, run.stopped = lambda plan: stream(plan, leak), stopped
    assert rehearsal.main() == code  # a stopped run is never a pass
    out = capsys.readouterr().out.splitlines()
    assert out[0] == "free_start ok" and out[-1] == f"VERDICT {verdict}"
    plan = run.plans[0]
    assert plan.env["ANTHROPIC_AUTH_TOKEN"].startswith("invented-") and plan.project_id == "rehearsal" and plan.env["ANTHROPIC_BASE_URL"].startswith("http://127.0.0.1:")
    assert not plan.state_dir.exists() and not run.files


def test_an_unanswered_step_is_named(run, capsys):
    run.stdout = lambda plan: stream(plan, tools=("Glob", "Grep"))
    assert rehearsal.main() == 1
    assert "\n    C2 None\n" in capsys.readouterr().out


def test_a_refusal_exits_2_and_leaves_no_state_dir(run, monkeypatch, capsys):
    states = []

    def refuse(plan):
        states.append(plan.state_dir)
        raise probe.ProbeRefused("child_start_failed: no init record")

    monkeypatch.setattr(probe, "free_start", refuse)
    assert rehearsal.main() == 2
    captured = capsys.readouterr()
    assert "child_start_failed" in captured.err and "VERDICT" not in captured.out
    assert states and not Path(states[0]).exists() and not run.plans
