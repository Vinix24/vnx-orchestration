"""Content check before a review start (ADR-117 decision 3). Folders are invented; no process starts."""
import contextlib, io, json, subprocess, sys, unicodedata
from pathlib import Path
from types import SimpleNamespace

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
    (base / "Clïent/way-out").symlink_to(base / "out")
    (base / "loose").mkdir(), (base / "marked").mkdir()
    (base / ".git").mkdir()
    monkeypatch.chdir(base)  # a panel writes its attest ledgers into the checkout it runs in
    (base / "marked/.vnx-project-id").write_text("Client-A\n")
    for name, text in (("out/.vnx-project-id", "tool\n"), ("data/.vnx-project-id", "tool\n"), ("token", CANARY)):
        (base / name).write_text(text)
    for key, value in {"HOME": base, "VNX_PROJECT_ROOT": base / "out", "VNX_DATA_DIR": base / "data", "VNX_STATE_DIR": base / "data/state",
                       "DEEPSEEK_API_KEY": "x", "OPENROUTER_API_KEY": "x", "VNX_LITELLM_MODEL": "deepseek/x",
                       "VNX_GLOBAL_CONFIG_FILE": base / "global.json", "VNX_CONTENT_CLASS_OWN": "observe"}.items():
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
    ("tool", "written/b", "", "diff", "client_root"), ("tool", "Clïent/way-out", "", "diff", "client_root"), (None, "real", "", "diff", "client_root"),
    (None, "loose", "", "diff", "check_failed"), (None, "marked", "", "diff", "client_project_id"), ("client-a", "Personal/p", "", "diff", "personal_root")])
def test_every_family_and_project_and_text(world, project, root, text, kind, source):
    assert {*provider_switch.SWITCHABLE_FAMILIES, *provider_switch.NON_SWITCHABLE_CLASSES} <= set(IDENTIFIERS.values())
    for provider, family in IDENTIFIERS.items():
        answer = ask(world, provider, project, root, text, kind=kind)
        if family in ("claude", "local", "tooling") or (family, project, root) == ("deepseek", "client-a", "out"):
            assert answer is None, provider
        elif source is None:  # an own project runs under ``observe``; a provider nobody knows does not
            assert (answer is None) is (family not in ("unresolved", "unknown")), provider
        else:
            assert answer.startswith(f"{REASON}: class=") and f"source={source}" in answer, provider

def test_spelling_the_exception_and_the_own_source_of_this_repository(world):
    ds = {"provider": "deepseek-harness", "project": "client-a"}
    assert ask(world, **ds) is None and "client_root" in ask(world, **ds, root="Clïent/a") and "client_root" in ask(world, "kimi", "client-c", "Clïent/a")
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

def gate(world, name, text, root="out"):
    payload = {"gate": name, "branch": "feat/x", "pr_number": 7, "commit_sha": "e" * 40, "prompt": text}
    runner = gate_runner.GateRunner(world / "data/state", world / "data/unified_reports", project_root=world / root)
    return runner.run(gate=name, request_payload=payload, pr_number=7), world / f"data/state/review_gates/results/pr-7-{name}.json"

def dispatch(provider, text, role="backend-developer"):
    return provider_dispatch.main(["--provider", provider, "--terminal-id", "T1", "--dispatch-id", "d-1", "--role", role, "--instruction", text])

def panel(world, text):
    return plan_gate_panel.run_panel(doc_text=text, track_id="t", panel=[{"label": "s", "provider": "codex", "model_arg": "m"}], data_dir=str(world / "data"))

@pytest.mark.parametrize("root, marker, codex, deepseek", [  # refused by codex_gate, and by the deepseek gate, child and panel seat
    ("out", None, False, False), ("link", None, True, True), ("real/b", None, True, True), ("CLÏENT/A", None, True, True),
    ("Clïent/way-out", None, True, False),  # a child gets the root already resolved: only the gate sees how it was written
    ("loose", "client-a", True, False), ("loose", "Client-A", True, True), ("Clïent/a", "client-a", True, True)])
