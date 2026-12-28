"""AO-1a (ADR-117): which provider gets which work, at the door. Boundary file, registry and content stand in tmp_path."""
import json
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from content_boundary_pin import pin_boundary
from test_provider_switch_dispatch_path import Door, _legacy_ledger_lifecycle, make_spec, receipts, store, switch_file  # noqa: F401  (fixtures)

import content_class as cc
import dispatch_plan
from dispatch_spec import Provider

SECRET, KEY = "sk-" + "a1B2" * 6, "VNX_CONTENT_CLASS_OWN"
RULES = [{"provider": p, "classes": c, "decision": "B-20261222-0a1b2c3d"} for p, c in (("codex", ["own", "fabric"]), ("deepseek", ["fabric"]))]
CONTENT = {  # class: (project id, root, path, text), each signal on its own
    "personal": [("tool", "tool", "~/Personal/a:read", ""), ("tool", "Personal", "a", ""), ("tool", "tool", "a", "see ~/Personal/a.md")],
    "client": [("client-b", "tool", "a", ""), ("tool", "Straße", "a", ""), ("tool", "tool", "../Straße/a:read", ""),
               ("tool", "tool", "../client-b/a", ""), ("tool", "tool", "a", "see ~/Strasse/a.md")],
    "own": [("loose", "tool", "a", ""), ("tool", "loose", "a", ""), ("tool", "tool", "../notes/a", "")],
    "unknown": [(None, "tool", "a", ""), ("tool", None, "~/tool/a", "")], "fabric": [("tool", "tool", "a:read", "")]}
RULED = {"own": ("codex",), "fabric": ("codex", "deepseek-harness", "litellm:deepseek")}


@pytest.fixture(autouse=True)
def write(tmp_path, monkeypatch, temp_consumer_repo):
    for name in ("Personal", "Straße", "tool", "loose", "client-a", "client-b", ".vnx", temp_consumer_repo.name):
        (tmp_path / name).mkdir(exist_ok=True)
        (tmp_path / name / ".vnx-project-id").write_text("tool" if name == temp_consumer_repo.name else name)
    (tmp_path / ".vnx/projects.json").write_text(json.dumps({"projects": [{"project_id": "tool", "path": str(tmp_path / "tool")}]}))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("VNX_GLOBAL_CONFIG_FILE", str(tmp_path / "global.json"))
    monkeypatch.setattr(cc, "_unconfigured_notice_given", False)
    monkeypatch.setattr(dispatch_plan, "_provider_reject", lambda provider, *on: None)  # codex and deepseek as builder: only the content decides
    pin_boundary(monkeypatch, tmp_path / "boundary.json")
    def _write(**keys):
        (tmp_path / "boundary.json").write_text(json.dumps({
            "version": 1, "personal_roots": ["~/Personal"], "client_roots": ["~/Straße"], "client_project_ids": ["client-a", "client-b"],
            "provider_exceptions": {"client-a": ["deepseek"]}, "provider_work_rules": RULES, **keys}))
    _write()
    return _write


def ask(provider, project="tool", root="tool", path="a", text=""):
    return cc.work_refusal(provider, text=text, project_id=project, project_root=root and Path.home() / root, paths=[path])


@pytest.mark.parametrize("setting", ["observe", "refuse"])
@pytest.mark.parametrize("provider", [p.value for p in Provider] + ["", "new"])
def test_the_table(provider, setting, monkeypatch):
    monkeypatch.setenv(KEY, setting)
    for cls, signals in CONTENT.items():
        observed = setting == "observe" and cls not in ("client", "personal") and provider not in ("auto", "", "new")
        for signal in signals:
            said, allowed = ask(provider, *signal), observed or provider in ("claude", "local-gemma", *RULED.get(cls, ()))
            assert said is None if allowed else f"class={cls} " in said, (signal, said)


