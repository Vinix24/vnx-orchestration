"""Content check before a review start (ADR-117 decision 3). Folders are invented; no process starts."""
import contextlib, io, json, subprocess, sys, unicodedata
from pathlib import Path

import pytest

sys.path[:0] = [str(LIB := Path(__file__).resolve().parents[1] / "scripts/lib"), str(LIB.parent)]
import claude_gate_lane, content_class, deliberation_panel, gate_recorder, gate_runner, governed_lane, plan_gate_panel, provider_dispatch, provider_switch
from content_boundary_pin import pin_boundary
from gate_request_handler import GateRequestHandlerMixin

REASON, SECRET, CANARY, CHILDREN = "content_class_provider", "sk-" + "a1B2" * 6, "canary" + "7Q" * 8, []
IDENTIFIERS = {**provider_switch._EXACT, "auto": "unresolved", "brand-new": "unknown"}
BROKEN = {"{": "not valid JSON", '{"version": 2}': "unsupported version", "\xff": "cannot be read", **{
    json.dumps({"version": 1, key: 1}): f"{key} is" for key in ("client_roots", "personal_roots", "client_project_ids", "provider_work_rules")}}

def bound(world, text=None, **changes):
    data = {"version": 1, "client_roots": ["~/Clïent", "~/written"], "personal_roots": ["~/Personal"], "client_project_ids": ["client-a"],
            "canary_token_file": str(world / "token"), "provider_exceptions": {"client-a": ["deepseek"]}, **changes}
    (world / "boundary.json").write_text(text or json.dumps(data), encoding="latin-1")

@pytest.fixture
def world(tmp_path, monkeypatch):
    base = tmp_path.resolve()
    for name in ("Clïent/a", "Personal/p", "out", "real/b", "data/state/review_gates/requests", "data/state/review_gates/results"):
        (base / name).mkdir(parents=True)
    (base / "link").symlink_to(base / "Clïent/a")
    (base / "written").symlink_to(base / "real")
    for name, text in (("out/.vnx-project-id", "tool\n"), ("data/.vnx-project-id", "tool\n"), ("token", CANARY)):
        (base / name).write_text(text)
    for key, value in {"HOME": base, "VNX_PROJECT_ROOT": base / "out", "VNX_DATA_DIR": base / "data", "VNX_STATE_DIR": base / "data/state",
                       "DEEPSEEK_API_KEY": "x", "OPENROUTER_API_KEY": "x", "VNX_LITELLM_MODEL": "deepseek/x"}.items():
        monkeypatch.setenv(key, str(value))
    pin_boundary(monkeypatch, base / "boundary.json")
    monkeypatch.setattr(content_class, "_unconfigured_notice_given", False)
    bound(base)
    return base

def ask(world, provider="codex", project="tool", root="out", text="clean", **kind):
    from review_content_check import review_refusal
    return review_refusal(provider, text=text, project_id=project, project_root=world / root, **kind)

@pytest.mark.parametrize("project, root, text, kind, source", [
    ("tool", "out", "clean", None, None), ("tool", "out", "+ see ~/Personal/x", "diff", None), ("tool", "out", "see ~/Personal/x", None, "text_path"),
    ("tool", "out", "see ~/CLÏENT/x", "plan", "text_path"), ("tool", "out", CANARY, "diff", "canary"), ("tool", "out", None, "diff", "check_failed"),
    ("client-a", "out", "", "diff", "client_project_id"), ("Client-A", "out", "", "diff", "client_project_id"), ("tool", "gone", "", "diff", "check_failed"),
    ("tool", "Clïent/a", "", "diff", "client_root"), ("tool", "link", "", "diff", "client_root"), ("tool", "real/b", "", "diff", "client_root"),
    ("tool", "written/b", "", "diff", "client_root"), ("client-a", "Personal/p", "", "diff", "personal_root")])
def test_every_family_and_project_and_text(world, project, root, text, kind, source):
    assert {*provider_switch.SWITCHABLE_FAMILIES, *provider_switch.NON_SWITCHABLE_CLASSES} <= set(IDENTIFIERS.values())
    for provider, family in IDENTIFIERS.items():
        answer = ask(world, provider, project, root, text, kind=kind)
        if family in ("claude", "local") or source is None or (family, project, root) == ("deepseek", "client-a", "out"):
            assert answer is None, provider
        else:
            assert answer.startswith(f"{REASON}: class=") and f"source={source}" in answer, provider

def test_spelling_the_exception_and_the_own_source_of_this_repository(world):
    ds = {"provider": "deepseek-harness", "project": "client-a"}
    assert ask(world, **ds, root="Clïent/a") is None and "client_root" in ask(world, "kimi", "client-c", "Clïent/a")
    assert "canary" in ask(world, **ds, text=CANARY) and "text_path" in ask(world, **ds, text="~/Clïent/b/x")
    (world / "Clïent/a/.vnx-project-id").write_text("client-b\n")
    assert "client_root" in ask(world, **ds, root="Clïent/a")
    for spell in (str.upper, lambda s: unicodedata.normalize("NFD", s)):
        bound(world, client_roots=[str(world / spell("Clïent"))])
        assert "client_root" in ask(world, root="link", kind="diff")
    bound(world, client_roots=["~/Desktop/BUSINESS/clients"])
    text = (LIB / "content_class.py").read_text(encoding="utf-8")
    assert ask(world, text=text, kind="diff") is None and "text_path" in ask(world, text=text)