def test_every_route_judges_the_root_and_the_marker(world, starts, monkeypatch, root, marker, codex, deepseek):
    if marker: (world / root / ".vnx-project-id").write_text(marker)
    monkeypatch.setattr("review_content_check.resolve_paths", lambda: {"PROJECT_ROOT": str((world / root).resolve())})
    assert (gate(world, "codex_gate", "clean", root)[0]["reason"] == REASON) is codex and len(starts) == (not codex)
    assert (dispatch("deepseek-harness", "clean", "review-gate") == 4) is deepseek
    assert ("REJECT [content_class_provider]" in panel(world, "clean")["panelists"][0]["error"]) is (codex and root != "Clïent/way-out")

def test_the_second_macos_spelling_is_the_same_folder(world, monkeypatch):
    monkeypatch.setattr(content_class, "_MACOS", True)
    assert "source=client_root" in ask(world, root=f"/System/Volumes/Data{world}/Clïent/a", kind="diff")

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

def test_a_malformed_deny_list_does_not_hide_the_content_refusal(world, starts, caplog):
    bound(world, review_read_deny={"tool": ["/invented-malformed-value"]})
    result, on_disk = gate(world, "codex_gate", "clean", "Clïent/a")
    assert (result["status"], result["reason"]) == ("not_executable", REASON) and starts == []
    stored = "".join(p.read_text(encoding="utf-8") for p in (world / "data").rglob("*") if p.is_file())
    assert on_disk.exists() and '"executing"' not in stored
    assert "invented-malformed-value" not in stored + json.dumps(result) + caplog.text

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

RULE = {"provider_work_rules": [{"provider": "codex", "classes": ["own"], "decision": "B-20261222-0a1b2c3d"}]}

def observed(world):
    ledger = world / "data/state/content_class_observed.ndjson"
    return [json.loads(line) for line in ledger.read_text().splitlines()] if ledger.exists() else []

@pytest.mark.parametrize("setting, status, families", [("observe", 1, ["deepseek"]), ("refuse", 4, []), ("unreadable", 4, [])])
def test_the_rule_and_the_setting_hold_for_a_review(world, starts, monkeypatch, caplog, setting, status, families):
    bound(world, **RULE)
    monkeypatch.setenv("VNX_CONTENT_CLASS_OWN", setting)
    gate(world, "codex_gate", "own work")
    assert len(starts) == 1 and observed(world) == [] and "content_class_observed" not in caplog.text
    assert dispatch("deepseek-harness", "own work", "review-gate") == status and len(starts) == 1 + len(families)
    assert [line["provider_family"] for line in observed(world)] == families
    dispatch("deepseek-harness", "own work", "review-gate")  # the same dispatch id: it has its line
    assert len(observed(world)) == len(families)

@pytest.mark.parametrize("name", ["codex", "deepseek-harness", "litellm:deepseek"])
def test_an_own_review_runs_without_rules(world, starts, caplog, name):
    from review_content_check import require
    require(name, "own work", state_dir=world / "data/state", project_root=world / "out", kind="diff", start_id="s-1")
    assert caplog.text.count("content_class_observed: ") == 1 and [line["dispatch_id"] for line in observed(world)] == ["s-1"]
    caplog.clear()
    gate(world, "codex_gate", "own work") if name == "codex" else dispatch(name, "own work", "review-gate")
    assert len(starts) == 1 and len(observed(world)) == 2 and observed(world)[1]["class"] == "own"

def test_a_line_that_cannot_be_written_stops_nothing_and_a_refusal_has_none(world, starts, monkeypatch, caplog):
    monkeypatch.setattr("skill_context._inject_skill_context", lambda *a: "clean ~/Personal/x")
    assert dispatch("codex", "clean") == 4 and observed(world) == [] and starts == []  # the first check passed, the final one did not
    ledger = world / "data/state/content_class_observed.ndjson"
    ledger.write_text("{broken\n")
    row = {"project_id": "tool", "provider": "codex", "cls": "own", "source": "project_id"}
    from content_observed import record_content_observed
    for did in ("d-1", "d-10", "d-1"):
        record_content_observed(ledger.parent, dispatch_id=did, **row)
    assert [json.loads(line)["dispatch_id"] for line in ledger.read_text().splitlines()[1:]] == ["d-1", "d-10"]
    ledger.unlink(), ledger.mkdir()
    gate(world, "codex_gate", "own work")
    assert len(starts) == 1 and "line not written" in caplog.text

