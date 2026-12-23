"""AO-P: personal content reaches only Claude and local models, at the door and right before the start."""
import json
from dataclasses import replace
from pathlib import PurePosixPath
from unittest.mock import MagicMock

import pytest
from content_boundary_pin import pin_boundary
from test_dispatch_envelope_plan import _make_claude_plan, _make_provider_plan
from test_provider_switch_dispatch_path import (  # noqa: F401  (fixtures)
    Door, _legacy_ledger_lifecycle, harness_builder_admitted, make_spec, receipts, store, switch_file)

import content_class
import dispatch_envelope as env
import dispatch_worktree_isolation as isolation
from dispatch_internal import issue_permit
from dispatch_spec import DispatchPath, Provider
from env_scrub_patterns import DEFAULT_SCRUB_KEY_PATTERNS
from envelope_adapters_claude import _worker_extra_env
from subprocess_adapter import _child_env

SECRET = "sk-" + "a1B2" * 6
BOOM = MagicMock(side_effect=RuntimeError(f"/Personal/diary.md {SECRET}"))
DEEPSEEK = "https://api.deepseek.com/anthropic"


@pytest.fixture(autouse=True)
def boundary(tmp_path, monkeypatch, harness_builder_admitted):  # noqa: F811
    path = tmp_path / "boundary.json"
    pin_boundary(monkeypatch, path)
    monkeypatch.setattr(content_class, "_unconfigured_notice_given", False, raising=False)
    monkeypatch.delenv("ANTHROPIC_BASE_URL", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    path.write_text(json.dumps({
        "version": 1, "personal_roots": ["~/Personal", "~/Priv\u00e9", "~/Nguy\u1ec5n", "~/Strasse"], "client_roots": ["~/Client"],
        "client_project_ids": ["vnx-dev"], "provider_exceptions": {"vnx-dev": [p.value for p in Provider]}}))
    (tmp_path / "Personal").mkdir()
    return path


@pytest.mark.parametrize("provider", [p.value for p in Provider if p is not Provider.AUTO] + ["", "new", "Claude"])
def test_only_claude_and_local_models_get_personal_content(provider, tmp_path):
    allowed = provider in ("claude", "local-gemma")
    names = ("Personal", "personal", "PRIV\u00c9", "priv\u00e9", "Prive\u0301", "PRIVE\u0301", "Nguy\u00ea\u0303n", "Stra\u00dfe")
    spelled = [(f"read {home}/{name}/a.md", "x") for home in (tmp_path, "~", "$HOME", "${HOME}") for name in names]
    for text, path in (*spelled, ("clean", "Personal/a.md"), (None, "x")):
        refusal = content_class.personal_refusal(provider, text=text, paths=[tmp_path / path])
        assert (refusal is None) is allowed and (allowed or text is None or "class=personal" in refusal), ascii(text)
    assert content_class.personal_refusal(provider, text=f"read {tmp_path}/Client/a.md") is None


@pytest.mark.parametrize("content", ["{", '{"version": 2}', '{"version": 1, "personal_roots": "~/P"}', "chmod", "link"])
def test_a_boundary_file_that_cannot_be_used_refuses(content, boundary):
    if content == "link":
        boundary.unlink()
        boundary.symlink_to(boundary.parent / "gone.json")
    elif content == "chmod":
        boundary.chmod(0)
    else:
        boundary.write_text(content)
    assert "source=boundary_file_unusable" in content_class.personal_refusal("codex", text="clean")
    assert content_class.personal_refusal("claude", text="clean") is None


def test_no_boundary_file_allows_with_one_message(boundary, capsys):
    boundary.unlink()
    assert [content_class.personal_refusal("codex", text="clean") for _ in range(2)] == [None, None]
    assert capsys.readouterr().err.count("content boundary is not configured") == 1
    assert "check_failed" in content_class.personal_refusal("codex", text="clean", paths=(BOOM() for _ in "x"))


@pytest.mark.parametrize("case", ["text", "symlink", "root", "raises", "unresolved"])
def test_the_door_refuses_and_the_corrected_dispatch_fires(case, switch_file, store, tmp_path, monkeypatch, capsys, caplog):  # noqa: F811
    spec = make_spec(tmp_path, provider="deepseek-harness", model="deepseek-v4-pro")
    instruction, personal = tmp_path / "instruction.md", tmp_path / "Personal"
    clean, repo = instruction.read_text(), tmp_path / "repo"
    repo.mkdir()
    with monkeypatch.context() as patched:
        patched.setattr(isolation, "resolve_consumer_project_root", BOOM if case == "unresolved" else lambda: personal if case == "root" else repo)
        if case == "raises":
            patched.setattr(content_class, "classify_text", BOOM)
        if case == "symlink":
            (repo / "scripts").symlink_to(personal)
        instruction.write_text(clean + (f"\nRead {personal}/diary.md {SECRET}\n" if case == "text" else ""))
        assert Door().run(spec, dry_run=True) == 1 and receipts(store) == []
        assert (door := Door()).run(spec, dry_run=False) == 1 and not door.worker_started and not door.reachability.called
    [receipt], err = receipts(store), capsys.readouterr().err
    assert err.count("REJECT [content-class-provider]") == 2 and receipt["failure_class"] == "content_class_provider"
    assert not any(leak in err + caplog.text + json.dumps(receipt) for leak in (SECRET, "diary", str(personal)))
    instruction.write_text(clean)
    assert Door().run(spec, dry_run=False) == 0


@pytest.mark.parametrize("lane, base_url, via, refused", [
    ("plan", None, "text", True), ("codex", None, "text", True), ("plan", None, "raises", True), ("codex", None, "root", True),
    *((lane, url, via, bool(url)) for lane in ("claude-subprocess", "headless") for url in (None, DEEPSEEK)
      for via in ("text", "root", "path", "unresolved") if url or (lane, via) != ("headless", "unresolved")),  # its worktree needs a root
    ("headless", "https://proxy.example", "text", True), ("headless", "https://api.anthropic.com", "text", False)])
def test_the_envelope_checks_prompt_project_and_paths(lane, base_url, via, refused, tmp_path, monkeypatch, caplog):
    if base_url:
        monkeypatch.setenv("ANTHROPIC_BASE_URL", base_url)
    calls, created, repo = [], MagicMock(return_value=tmp_path / "wt"), tmp_path / "repo"
    def adapter(_self, first, *args, **_kwargs):
        calls.append(args[0] if args else first.instruction)
        return env._AdapterResult(returncode=0, completion_text="done", status="success")
    for cls in (env.ProviderAdapter, env.CodexAdapter, env.ClaudeSubprocessAdapter):
        monkeypatch.setattr(cls, "run", adapter)
    monkeypatch.setattr(isolation, "create_dispatch_worktree", created)
    monkeypatch.setattr(isolation, "remove_dispatch_worktree", MagicMock())
    monkeypatch.setattr(env, "_enforce_push_pr", lambda **kwargs: kwargs["result"])
    monkeypatch.setattr(env, "_prepare", lambda spec: f"{spec.instruction}\n{added}")
    plan = _make_claude_plan(tmp_path) if lane == "headless" else _make_provider_plan(tmp_path)
    repo.mkdir()
    for name in ("Personal", "Client"):
        added = f"{tmp_path}/{name}/diary.md {SECRET}" if via in ("text", "raises") else "Summarize it"
        folder, state, data = tmp_path / name, tmp_path / name / "state", tmp_path / name / "data"
        state.mkdir(parents=True), data.mkdir(), (repo / name).symlink_to(folder)
        with monkeypatch.context() as patched:
            broken = via if name == "Personal" else ""
            root = MagicMock(side_effect=RuntimeError("no root")) if broken == "unresolved" else lambda: folder if via == "root" else repo
            patched.setattr(isolation, "resolve_consumer_project_root", root)
            patched.setattr(content_class, "classify_text", BOOM if broken == "raises" else content_class.classify_text)
            if lane in ("codex", "claude-subprocess"):
                spec = env.EnvelopeSpec("d-1", "T1", "claude", "sonnet", "do it", None, None, state, data,
                                        dispatch_paths=(f"{name}:read",) if via == "path" else ())
                assert _child_env("d-1", _worker_extra_env(spec), DEFAULT_SCRUB_KEY_PATTERNS).get("ANTHROPIC_BASE_URL") == base_url
                result = env.run_envelope(spec, lane)
            else:
                plan = replace(plan, dispatch_paths=(DispatchPath(PurePosixPath(name)),) if via == "path" else ())
                result = (env.run_envelope_headless_plan if lane == "headless" else env.run_envelope_plan)(
                    plan, issue_permit(plan), state_dir=state, data_dir=data)
        if refused and name == "Personal":
            [receipt] = receipts(state)
            assert receipt["status"] == "failure" and receipt["failure_class"] == "content_class_provider"
            assert result.returncode == 1 and calls == [] and not created.called
            said = result.error + caplog.text + json.dumps(receipt) + result.report_path.read_text()
            assert SECRET not in said and "diary" not in said
        else:
            assert calls.pop().endswith(added) and calls == []