@pytest.fixture
def starts(world, monkeypatch):
    """Every process call of the three routes, replaced by a line in the returned list; the panel's child runs in this process."""
    real, started = subprocess.Popen, []
    CHILDREN.clear()

    def start(*args, **kwargs):
        if "'rev-parse'" in str(args):  # without VNX_HOME the path resolver asks git for a checkout root: no provider start
            return real(*args, **kwargs)
        started.extend([] if "--version" in str(args) else [args])  # the seat admission asks the CLI for its version
        raise OSError("stopped by the test")

    def child(cmd, **_kwargs):
        CHILDREN.append(cmd[cmd.index("--provider") + 1])
        with contextlib.redirect_stderr(io.StringIO()) as err:
            return subprocess.CompletedProcess(cmd, provider_dispatch.main(cmd[2:]), "", err.getvalue())
    for module, name, value in (
            (gate_runner, "_run_interpreter", (None, 0)), (gate_runner, "fetch_branch", None), (gate_runner, "create_gate_worktree", world / "data"),
            (gate_runner, "remove_gate_worktree", None), (gate_runner, "_capture_main_checkout_state", {}), (gate_runner.shutil, "which", "/usr/bin/x"),
            (gate_recorder, "emit_governance_receipt", None), (gate_recorder, "publish_forge_check_run", None),
            (provider_dispatch, "_check_constraints", None), (governed_lane, "_review_child_env", {}), (claude_gate_lane, "make_claude_gate_dispatcher", start)):
        monkeypatch.setattr(module, name, lambda *a, _value=value, **k: _value)
    for module, name, call in ((gate_runner, "closed_review_argv", lambda cmd, *a: cmd), (provider_dispatch, "_prepare_provider_workdir", start),
                               (subprocess, "Popen", start), (plan_gate_panel, "_run_provider_lane_child", child)):
        monkeypatch.setattr(module, name, call)
    return started

def gate(world, name, text):
    payload = {"gate": name, "branch": "feat/x", "pr_number": 7, "commit_sha": "e" * 40, "prompt": text}
    runner = gate_runner.GateRunner(world / "data/state", world / "data/unified_reports", project_root=world / "out")
    return runner.run(gate=name, request_payload=payload, pr_number=7), world / f"data/state/review_gates/results/pr-7-{name}.json"

def dispatch(provider, text, role="backend-developer"):
    return provider_dispatch.main(["--provider", provider, "--terminal-id", "T1", "--dispatch-id", "d-1", "--role", role, "--instruction", text])

def panel(world, text):
    return plan_gate_panel.run_panel(doc_text=text, track_id="t", panel=[{"label": "s", "provider": "codex", "model_arg": "m"}], data_dir=str(world / "data"))

@pytest.mark.parametrize("cause", ["", *BROKEN])
def test_a_refused_seat_starts_nothing_and_gives_no_verdict(world, starts, capsys, cause):
    bound(world, cause)
    says, text, seen = BROKEN.get(cause, "source=canary"), f"Plan {CANARY} ~/Personal/diary.md {SECRET}", []
    for name in ("codex_gate", "gemini_review", "deepseek_gate"):
        result, on_disk = gate(world, name, text)
        assert (result["status"], result["reason"]) == ("not_executable", REASON) and gate_recorder.is_runner_refusal(result)
        assert GateRequestHandlerMixin._classify_review_seat_failure(None, result) == "switched_off"  # no takeover
        seen.append(on_disk.read_text())
    assert [dispatch("deepseek-harness", text, role) for role in ("backend-developer", "review-gate")] == [4, 4]
    outcome = panel(world, text)
    assert outcome["decision"] == "INFRA_FAIL" and not outcome["panelists"][0]["dispatched"] and CHILDREN == ["codex"]  # not retried
    seen += [outcome["panelists"][0]["error"], capsys.readouterr().err, (world / "data/state/t0_receipts.ndjson").read_text()]
    assert {json.loads(line)["failure_class"] for line in seen[-1].splitlines()} == {REASON} and starts == []
    assert all(says in part for part in seen) and not any(leak in part for part in seen for leak in (SECRET, "diary", CANARY, str(world)))
    gate(world, "claude_gate", text)
    assert len(starts) == 1

@pytest.mark.parametrize("provider", ["codex", "gemini", "kimi", "deepseek-harness", "glm-harness", "litellm:deepseek", "litellm:ollama/x"])
def test_the_enriched_instruction_is_checked_again(world, starts, monkeypatch, provider):
    monkeypatch.setattr("skill_context._inject_skill_context", lambda *a: "clean ~/Personal/x")
    assert dispatch(provider, "clean") == 4 and starts == []

def test_no_other_outside_provider_takes_over_a_refused_stage(world, starts, monkeypatch):
    monkeypatch.setattr(plan_gate_panel, "_run_claude_headless_seat", lambda **k: CHILDREN.append("claude") or "answer")
    lane = plan_gate_panel._make_default_dispatcher(str(world / "data"), 9, role="deliberation-panelist")
    deliberation_panel._first_ok(lane, [("codex", "m"), ("kimi", "m"), ("claude", "m")], "~/Personal/x", "d")
    assert CHILDREN == ["codex", "claude"] and starts == []

def test_no_boundary_file_allows_with_one_message(world, starts, capsys):
    (world / "boundary.json").unlink()
    gate(world, "codex_gate", CANARY), dispatch("kimi", CANARY), panel(world, CANARY)
    assert len(starts) >= 3 and capsys.readouterr().err.count("content boundary is not configured") == 1
