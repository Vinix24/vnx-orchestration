"""AG-2c: the door and D4 share registry resolution; pins only check builders."""
from dataclasses import replace
from pathlib import Path
import subprocess
import sys

import pytest
import yaml

from test_worker_registry_ag2a2 import clean_terminal_env, project_config, registry, write_registry
from test_dispatch_plan import _make_spec, _make_vspec, _healthy_snapshot
from dispatch_cli import _override_gate_and_effective_model
from dispatch_plan import ModelPin, Reject, RuntimeSnapshot, _resolve_model, compile_plan
from dispatch_spec import Provider
from providers import provider_registry


# AG-2b: exercise real resolution and stop only at the external execution boundary.
from test_pool_worker_runner import queued_pair_runner
import headless_dispatch_daemon as daemon
import pool_worker_runner as pool_runner
from vnx_start_runtime import StartConfig, build_provider_command
from provider_adapter import AdapterResult
from adapters.claude_adapter import ClaudeAdapter
from adapters.codex_adapter import CodexAdapter


@pytest.fixture
def project(tmp_path, monkeypatch, clean_terminal_env):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("VNX_PROJECT_ROOT", str(tmp_path))
    data = yaml.safe_load((Path(registry.__file__).parent / "defaults/vnx_workers.default.yaml").read_text())
    for worker in data["workers"]:
        worker["model"] = "opus"
    write_registry(tmp_path, data)
    return tmp_path


@pytest.fixture(params=["door", "D4"])
def resolve(request, project):
    def run(spec):
        pins = {spec.target_slot: ModelPin("sonnet", "default")}
        if request.param == "door":
            verdicts, _, model = _override_gate_and_effective_model(spec, spec.provider == Provider.CLAUDE, pins)
            return model, verdicts
        warnings = []
        model = _resolve_model(spec, RuntimeSnapshot(model_pins=pins, repo_root=project),
                               spec.provider == Provider.CLAUDE, warnings)
        return model, warnings
    return run


@pytest.mark.parametrize("slot", ["T1", "T2", "T3", "pool"])
def test_registry_beats_pin(project, resolve, slot):
    spec = _make_spec(tmp_path=project, target_slot=slot)
    expected = registry.resolve_worker(None if slot == "pool" else slot, repo_root=project)
    assert resolve(spec)[0] == expected["model"] == "opus"


@pytest.mark.parametrize("model", ["sonnet", "haiku"])
def test_spec_wins(project, resolve, model):
    assert resolve(_make_spec(tmp_path=project, model=model))[0] == model


def test_env_wins(project, resolve, monkeypatch):
    monkeypatch.setenv("VNX_T1_MODEL", "haiku")
    assert resolve(_make_spec(tmp_path=project))[0] == "haiku"


@pytest.mark.parametrize("provider", [p for p in Provider if p != Provider.AUTO])
def test_provider_only(project, resolve, provider):
    spec = _make_spec(tmp_path=project, provider=provider)
    expected = "opus" if provider == Provider.CLAUDE else registry.resolve_worker(
        "T1", spec={"provider": provider.value}, repo_root=project)["model"]
    assert resolve(spec)[0] == expected


@pytest.mark.parametrize("failure", ["missing", "null", "malformed", "unknown", "unreadable", "provider", "yaml"])
def test_unresolved_provider_blocks(project, resolve, monkeypatch, failure):
    data = yaml.safe_load(Path(provider_registry._REGISTRY_PATH).read_text())
    cfg = data["providers"]["openai"]
    cfg.pop("default_model")
    if failure != "missing":
        cfg["default_model"] = {"null": None, "malformed": [], "unknown": "unknown", "unreadable": None, "provider": None, "yaml": None}[failure]
    if failure == "provider":
        del data["providers"]["openai"]
    path = project / "catalogue.yaml"
    path.write_text(yaml.safe_dump(data))
    if failure == "yaml":
        path.write_text("providers: [")
    if failure == "unreadable":
        path = project / "absent.yaml"
    monkeypatch.setattr(provider_registry, "_REGISTRY_PATH", path)
    model, verdicts = resolve(_make_spec(tmp_path=project, provider=Provider.CODEX))
    failure = model if isinstance(model, Reject) else next(v for v in verdicts if v.severity == "blocking")
    message = failure.reason if isinstance(failure, Reject) else failure.message
    assert all(value in message for value in ("T1", "codex", "openai"))
    assert isinstance(compile_plan(_make_vspec(tmp_path=project, provider=Provider.CODEX),
                                  replace(_healthy_snapshot(), repo_root=project)), Reject)


