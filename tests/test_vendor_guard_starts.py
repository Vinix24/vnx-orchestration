"""ADR-131 decision 7 (O3 part b): under one vendor no start of another vendor gets through."""
import re
import subprocess
from datetime import datetime, timezone

import pytest

import test_provider_switch_coverage as coverage
from test_provider_switch_dispatch_path import PROJECT, Door, make_spec, store  # noqa: F401
from test_vendor_policy import approve
import provider_access
import provider_switch as ps
from classifier_providers.haiku_provider import HaikuProvider
from provider_spawns import codex_spawn
from review_vendor import vendor_of
from subprocess_adapter import SubprocessAdapter

STARTS = (*ps.ENFORCED, *ps.VENDOR_GUARDED)
# These call no model: a version, a login, a list or a sandbox check. ``ring`` queues a line for a session a person started.
NO_MODEL = {f"scripts/lib/{key}" for key in (
    "adapters/codex_t0_activation.py:codex_cli_version", "claude_login.py:read", "harness_sandbox_proof.py:current_values",
    "codex_builder_argv.py:_prove", "codex_review_argv.py:_mcp_servers", "codex_review_argv.py:require_read_deny",
    "agent_message_bell.py:ring")} | {"vnx_cli/commands/doctor.py:_claude_cli_version"}


def single(state, vendor):
    approve(state, project=PROJECT, VNX_VENDORS="single", VNX_SINGLE_VENDOR=vendor)


def asked(key):
    """What the launch function hands to require(); a sample for a name that is only known at run time."""
    path, name = key.split(":")
    source = (coverage.REPO_ROOT / path).read_text(encoding="utf-8")
    first = re.search(r"provider_switch\.require\(\s*(.+?),", source[source.index(f"def {name.split('.')[-1]}("):])[1]
    named = re.search(r'^    name = "(.+)"', source, re.M)
    return {"self.name": named and named[1], "gate": "codex_gate"}.get(first, first.strip('"') if first[0] == '"' else "deepseek")


def test_every_launch_function_is_in_a_list_and_asks_before_it_starts(monkeypatch):
    monkeypatch.setattr(coverage, "PROVIDER_BINARIES", coverage.PROVIDER_BINARIES | {"claude", "codex"})
    monkeypatch.setattr(coverage, "_PROVIDER_CONTEXT_NAMES", coverage._PROVIDER_CONTEXT_NAMES | {"closed_review_argv", "_headless_head"})
    units, exempt = coverage.scan_tree(coverage.REPO_ROOT), {k: why for k, why in ps.EXEMPT.items() if "decision 2b" not in why}
    assert {key for key, unit in units.items() if unit.flagged and not coverage._exempt_reason(key, exempt)} <= {*STARTS, *NO_MODEL}
    assert [key for key in ps.VENDOR_GUARDED if not (units[key].flagged and units[key].requires_before_launch)] == []


@pytest.mark.parametrize("vendor", ["anthropic", "openai"])
def test_exactly_the_starts_of_the_vendor_get_through(store, monkeypatch, tmp_path, vendor):  # noqa: F811
    assert all(ps.decide(asked(key), consumer="t").allowed for key in STARTS)  # no row is multi
    single(store, vendor)
    monkeypatch.setenv("VNX_OVERRIDE_VENDORS", "multi")
    assert {k for k in STARTS if ps.decide(asked(k), consumer="t").allowed} == {k for k in STARTS if vendor_of(asked(k)) == vendor}
    approve(store, project=PROJECT, VNX_PROVIDER_ACCESS='{"openai": {"access": "subscription"}}')
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: pytest.fail(f"started {a}"))
    if vendor == "openai":
        assert "vendor_not_configured" in SubprocessAdapter().deliver("T1", "d1", instruction="x").failure_reason
        with pytest.raises(ps.ProviderDisabledError, match="vendor_not_configured"):
            HaikuProvider().classify("x")
    else:
        assert "vendor_not_configured" in codex_spawn._launch_codex_proc("x", "m", None, None)[1].spawn_refused
        found = provider_access.probe("openai", "m", project_id=PROJECT, state_dir=store, now=datetime.now(timezone.utc))
        assert found[:2] == ("refused", "vendor_not_configured")


@pytest.mark.parametrize("vendor, off, code", [(None, 0, None), (None, 1, "provider_switched_off"),
                                               ("openai", 0, "vendor_not_configured"), ("openai", 1, "provider_switched_off")])
def test_the_kill_switch_keeps_its_own_code(store, monkeypatch, vendor, off, code):  # noqa: F811
    monkeypatch.setenv("VNX_OVERRIDE_PROVIDER_KIMI", "off" if off else "on")
    if vendor:
        single(store, vendor)
    decision = ps.decide("kimi", consumer="t")
    assert (None if decision.allowed else decision.refusal_reason) == code


@pytest.mark.parametrize("vendor, provider, words", [
    ("anthropic", "kimi", "vendor_not_configured anthropic VNX_SINGLE_VENDOR"),
    ("openai", "auto", "vendor_not_configured openai VNX_SINGLE_VENDOR no provider"), (None, "claude", "vendors_unreadable")])
def test_the_door_refuses_and_leaves_nothing_behind(store, tmp_path, capsys, vendor, provider, words):  # noqa: F811
    single(store, vendor) if vendor else (store / "runtime_coordination.db").write_bytes(b"no database" * 99)
    before, door = sorted(store.parent.rglob("*")), Door()
    assert door.run(make_spec(tmp_path, provider=provider), dry_run=False) == 1
    err = capsys.readouterr().err
    assert all(word in err for word in words.split()), err
    assert not door.worker_started and sorted(store.parent.rglob("*")) == before