@pytest.mark.parametrize("before", [b"\xff\xfe\n", b'{"torn'])
def test_a_damaged_ledger_does_not_lose_the_next_line(world, before):
    ledger = world / "data/state/content_class_observed.ndjson"
    ledger.parent.mkdir(parents=True, exist_ok=True)
    ledger.write_bytes(before)
    from content_observed import record_content_observed
    record_content_observed(ledger.parent, dispatch_id="d-1", project_id="tool", provider="codex", cls="own", source="x")
    assert json.loads(ledger.read_bytes().splitlines()[-1])["dispatch_id"] == "d-1"

def test_a_lock_that_cannot_be_opened_stops_nothing(world, starts, caplog):
    (world / "data/state/content_class_observed.lock").mkdir(parents=True)
    gate(world, "codex_gate", "own work")
    assert len(starts) == 1 and observed(world) == [] and "line not written" in caplog.text

@pytest.mark.parametrize("raises", [(content_class, "work_refusal"), (content_class, "classify_path")])
def test_a_check_that_raises_refuses_in_every_route(world, starts, monkeypatch, raises):
    monkeypatch.setattr(*raises, lambda *a, **k: 1 / 0)
    result, _ = gate(world, "codex_gate", "clean")
    assert (result["reason"], dispatch("kimi", "clean")) == (REASON, 4)
    assert "check_failed:ZeroDivisionError" in panel(world, "clean")["panelists"][0]["error"] and starts == []

@pytest.mark.parametrize("url, root, text, begins", [("https://api.deepseek.com/anthropic", "Clïent/a", "", False), (None, "Clïent/a", CANARY, True),
    ("https://api.deepseek.com/anthropic", "out", "~/Personal/x", False), ("https://proxy.example", "out", "", False), ("https://api.deepseek.com/anthropic", "out", "", True)])
def test_a_redirected_claude_seat_is_judged_by_its_host(world, monkeypatch, url, root, text, begins):
    from provider_spawns import claude_spawn
    started = []
    monkeypatch.setattr(claude_spawn, "spawn_claude", lambda **k: started.append(k) or 1 / 0)
    monkeypatch.setattr(provider_dispatch, "_prepare_provider_workdir", lambda args: (None, world))
    monkeypatch.setenv("ANTHROPIC_BASE_URL", url) if url else monkeypatch.delenv("ANTHROPIC_BASE_URL", raising=False)
    for key, value in {"VNX_PROJECT_ROOT": world / root, "PROJECT_ROOT": world / root, "VNX_BENCH_SEED_MATERIALIZE": "1"}.items():
        monkeypatch.setenv(key, str(value))
    lane = plan_gate_panel._make_default_dispatcher(str(world / "data"), 9)
    with pytest.raises(Exception) as said:  # the plan stands in a file that the prompt only names
        lane("claude", "opus", f"the plan {text}", "seat-1")
    assert ("REJECT [content_class_provider]" in str(said.value)) is not begins and len(started) == begins
    args = provider_dispatch._build_parser().parse_args(["--provider", "claude", "--terminal-id", "T1", "--dispatch-id", "d-1", "--instruction", f"x {text}"])
    with pytest.raises(ZeroDivisionError if begins else provider_switch.ProviderDisabledError):
        provider_dispatch._dispatch_claude_benchmark(args)
    assert len(started) == 2 * begins and len(observed(world)) == (2 if begins and url else 0)