def test_pin_warning_keeps_registry_model(project):
    snapshot = replace(_healthy_snapshot(model_pins={"T1": ModelPin("sonnet", "default")}), repo_root=project)
    plan = compile_plan(_make_vspec(tmp_path=project), snapshot)
    assert plan.model == "opus"
    assert any("model-tier" in warning for warning in plan.warnings)


@pytest.mark.parametrize("contents", ["[", "null", "schema_version: 999", "unreadable"])
def test_bad_worker_registry_blocks(project, resolve, contents):
    path = project / ".vnx/vnx_workers.yaml"
    if contents == "unreadable":
        path.rename(path.with_suffix(".original"))
        path.mkdir()
    else:
        path.write_text(contents)
    model, verdicts = resolve(_make_spec(tmp_path=project))
    assert isinstance(model, Reject) or any(v.severity == "blocking" for v in verdicts)


def test_d4_preserves_door_checked_model(project):
    spec = _make_vspec(tmp_path=project)
    _, _, checked = _override_gate_and_effective_model(spec.spec, True, {})
    snapshot = replace(_healthy_snapshot(), effective_model=checked, repo_root=project)
    (project / ".vnx/vnx_workers.yaml").write_text("schema_version: 999")
    assert compile_plan(spec, snapshot).model == checked == "opus"


@pytest.fixture
def runtime_project(project):
    write_registry(project, yaml.safe_load(
        (Path(registry.__file__).parent / "defaults/vnx_workers.default.yaml").read_text()))
    return project


@pytest.fixture
def start_path(runtime_project, queued_pair_runner, monkeypatch):
    captured = []

    def execute(adapter, instruction, context):
        captured.append((adapter.name(), context["model"]))
        return AdapterResult("done", "", [], 0, 0, False, None, None, adapter.name(), context["model"])

    monkeypatch.setattr(ClaudeAdapter, "execute", execute)
    monkeypatch.setattr(CodexAdapter, "execute", execute)
    monkeypatch.setattr(pool_runner, "_deliver_claude", lambda *a, **k: captured.append(("claude", a[3])) or 0)
    monkeypatch.setattr(pool_runner, "_deliver_provider", lambda *a, **k: captured.append((a[0], a[4])) or 0)

    def run(path, terminal="T1", **kwargs):
        if path == "vnx_start_runtime":
            tc = StartConfig.from_env().terminals[terminal]
            return ("claude" if tc.provider == "claude_code" else tc.provider, tc.model)
        if path == "dispatch_prepare":
            from dispatch_prepare import prepare
            return prepare(instruction="build", dispatch_id="runtime-test")
        if path == "headless_dispatch_daemon":
            role = kwargs.pop("role", "reviewer")
            meta = daemon.DispatchMeta("runtime-test", terminal, None, role, "", "build")
            result = daemon._deliver(meta, runtime_project / "active.md", runtime_project / "state")
            assert result[0] is bool(captured)
        else:
            queued_pair_runner._queue("runtime-test")
            queued_pair_runner._bundle("runtime-test", target_profile=kwargs.pop("profile", {}))
            result = queued_pair_runner._run(**kwargs)
            assert result == (pool_runner.EXIT_OK if captured else pool_runner.EXIT_DELIVERY_FAILED)
        return captured[0] if captured else None
    return run


