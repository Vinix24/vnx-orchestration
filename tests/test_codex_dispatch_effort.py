"""A codex dispatch names ``gpt-6.3-astra`` and its reasoning effort. Names are invented; ``codex`` is a script."""
import json
from argparse import Namespace
from dataclasses import replace
from types import SimpleNamespace

import pytest

import codex_builder_argv as cba
import codex_review_argv as cra
import dispatch_cli
from content_boundary_pin import pin_boundary
from dispatch_plan import ExecutionPlan, Provider, Reject, compile_plan
from envelope_adapters_claude import CodexAdapter
from envelope_adapters_provider import ProviderAdapter
from provider_spawns import codex_spawn
from test_codex_builder_argv import built, linked, refused, spawn, start, world  # noqa: F401  linked and world are fixtures
from test_dispatch_plan import _healthy_snapshot, _make_vspec
from test_receipt_token_usage_normalized import _govern, _spec, datetime, store  # noqa: F401  store is a fixture
from test_receipt_v2_pr_b2_wiring import _run_emit_governance
from test_review_read_deny import gate_runner

ENV, MAX = "VNX_CODEX_DISPATCH_EFFORT", ["-c", 'model_reasoning_effort="max"']


@pytest.mark.parametrize("model, accepted", [("gpt-6.3-astra", True), ("gpt-6.9-astra", False)])
def test_the_door_accepts_the_registered_model_only(tmp_path, model, accepted):
    from providers.constraint_enforcer import check_constraints
    vspec = _make_vspec(provider=Provider.CODEX, model=model, tmp_path=tmp_path)
    verdicts = dispatch_cli._primary_constraint_verdicts(
        check_constraints, vspec, provider_value="codex", sub_provider=None, effective_model=model, via="cli")
    plan = compile_plan(vspec, replace(_healthy_snapshot(constraint_verdicts=verdicts), codex_builder_enabled=True))
    assert isinstance(plan, ExecutionPlan if accepted else Reject), plan
    assert plan.model == model if accepted else plan.code == "model-not-in-current-registry"


def launch(world, linked, monkeypatch, value, builder):  # noqa: F811
    pin_boundary(monkeypatch, world / "boundary.json")
    (world / "log").write_text("")
    monkeypatch.delenv(ENV, raising=False) if value is None else monkeypatch.setenv(ENV, value)
    result, calls = spawn(world, monkeypatch, linked, builder=builder, TMPDIR=str(world / "work/scratch"))
    record = world / "data/state/permission_records/T1_d-1.json"
    return result, [argv for argv, _ in calls], json.loads(record.read_text()) if record.exists() else None


@pytest.mark.parametrize("builder", [False, True])
def test_the_effort_is_in_the_command_the_result_and_the_record(world, linked, monkeypatch, builder):  # noqa: F811
    runs = {value: launch(world, linked, monkeypatch, value, builder) for value in (None, "", "max")}
    plain, empty, top = (calls[-1] for _, calls, _ in runs.values())
    at = plain.index("--model") + 2
    assert plain[0] == "exec" and plain == empty and not [a for a in plain if a.startswith("model_")]
    assert top == [*plain[:at], *MAX, *plain[at:]]
    for (result, _, record), name in zip(runs.values(), ("not_set", "not_set", "max")):
        assert (result.returncode, result.reasoning_effort, record["reasoning_effort"]) == (0, name, name)


@pytest.mark.parametrize("value", ["turbo", "ultra", "MAX ", "max ", " ", 'max"', "max\nlow", 'max" -c x="y'])
def test_another_value_starts_no_process(world, linked, monkeypatch, value):  # noqa: F811
    for builder in (False, True):
        result, calls, record = launch(world, linked, monkeypatch, value, builder)
        assert ENV in result.spawn_refused and repr(value) in result.spawn_refused and result.returncode == 1
        assert (calls, record, result.reasoning_effort) == ([], None, None)


def test_both_forms_accept_the_effort_once_and_no_other_option(world):  # noqa: F811
    assert start(world, "tight", [*built(world), *MAX])[-2:] == MAX
    here = world / "work/checkout"
    review = ["codex", "exec", "--json", "--sandbox", "read-only", *cra._closed_args(here)]
    assert cra.closed_review_argv([*review, *MAX], here)[-2:] == MAX
    for bad in (MAX * 2, ["-c", 'model_reasoning_effort="ultra"'], ["-c", "model_reasoning_effort=max"], ["-c", 'sandbox_mode="x"'],
                ["-c", "projects={}"], ["-c", f"permissions.{cba._PROFILE}.filesystem={{}}"]):
        assert refused(world, "tight", [*built(world), *bad]) == "the argv was not built for a builder"
        with pytest.raises(cra.ConnectorsNotClosed):
            cra.closed_review_argv([*review, *bad], here)
    with pytest.raises(cra.ConnectorsNotClosed):
        cra.closed_review_argv([*review, '--config=sandbox_mode="x"'], here)


def test_the_review_seat_uses_its_own_variable(monkeypatch):
    monkeypatch.setenv(ENV, "max")
    monkeypatch.setenv("VNX_CODEX_REVIEW_EFFORT", "low")
    command = gate_runner.GateRunner.__new__(gate_runner.GateRunner)._build_gate_cmd("codex_gate", "codex", {"model": "m"})
    assert [a for a in command if "effort" in a] == ['model_reasoning_effort="low"']


@pytest.mark.parametrize("effort", ["max", "not_set"])
@pytest.mark.parametrize("ended", [{}, {"error": "invented"}, {"timed_out": True}])
def test_every_receipt_names_the_effort(store, tmp_path, monkeypatch, effort, ended):  # noqa: F811
    spawned = codex_spawn.CodexSpawnResult(**{**dict(returncode=0, completion_text="done", events_written=1, session_id=None,
                                                     timed_out=False, reasoning_effort=effort), **ended})
    monkeypatch.setattr(codex_spawn, "spawn_codex", lambda **_: spawned)
    spec, now = _spec(store, "codex", "gpt-6.3-astra"), datetime(2027, 1, 1)
    assert CodexAdapter().run(spec).reasoning_effort == effort
    plan = SimpleNamespace(provider=Provider.CODEX, model=spec.model, dispatch_id="d-1", target_id="T1", role=None, deadline_seconds=9)
    _, path = _govern(spec, ProviderAdapter()._run_codex(plan, "p", event_writer=None, cwd=None, role_env={}), now, now)
    args = Namespace(dispatch_id="d-2", terminal_id="T1", instruction="p")
    assert _run_emit_governance(monkeypatch, tmp_path, args=args, result=spawned, provider="codex")[1][-1]["reasoning_effort"] == effort
    assert json.loads(path.read_text().splitlines()[-1])["reasoning_effort"] == effort