def test_a_plan_file_that_cannot_be_read_refuses_a_redirected_seat(world, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://api.deepseek.com/anthropic")
    (world / "real/plan.md").write_bytes(b"\xff\xfe")
    for scratch in (world / "real", world / "gone"):
        with pytest.raises(RuntimeError, match=r"REJECT \[content_class_provider\].*check_failed:TypeError"):
            plan_gate_panel._content_checked_checkout("d-1", "opus", "x", world / "data", scratch)

FOUR = [  # (what, project id, root, dispatch paths, source): what stopped a review and went on as a dispatch
    ("id", "Client-A", "out", [], "client_project_id"), ("marker", "tool", "marked", [], "client_project_id"),
    ("registry", "tool", "listed", [], "client_project_id"), ("marker of a path", "tool", "out", ["../marked/a"], "client_project_id"),
    ("written", "tool", "Clïent/way-out", [], "client_root"), ("written personal", "tool", "Personal/way-out", [], "personal_root"),
    ("written path", "tool", "out", ["../CLÏENT/way-out/a:read"], "client_root"),
    ("no root", "tool", "gone", [], "check_failed:project_root_missing"), ("no name", None, "loose", [], "check_failed:project_unnamed")]
CALLERS = ("review", "door", "envelope")

@pytest.fixture
def judged(world, monkeypatch):
    """What each of the three callers of ``work_refusal`` says about one piece of work: a refusal text or None."""
    import dispatch_cli, dispatch_envelope, dispatch_worktree_isolation
    (world / "Personal/way-out").symlink_to(world / "out"), (world / "listed").mkdir(), (world / ".vnx").mkdir()
    if not (world / "CLÏENT").exists():  # Linux: another folder; on a Mac it is the same one
        (world / "CLÏENT").mkdir(), (world / "CLÏENT/way-out").symlink_to(world / "out")
    (world / ".vnx/projects.json").write_text(json.dumps({"projects": [
        {"project_id": pid, "path": str(world / "listed")} for pid in ("first", "CLIENT-A")]}))
    bound(world, provider_exceptions={"client-a": ["deepseek"], "Client-A": ["deepseek"], "CLIENT-A": ["deepseek"]})
    (world / "clean.md").write_text("clean")
    monkeypatch.setattr(dispatch_envelope, "_govern", lambda *a, **k: (None, None))
    monkeypatch.setattr(dispatch_envelope, "_pre_spawn_failure", lambda *a, error, **k: error)

    def _judged(caller, provider, project, root, paths):
        monkeypatch.setattr(dispatch_worktree_isolation, "resolve_consumer_project_root", lambda: world / root)
        if caller == "review":  # it has no dispatch paths: the folder of the path is its root
            return ask(world, provider, project, str(Path(root, paths[0].split(":")[0]).parent) if paths else root)
        if caller == "door":
            plan = SimpleNamespace(provider=SimpleNamespace(value=provider), dispatch_paths=paths, instruction_file=world / "clean.md")
            return getattr(dispatch_cli._content_class_verdict(plan, project_id=project), "reason", None)
        spec = SimpleNamespace(model="m", instruction="clean", state_dir=world / "nowhere", dispatch_id="d-1")
        return dispatch_envelope._refuse_content(spec, provider, None, paths, project_id=project)
    return _judged

@pytest.mark.parametrize("caller", CALLERS)
@pytest.mark.parametrize("what, project, root, paths, source", FOUR, ids=[row[0] for row in FOUR])
def test_what_stops_a_review_stops_a_dispatch(world, judged, caller, what, project, root, paths, source):
    for provider in ("codex", "deepseek-harness"):
        said = judged(caller, provider, project, root, paths)
        assert said and f"provider={provider} " in said and f"source={source}: " in said and str(world) not in said, provider
    assert judged(caller, "claude", project, root, paths) is None
    if caller == "door":  # a local model by another name than ``local-gemma``, and a tool that calls no model
        assert [judged(caller, name, project, root, paths) for name in ("litellm:ollama/x", "ci_gate")] == [None, None]
    (world / "boundary.json").unlink()
    assert [judged(caller, provider, project, root, paths) for provider in ("codex", "deepseek-harness")] == [None, None]

@pytest.mark.parametrize("caller", CALLERS)
@pytest.mark.parametrize("project, root, paths, providers", [("tool", "out", [], ["codex", "deepseek-harness"]), ("client-a", "out", [], ["deepseek-harness"]),
    ("tool", "out", ["not/there/yet.py:write"], ["codex", "deepseek-harness"]), (None, "out", [], ["codex", "deepseek-harness"])])
def test_what_stays_open_under_observe(world, judged, caller, project, root, paths, providers):
    paths = [] if caller == "review" else paths  # a review names no path that is still to be made
    assert [judged(caller, provider, project, root, paths) for provider in providers] == [None] * len(providers)

def test_work_without_a_root_needs_an_id(world):
    ask_work = lambda pid: content_class.work_refusal("codex", text="", project_id=pid, project_root=None)
    assert ask_work("tool") is None and "source=check_failed:project_unnamed" in ask_work(None) and "project_unnamed" in ask_work("")