@pytest.mark.parametrize("path,terminal", [
    ("vnx_start_runtime", "T1"), ("vnx_start_runtime", "T2"), ("vnx_start_runtime", "T3"),
    ("headless_dispatch_daemon", "T1"), ("headless_dispatch_daemon", "T2"), ("pool_worker_runner", "pool"),
])
def test_runtime_pair_matches_door(runtime_project, start_path, path, terminal):
    expected = registry.resolve_worker(None if terminal == "pool" else terminal)
    spec = _make_vspec(tmp_path=runtime_project, target_slot=terminal)
    plan = compile_plan(spec, replace(_healthy_snapshot(), repo_root=runtime_project))
    assert (plan.provider.value, plan.model) == (expected["provider"], expected["model"])
    assert start_path(path, terminal) == ("claude", "sonnet")


@pytest.mark.parametrize("path", ["vnx_start_runtime", "headless_dispatch_daemon"])
def test_runtime_uses_project_pair(runtime_project, start_path, path):
    data = yaml.safe_load((runtime_project / ".vnx/vnx_workers.yaml").read_text())
    data["workers"][1].update(provider="codex", model="gpt-6-astra")
    write_registry(runtime_project, data)
    assert start_path(path) == ("codex", "gpt-6-astra")
    if path == "vnx_start_runtime":
        assert build_provider_command(StartConfig.from_env().terminals["T1"]) == "codex -m gpt-6-astra"


