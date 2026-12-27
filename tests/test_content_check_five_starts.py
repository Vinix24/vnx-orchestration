"""ADR-117, OI-3703: the five starts outside the door ask the content check first. Every provider is a stand-in."""
import json
import logging
from types import SimpleNamespace

import pytest

import classifier_providers
import content_class
import dispatch_worktree_isolation
import headless_dispatch_daemon as daemon
import receipt_classifier
import scout_prepass
import vnx_tagger
from content_boundary_pin import pin_boundary
from subprocess_dispatch_internals import delivery

PROJECT = "proj-a"


class StandIn:
    name = "deepseek"

    def __init__(self):
        self.got = []

    def is_available(self):
        return True

    def classify(self, prompt, **_):
        self.got.append(prompt)
        return SimpleNamespace(error="stand-in", parsed_json=None, raw_response="", cost_usd=None,
                               latency_ms=0, extra={})


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    boundary = tmp_path / "boundary.json"
    boundary.write_text(json.dumps({
        "version": 1, "client_roots": [str(tmp_path / "clients")], "personal_roots": [str(tmp_path / "private")]}))
    pin_boundary(monkeypatch, boundary)
    monkeypatch.setattr(content_class, "_own_work_refused", lambda project_id: False)
    (tmp_path / "work").mkdir()
    (tmp_path / "work" / ".vnx-project-id").write_text(PROJECT)
    state = tmp_path / ".vnx-data" / PROJECT / "state"
    state.mkdir(parents=True)
    monkeypatch.setenv("VNX_STATE_DIR", str(state))
    monkeypatch.setattr(dispatch_worktree_isolation, "resolve_consumer_project_root", lambda: tmp_path / "work")
    return SimpleNamespace(root=tmp_path, state=state, boundary=boundary)


@pytest.fixture
def stand_in(monkeypatch):
    provider = StandIn()
    monkeypatch.setattr(classifier_providers, "get_provider", lambda *a, **k: provider)
    monkeypatch.setattr(receipt_classifier, "get_provider", lambda *a, **k: provider)
    return provider


def _scout(home, text, monkeypatch):
    scout_prepass._invoke_scout_model(text, "deepseek", PROJECT)


def _classifier(home, text, monkeypatch):
    receipt_classifier._run_classification([{"dispatch_id": "d-1", "summary": text}], batch=False)


def _tagger(home, text, monkeypatch):
    vnx_tagger._llm_tags_with_cost(text, enabled_override=True, project_id=PROJECT)


def _daemon(home, text, monkeypatch, provider):
    meta = daemon.DispatchMeta("d-1", "T1", "A", None, None, text)
    assert daemon._execute_adapter(provider, meta, "T1", "sonnet", home.state) is False


def _t1(home, text, monkeypatch, provider):
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://api.deepseek.com/anthropic")
    if delivery._content_refused_spawn(text, "sonnet", "d-1", None) is None:
        provider.classify(text)


ROUTES = [_scout, _classifier, _tagger, _daemon, _t1]


def _run(route, home, text, monkeypatch, provider):
    if route is _daemon:
        provider.execute = lambda instruction, context: (provider.classify(instruction),
                                                         SimpleNamespace(status="failed"))[1]
    extra = (provider,) if route in (_daemon, _t1) else ()
    route(home, text, monkeypatch, *extra)


def _written(root):
    return "".join(p.read_text(errors="replace") for p in root.rglob("*") if p.is_file() and p.name != "boundary.json")


@pytest.mark.parametrize("folder", ["clients", "private"])
@pytest.mark.parametrize("route", ROUTES)
def test_restricted_text_never_reaches_the_provider(route, folder, home, stand_in, monkeypatch, caplog):
    text = f"summarise zebrafinch in {home.root / folder / 'acme' / 'notes.md'}"
    with caplog.at_level(logging.DEBUG):
        _run(route, home, text, monkeypatch, stand_in)
    assert stand_in.got == []
    assert any(r.levelno >= logging.WARNING and "content_class_provider" in r.getMessage() for r in caplog.records)
    assert "zebrafinch" not in caplog.text and "zebrafinch" not in _written(home.root)


@pytest.mark.parametrize("route", ROUTES)
def test_neutral_own_text_reaches_the_provider(route, home, stand_in, monkeypatch):
    _run(route, home, "rank the parser helpers", monkeypatch, stand_in)
    assert len(stand_in.got) == 1 and "rank the parser helpers" in stand_in.got[0]


@pytest.mark.parametrize("route", ROUTES)
def test_broken_boundary_refuses_an_outside_provider(route, home, stand_in, monkeypatch):
    home.boundary.write_text("{")
    _run(route, home, "rank the parser helpers", monkeypatch, stand_in)
    assert stand_in.got == []


def test_refused_t1_spawn_is_a_failure(home, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://api.deepseek.com/anthropic")
    result = delivery._content_refused_spawn(f"{home.root}/clients/x", "sonnet", "d-1", None)
    assert (result.returncode, result.spawn_refused) == (1, "content_class_provider")


def test_claude_dispatch_with_client_text_goes_on_without_the_sketch(home, stand_in, monkeypatch):
    monkeypatch.setattr(scout_prepass, "scout_prepass_enabled", lambda: True)
    monkeypatch.setattr(scout_prepass, "_scout_provider_name", lambda: "deepseek")
    monkeypatch.setattr(scout_prepass, "_candidate_refs", lambda paths, text: ["scripts/a.py:1-2"])
    before = scout_prepass.SCOUT_CONTENT_SKIPS["count"]
    assert scout_prepass.maybe_run_scout(
        dispatch_id="d-1", instruction_text=f"Fix the report in {home.root}/clients/acme for the next round.",
        dispatch_paths=["scripts/a.py"], state_dir=home.state, lane="claude_tmux") is None
    assert stand_in.got == [] and scout_prepass.SCOUT_CONTENT_SKIPS["count"] == before + 1
