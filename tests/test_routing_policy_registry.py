"""AG-2e: policy defaults resolve the worker registry's whole pair."""
import sys
from argparse import Namespace
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts/lib"))
import worker_registry
from routing_policy import decide_lane, load_lane_safety, load_routing_policy
from subprocess_dispatch import _build_cheap_lane_argv, _select_dispatch_path
from process_cleanup import _headless_lane_blocked

POLICY = ROOT / "scripts/lib/providers/routing_policy.yaml"
TASKS = [("unmatched", "medium", "default"), ("lint-narrow", "low", "simple-cleanup"),
         ("refactor", "medium", "refactor-code-default"), ("analysis", "medium", "review-analysis")]


@pytest.fixture
def registry_path(tmp_path, monkeypatch):
    monkeypatch.setattr(worker_registry, "resolve_project_root", lambda: tmp_path)
    path = tmp_path / ".vnx/vnx_workers.yaml"
    path.parent.mkdir()
    return path


@pytest.mark.parametrize("pair", [None, ("codex", "gpt-6-astra")])
@pytest.mark.parametrize("task,complexity,rule", TASKS)
def test_registry_pair_reaches_policy_and_dispatch(registry_path, pair, task, complexity, rule):
    if pair is not None:
        data = yaml.safe_load((ROOT / "scripts/lib/defaults/vnx_workers.default.yaml").read_text())
        data["pools"][0]["default_pair"] = dict(zip(("provider", "model"), pair))
        registry_path.write_text(yaml.safe_dump(data))
    resolved = worker_registry.resolve_worker(pool_id="default")
    provider, model = resolved["provider"], resolved["model"]
    assert (provider, model) == (pair or ("claude", "sonnet"))
    lane = f"{provider}/{model}"
    policy = load_routing_policy(POLICY)
    assert policy["default_lane"] == lane
    assert [r["lane"] for r in policy["rules"]] == [lane, lane, lane, "claude/opus"]
    decision = decide_lane(task, complexity, env={})
    assert (decision.lane, decision.rule_name) == (lane, rule)
    assert decide_lane("research", "high", env={}).lane == "claude/opus"
    cheap, effective = _select_dispatch_path(task, complexity, current_model="haiku",
                                           env={"VNX_ROUTING_POLICY_ENABLED": "1"})
    if provider == "claude":
        assert (cheap, effective) == (None, model)
    else:
        args = Namespace(terminal_id="T1", dispatch_id="registry-test", instruction="build",
                         model=effective, role="backend-developer", max_retries=0, gate="test")
        argv = _build_cheap_lane_argv(args, cheap)
        assert argv[argv.index("--provider") + 1] == provider
        assert argv[argv.index("--model") + 1] == model


@pytest.mark.parametrize("failure", ["unreadable", "malformed", "missing-workers", "null-workers",
                                     "wrong-workers", "unknown-version"])
def test_registry_failure_refuses_every_reader(registry_path, failure, caplog):
    if failure == "unreadable":
        registry_path.mkdir()  # A real OS read failure, even when tests run as root.
        error, reason = OSError, "vnx_workers.yaml"
    else:
        registry_path.write_text({
            "malformed": "workers: [",
            "missing-workers": "schema_version: 1\n",
            "null-workers": "schema_version: 1\nworkers: null\n",
            "wrong-workers": "schema_version: 1\nworkers: {}\n",
            "unknown-version": "schema_version: 99\nworkers: []\n",
        }[failure])
        error = yaml.YAMLError if failure == "malformed" else ValueError
        reason = "while parsing" if failure == "malformed" else "workers|schema_version"
    for read in (lambda: load_routing_policy(POLICY), load_lane_safety,
                 lambda: decide_lane("unmatched", env={}),
                 lambda: _select_dispatch_path("unmatched", env={"VNX_ROUTING_POLICY_ENABLED": "1"})):
        with pytest.raises(error, match=reason):
            read()
    assert _headless_lane_blocked() is True
    assert "policy/registry read failed" in caplog.text


@pytest.mark.parametrize("default", ["", "default_lane: null", "default_lane: []"])
def test_missing_or_malformed_default_refuses(tmp_path, default):
    path = tmp_path / "policy.yaml"
    path.write_text(f"version: 1\n{default}\n")
    with pytest.raises(ValueError, match="default_lane must be a non-empty lane"):
        load_routing_policy(path)


def test_explicit_lanes_do_not_require_registry(registry_path):
    registry_path.mkdir()
    policy = registry_path.parent / "policy.yaml"
    policy.write_text("version: 1\ndefault_lane: claude/opus\n")
    assert decide_lane("unmatched", policy_path=policy).lane == "claude/opus"


def test_missing_project_root_refuses(tmp_path, monkeypatch, caplog):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("VNX_CANONICAL_ROOT", raising=False)
    with pytest.raises(RuntimeError, match="Cannot resolve project root"):
        load_routing_policy(POLICY)
    assert _headless_lane_blocked() is True
    assert "Cannot resolve project root" in caplog.text


def test_legacy_colon_lane_with_model_slash_is_preserved():
    lane = "litellm:openrouter:vendor/model"
    args = Namespace(terminal_id="T1", dispatch_id="registry-test", instruction="build",
                     model="original", role="backend-developer", max_retries=0, gate="test")
    argv = _build_cheap_lane_argv(args, lane)
    assert argv[argv.index("--provider") + 1] == lane
    assert argv[argv.index("--model") + 1] == "original"