@pytest.mark.parametrize("keys", [{"provider_work_rules": bad} for bad in ([], None, [*RULES, {**RULES[0], "provider": "unresolved"}],
    [{**RULES[0], "classes": ["client"]}], [{**RULES[0], "x": 1}])] + [{k: v} for k in ("client_roots", "personal_roots", "client_project_ids") for v in (None, [1])])
def test_a_malformed_key_closes_every_outside_provider(keys, write):
    write(provider_class_rules=[{**RULES[0], "provider": "claude", "classes": ["own"], "projects": ["tool"]}], **keys)
    assert "boundary_file_unusable" in ask("codex") and ask("claude") is None
    assert cc.load_boundary().configured and cc.provider_may_read("claude", "own", "tool")


def test_no_file_allows_and_what_cannot_be_decided_refuses(tmp_path, monkeypatch, capsys):
    for target, name in ((cc, "classify_path"), (cc.secret_patterns, "mask")):
        with monkeypatch.context() as patched:
            patched.setattr(target, name, MagicMock(side_effect=RuntimeError(SECRET)))
            assert SECRET not in ask("codex", "client-b") and ask("claude") is None
    (tmp_path / ".vnx/projects.json").write_text("{")
    assert "check_failed" in ask("codex") and "check_failed" in ask("codex", root=None)
    (tmp_path / "boundary.json").unlink()
    assert [ask("codex", "client-b"), ask("kimi")] == [None, None] and capsys.readouterr().err.count("not configured") == 1


@pytest.mark.parametrize("provider, project, text, setting, rc, lines", [
    *((p, "tool", "~/Straße/a", s, 1, 0) for p in ("codex", "deepseek-harness") for s in ("observe", "refuse")),
    ("deepseek-harness", "tool", "", "refuse", 0, 0), ("codex", "loose", "", "refuse", 0, 0), ("deepseek-harness", "client-a", "", "refuse", 0, 0),
    ("codex", "client-a", "", "observe", 1, 0), ("deepseek-harness", "client-a", "~/Straße/a", "observe", 1, 0), ("deepseek-harness", "loose", "", "observe", 0, 1),
    ("deepseek-harness", "loose", "", "ledger", 0, 0), *(("deepseek-harness", "loose", "", s, 1, 0) for s in ("refuse", "Observe", "unreadable"))])
def test_the_door(provider, project, text, setting, rc, lines, switch_file, store, tmp_path, monkeypatch, capsys, caplog):  # noqa: F811
    monkeypatch.setenv(KEY, {"unreadable": "observe", "ledger": "observe"}.get(setting, setting))
    (tmp_path / "global.json").write_text("{" if setting == "unreadable" else '{"version": 1, "values": {}}')
    ledger = store / "content_class_observed.ndjson"
    (ledger if setting == "ledger" else tmp_path / "unused").mkdir()  # a directory cannot be appended to
    spec = make_spec(tmp_path, provider=provider, model="deepseek-v4-pro" if "deep" in provider else None, project_id=project)
    (tmp_path / "instruction.md").write_text(f"# Fix\n\nRole: backend-developer\n\n{text} {SECRET}\n")
    assert Door().run(spec, dry_run=True) == rc and not ledger.is_file() and receipts(store) == []
    assert (door := Door()).run(spec, dry_run=False) == rc and door.worker_started is (rc == 0)
    written, err = ledger.read_text() if ledger.is_file() else "", capsys.readouterr().err
    assert written.count("\n") == lines and err.count("REJECT [content-class-provider]") == 2 * rc and len(receipts(store)) == rc
    assert not any(leak in err + caplog.text + written + json.dumps(receipts(store), ensure_ascii=False) for leak in (SECRET, "Straße"))
    assert not lines or {"project_id": "loose", "class": "own", "provider_family": "deepseek", "source": "project_id"}.items() <= json.loads(written).items()
    assert caplog.text.count("content_class_observed: ") == (2 if setting == "ledger" or lines else 0)