@pytest.mark.parametrize("path,terminal", [
    ("vnx_start_runtime", "T1"), ("vnx_start_runtime", "T2"), ("vnx_start_runtime", "T3"),
    ("headless_dispatch_daemon", "T1"), ("headless_dispatch_daemon", "T2"),
    ("headless_dispatch_daemon", "T3"), ("pool_worker_runner", "pool"), ("dispatch_prepare", "T1"),
    ("door", "T1"), ("door", "T2"), ("door", "T3"), ("door", "pool"),
])
@pytest.mark.parametrize("failure", ["missing", "invalid", "unreadable", "yaml", "null", "schema"])
def test_start_paths_refuse_without_registry(runtime_project, start_path, monkeypatch, caplog, path, terminal, failure):
    if path == "vnx_start_runtime":
        for other in {"T1", "T2", "T3"} - {terminal}:
            monkeypatch.setenv(f"VNX_{other}_MODEL", "sonnet")
    config = runtime_project / ".vnx/vnx_workers.yaml"
    if failure == "missing":
        config.rename(config.with_suffix(".removed"))
        monkeypatch.setattr(registry, "__file__", str(runtime_project / "worker_registry.py"))
    elif failure == "unreadable":
        config.rename(config.with_suffix(".removed"))
        config.mkdir()
    elif failure in {"yaml", "null", "schema"}:
        config.write_text({"yaml": "[", "null": "null", "schema": "schema_version: 99"}[failure])
    else:
        data = yaml.safe_load(config.read_text())
        for worker in data["workers"]:
            worker["model"] = "unknown-model"
        write_registry(runtime_project, data)
    reason = "worker_registry_missing" if failure == "missing" else ""
    if path == "dispatch_prepare":
        # prepare() takes the resolved pair from its caller: it never supplies a model.
        with pytest.raises(TypeError, match="model"):
            start_path(path)
        from dispatch_prepare import prepare
        for empty in (None, "", " "):
            with pytest.raises(ValueError, match="worker_model_unresolved"):
                prepare(instruction="build", dispatch_id="runtime-test", model=empty)
        assert "Prepare refused: worker_model_unresolved" in caplog.text
    elif path == "door":
        spec = _make_spec(tmp_path=runtime_project, target_slot=terminal)
        result = _resolve_model(spec, RuntimeSnapshot(repo_root=runtime_project), True, [])
        assert isinstance(result, Reject) and reason in result.reason
    else:
        if path == "vnx_start_runtime":
            with pytest.raises((ValueError, OSError, yaml.YAMLError), match=reason or None):
                start_path(path, terminal)
        else:
            assert start_path(path, terminal) is None
        assert any(r.levelname == "ERROR" and reason in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize("slot", ["T1", "T2", "T3", "pool"])
@pytest.mark.parametrize("provider", list(Provider))
def test_door_refuses_every_provider_without_registry(runtime_project, monkeypatch, slot, provider):
    config = runtime_project / ".vnx/vnx_workers.yaml"
    config.rename(config.with_suffix(".removed"))
    monkeypatch.setattr(registry, "__file__", str(runtime_project / "worker_registry.py"))
    for name in ("VNX_CODEX_MODEL", "VNX_KIMI_MODEL", "VNX_LITELLM_MODEL"):
        monkeypatch.delenv(name, raising=False)
    spec = _make_spec(tmp_path=runtime_project, target_slot=slot, provider=provider)
    verdicts, _, model = _override_gate_and_effective_model(spec, provider == Provider.CLAUDE, {})
    assert model == ""
    assert any(v.severity == "blocking" and "worker_registry_missing" in v.message for v in verdicts)
    plan = compile_plan(_make_vspec(tmp_path=runtime_project, target_slot=slot, provider=provider),
                        replace(_healthy_snapshot(), repo_root=runtime_project))
    assert isinstance(plan, Reject)


@pytest.mark.parametrize("selection", ["argument", "bundle", "ambiguous"])
def test_runtime_pool_selection(runtime_project, start_path, selection, caplog):
    data = yaml.safe_load((runtime_project / ".vnx/vnx_workers.yaml").read_text())
    data["pools"].append(dict(data["pools"][0], pool_id="other"))
    data["workers"][1].update(provider="codex", model="gpt-6-astra", pool_id="other")
    if selection == "ambiguous":
        data["workers"][1]["pool_id"] = "default"
    write_registry(runtime_project, data)
    kwargs = {"pool_id": "other"} if selection == "argument" else {"profile": {"pool_id": "other"}}
    if selection == "ambiguous":
        assert start_path("pool_worker_runner") is None
        assert "pool_default_ambiguous" in caplog.text
    else:
        assert start_path("pool_worker_runner", **kwargs) == ("codex", "gpt-6-astra")


@pytest.mark.parametrize("invalid", [False, True])
def test_daemon_resolves_reroute(runtime_project, start_path, monkeypatch, caplog, invalid):
    data = yaml.safe_load((runtime_project / ".vnx/vnx_workers.yaml").read_text())
    data["workers"][1].update(provider="codex", model="gpt-6-astra")
    data["workers"][2]["model"] = "unknown" if invalid else "haiku"
    write_registry(runtime_project, data)
    monkeypatch.setattr(daemon, "_is_terminal_headless", lambda t: t == "T2")
    monkeypatch.setattr(daemon, "_is_terminal_available", lambda *a: True)
    assert start_path("headless_dispatch_daemon", role="backend-developer") == (
        None if invalid else ("claude", "haiku"))
    if invalid:
        assert "worker_model_unknown" in caplog.text


def test_daemon_unavailable_adapter_does_not_change_provider(runtime_project, start_path, monkeypatch, caplog):
    monkeypatch.setenv("VNX_T1_PROVIDER", "codex")
    monkeypatch.setitem(sys.modules, "adapters", None)
    assert start_path("headless_dispatch_daemon") is None
    assert "Adapter unavailable for resolved provider codex" in caplog.text


def test_runtime_whole_pair_needs_no_registry(runtime_project, start_path, monkeypatch):
    config = runtime_project / ".vnx/vnx_workers.yaml"
    config.rename(config.with_suffix(".removed"))
    monkeypatch.setattr(registry, "__file__", str(runtime_project / "worker_registry.py"))
    assert start_path("pool_worker_runner", profile={"provider": "codex", "model": "gpt-6-astra"}) == (
        "codex", "gpt-6-astra")


def test_terminal_start_uses_stored_model(runtime_project, project_config, monkeypatch):
    monkeypatch.setenv("VNX_PROJECT_ID", "worker-project")
    tc = StartConfig.from_env().terminals["T1"]
    assert (tc.provider, tc.model) == ("kimi", "kimi-k3")


def test_daemon_execution_error_stays_visible(start_path, monkeypatch, caplog):
    def fail(*args):
        raise ValueError("execution refused")
    monkeypatch.setattr(ClaudeAdapter, "execute", fail)
    assert start_path("headless_dispatch_daemon") is None
    assert "execution refused" in caplog.text
