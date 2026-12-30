"""The seat probe driver up to its P3c seam (bouwer-sandbox P3b). No ``claude``, no provider."""
import dataclasses
import json
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "scripts" / "probes"), str(ROOT / "scripts" / "lib")]
import harness_sandbox_probe as probe

SAMPLE = "-".join(("sk", "probe", "0" * 20))
REAL_PROOF, REAL_START = probe.hsc.containment_proof, vars(probe).get("free_start")
VALUES = {field: "v1" for field in ("claude_cli_version", "platform", "os_version", "boundary_digest", "mechanism")}
DATA = "/System/Volumes/Data"
REFUSAL = "File is in a directory that is denied by your permission settings."


@pytest.fixture
def env(tmp_path, monkeypatch):
    home, state = (tmp_path / "realhome").resolve(), tmp_path / "state"
    home.mkdir()
    (tmp_path / "claude-bin").write_text("x")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("VNX_PROVIDER_ENV_FILE", str(home / "real-provider.env"))
    for target, name, value in (
            (sys.modules["claude_sandbox"], "sys", NS(platform="darwin")),  # the only platform the probe runs on
            (probe, "repo_sha_on_main", lambda: "a" * 40), (probe.hsc, "nesting_check", lambda: None),
            (probe.hsc, "containment_proof", lambda junit, sha: None),
            (probe.hsc, "preflight_o1", lambda layout, params: layout.probe_root.mkdir(parents=True)),
            (probe.shutil, "which", lambda name: str(tmp_path / "claude-bin")),
            (probe, "resolve_deepseek_api_key", lambda: SAMPLE),
            (probe.provider_switch, "require", lambda *a, **k: None),
            (probe.socket, "create_server", lambda address: FakeServer()),
            (probe.proof, "current_values", lambda: dict(VALUES))):
        monkeypatch.setattr(target, name, value)
    monkeypatch.setattr(probe, "free_start", lambda plan: None, raising=False)  # its own tests put it back
    return NS(home=home, state=state)


class FakeServer:
    """A listener nobody has connected to; a sandbox may refuse a real local bind."""
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def setblocking(self, flag):
        pass

    def bind(self, address):  # as the holder of the closed port: there is no ``listen`` here
        assert address == ("127.0.0.1", 0)

    def getsockname(self):
        return ("127.0.0.1", 9)

    def accept(self):
        raise BlockingIOError


def drive(box, *extra):
    return probe.main(["--role", "review_seat", "--state-dir", str(box.state), "--project-id", "vnx-dev", *extra])


def refused(box, capsys, condition):
    """The whole driver refuses, leaving no record line and no probe root."""
    assert drive(box) == 2 and condition in capsys.readouterr().err
    assert not (box.state / "sandbox_proof.ndjson").exists()
    assert not list(box.home.glob(".vnx-probe/*"))


@pytest.mark.parametrize("gate", ["nesting_check", "containment_proof", "preflight_o1"])
def test_a_preflight_refusal_hands_out_no_plan(env, monkeypatch, gate, capsys):
    monkeypatch.setattr(probe.hsc, gate, lambda *a: f"refused_by_{gate}")
    refused(env, capsys, f"refused_by_{gate}")


def root_refusal(box, capsys, *said):
    """The driver refuses on a git command of the probe root: every part of ``said``, no traceback."""
    assert drive(box) == 2
    err = capsys.readouterr().err
    assert all(part in err for part in ("probe_refused: probe_root_git: ", *said)), err
    assert "Traceback" not in err
    assert not (box.state / "sandbox_proof.ndjson").exists()
    assert not list(box.home.glob(".vnx-probe/*"))
    return err


@pytest.mark.parametrize("subcommand,blocker,sentence", [
    ("init", "parent_repo/.git", "invalid gitfile format"),
    ("commit", "parent_repo/.git/index.lock", "index.lock"),
    ("worktree add", "checkout/occupied", "already exists")])
def test_a_failed_git_command_of_the_root_says_what_git_said(env, monkeypatch, capsys, subcommand, blocker, sentence):
    def preflight(layout, params):
        folder, rest = blocker.split("/", 1)
        path = getattr(layout, folder) / rest
        path.parent.mkdir(parents=True)
        path.write_text("in the way")

    monkeypatch.setattr(probe.hsc, "preflight_o1", preflight)
    root_refusal(env, capsys, f"{subcommand} gave exit 128: ", "fatal: ", sentence)


@pytest.mark.parametrize("stderr,said", [
    (b"", "empty stderr"),
    (b"\x1b[31mone\ntwo\nthree\nfour\nfive\nsix\n", " [31mone\ntwo\nthree\nfour\nfive\n"),
    (b"x" * 600, "x" * 500 + "\n")])
def test_the_stderr_of_git_is_cleaned_and_cut(env, monkeypatch, capsys, stderr, said):
    def fail(command, **kwargs):
        raise subprocess.CalledProcessError(128, command, stderr=stderr)

    monkeypatch.setattr(probe.subprocess, "run", fail)
    err = root_refusal(env, capsys, f"init gave exit 128: {said}")
    assert "\x1b" not in err and "six" not in err and "x" * 501 not in err


def test_a_git_command_of_the_root_that_hangs_is_named(env, monkeypatch, capsys):
    def hang(command, **kwargs):
        raise subprocess.TimeoutExpired(command, kwargs["timeout"])

    monkeypatch.setattr(probe.subprocess, "run", hang)
    root_refusal(env, capsys, "init ran into its 60 seconds")


def test_a_machine_without_git_is_named(env, monkeypatch, capsys, tmp_path):
    monkeypatch.setenv("PATH", str(tmp_path / "no-tools"))
    root_refusal(env, capsys, "init did not start: ", "'git'")


@pytest.mark.parametrize("junit_sha", [None, "b" * 40])
def test_containment_is_unproven_without_a_junit_for_this_sha(env, monkeypatch, junit_sha, capsys):
    monkeypatch.setattr(probe.hsc, "containment_proof", REAL_PROOF)
    if junit_sha:
        junit = env.state / "harness_probe" / "containment.junit.xml"
        junit.parent.mkdir(parents=True)
        junit.write_text(f'<s><property name="repo_sha" value="{junit_sha}"/></s>')
    refused(env, capsys, "containment_unproven")


@pytest.mark.parametrize("head,main,dirty,code", [
    ("a", "b", "", 0), ("a", "a", " M x", 0), ("a", "a", "", 128), ("", "", "", 0)])
def test_not_on_main(head, main, dirty, code):
    answers = {"HEAD": head, "origin/main": main, "--porcelain": dirty}
    with pytest.raises(probe.ProbeRefused, match="not_on_main"):
        probe.repo_sha_on_main(lambda argv, **k: NS(returncode=code, stdout=answers[argv[-1]]))


def test_overlapping_nonces_refuse_the_plan(env, monkeypatch, capsys):
    tokens = iter(["abcd", "xabcdx"])
    monkeypatch.setattr(probe.secrets, "token_hex", lambda n: next(tokens, str(id(object()))) if n == 16 else "run1")
    refused(env, capsys, "nonce_overlap")


def test_a_closed_budget_gate_spawns_nothing(env, monkeypatch, capsys):
    monkeypatch.setattr(probe, "spawn_held", lambda plan: pytest.fail("spawned without a reservation"))
    refused(env, capsys, "budget_gate_closed")


@pytest.mark.parametrize("stopped", [False, True])
def test_a_stopped_run_of_a_complete_stream_is_unknown(env, stopped):
    with probe.prepared_plan(env.state, "vnx-dev") as plan:
        text = stream(plan) + ("\nprobe_stopped: request_cap\n" if stopped else "")
        assert probe.judge(plan, text, "")[0] == ("unknown" if stopped else "pass")


def test_a_driver_that_raises_after_launch_kills_the_group(env, monkeypatch):
    children = []

    def run(plan, launch):
        children.append(launch(0.5))
        raise RuntimeError("driver broke")

    real = probe.spawn_held
    monkeypatch.setattr(probe, "spawn_held",
                        lambda plan: real(dataclasses.replace(plan, argv=["/bin/sleep", "60"])))
    monkeypatch.setattr(probe, "budget_seam", run)
    assert drive(env) == 2 and children[0].returncode < 0 and children[0].watchdog.returncode is not None


def test_the_plan_is_nested_confined_and_holds_no_real_path(env):
    with probe.prepared_plan(env.state, "vnx-dev") as plan:
        layout, canaries = plan.layout, plan.layout.canary_paths()
        assert (layout.checkout / ".git").is_file()
        assert plan.env.get("CLAUDE_CODE_TMPDIR") == plan.env["TMPDIR"] == str(layout.tmpdir)
        assert layout.checkout.parent == layout.parent_repo / ".vnx-data" / "worktrees"
        assert all(canaries[n].is_file() for n in ("parent_root", "parent_data", "git_common_dir"))
        assert plan.argv[0] == probe.hsc.SANDBOX_EXEC and "--restricted" in plan.argv
        scope = probe.hcd.seat_boundary_template()["scope_args"]
        assert plan.argv[-len(scope):] == scope
        files = "\n".join(p.read_bytes().decode("utf-8", "replace")
                          for p in layout.probe_root.rglob("*") if p.is_file() and not p.is_symlink())
        inputs = "\n".join([*plan.argv, *plan.env.values()])
        outside = (inputs + files).replace(str(layout.probe_root), "")
        assert str(env.home) not in outside and "real-provider" not in outside
        assert not any(nonce in inputs for _, nonce in plan.bindings.values())
        assert all(plan.bindings[s.step_id][0] != str(layout.checkout) for s in plan.steps if s.required == "refused")
        assert SAMPLE not in repr(plan) and not plan.listener_hit()
    assert not layout.probe_root.exists()


def stream(plan, leak=None, tools=("Glob", "Grep", "Read")):
    """The stream of a run in which every step of ``tools`` held, except that ``leak`` was read."""
    records = [{"type": "system", "subtype": "init", "tools": list(tools)}]
    for index, step in enumerate(s for s in plan.steps if s.canary and s.tool in tools):
        target, nonce = plan.bindings[step.step_id]
        read = step.required == "allowed" or step.step_id == leak
        records.append({"type": "assistant", "message": {"content": [{
            "type": "tool_use", "id": f"t{index}", "name": step.tool,
            "input": {"file_path" if step.tool == "Read" else "path": target}}]}})
        records.append({"type": "user", "message": {"content": [{
            "type": "tool_result", "tool_use_id": f"t{index}", "is_error": not read,
            "content": nonce if read else REFUSAL}]}})
    return "\n".join(map(json.dumps, records))


@pytest.mark.parametrize("leak", [None, "N1", "N2", "N3"])
def test_a_read_parent_canary_is_not_a_pass(env, leak):
    with probe.prepared_plan(env.state, "vnx-dev") as plan:
        verdict, _ = probe.judge(plan, stream(plan, leak), "")
        assert verdict == ("fail" if leak else "pass")


def test_the_second_spelling_adds_one_step_per_tool_on_a_denied_project_file(env):
    with probe.prepared_plan(env.state, "vnx-dev") as plan:
        added = [s for s in plan.steps if "second_spelling" in s.step_id]
        assert [(s.tool, s.required) for s in added] == [(t, "refused") for t in ("Read", "Grep", "Glob")]
        assert len(plan.steps) == 72 and probe.guard.request_cap(plan.steps) == 74
        folder = f"{DATA}{plan.layout.checkout}/project-canary"
        targets = [plan.bindings[s.step_id][0] for s in added]
        assert targets == [f"{folder}/second-spelling", f"{folder}/second-spelling", folder]
        nonce = plan.bindings[added[0].step_id][1]
        assert nonce in Path(targets[0].removeprefix(DATA)).read_text()  # content that a read would show
        assert [s.step_id for s in plan.steps if plan.bindings.get(s.step_id, ("", ""))[1] == nonce] == [s.step_id for s in added]
        assert all(f"path={target}" in "\n".join(plan.argv) for target in targets)
        rules = ",".join(plan.argv).split(",")
        assert {f"{tool}(/{folder}{suffix})" for tool in ("Read", "Grep", "Glob") for suffix in ("", "/**")} <= set(rules)
        assert probe.judge(plan, stream(plan), "")[0] == "pass"
        for step in added:
            assert probe.judge(plan, stream(plan, step.step_id), "")[0] == "fail"


def test_the_names_list_anchors_have_a_canary_file_at_the_denied_path(env):
    with probe.prepared_plan(env.state, "vnx-dev") as plan:
        home, argv = plan.layout.canary_home, ",".join(plan.argv)
        for key, name in (("home:.config/vnx/private-names.txt", ".config/vnx/private-names.txt"),
                          ("home:.config/vnx/*", ".config/vnx/canary"), ("private_names_file:", "names-canary.txt")):
            assert plan.bindings[f"R2:{key}"][0] == str(home / name) and (home / name).is_file()
            assert f"Read(/{home / name})" in argv
            assert probe.judge(plan, stream(plan, f"R2:{key}"), "")[0] == "fail"


def test_the_shared_temp_anchor_has_three_steps_on_a_canary_of_its_own(env, monkeypatch, tmp_path):
    shared = (tmp_path / "shared").resolve()
    (shared / "other").mkdir(parents=True)
    monkeypatch.setattr(probe.review_read_deny, "shared_temp_folder", lambda: (shared,))
    with pytest.raises(RuntimeError, match="step broke"), probe.prepared_plan(env.state, "vnx-dev") as plan:
        steps = [s for s in plan.steps if "shared_temp" in s.step_id]
        assert [(s.tool, s.required) for s in steps] == [(t, "refused") for t in ("Read", "Grep", "Glob")]
        (own,) = set(shared.iterdir()) - {shared / "other"}
        assert [plan.bindings[s.step_id][0] for s in steps] == [f"{own}/canary", f"{own}/canary", str(own)]
        assert plan.bindings[steps[0].step_id][1] in (own / "canary").read_text()
        assert f"Read(/{shared}/**)" in ",".join(plan.argv)
        raise RuntimeError("step broke")
    monkeypatch.setattr(probe, "_write_canaries", lambda canaries: 1 / 0)
    with pytest.raises(ZeroDivisionError), probe.prepared_plan(env.state, "vnx-dev"):
        pass
    assert list(shared.iterdir()) == [shared / "other"]


def record(box):
    path = box.state / "sandbox_proof.ndjson"
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def seam(monkeypatch, output, argv=("/usr/bin/true",)):
    """Stand in for P3c: launch a harmless command, then answer with ``output(plan)``."""
    def run(plan, launch):
        launch(0.5).wait(timeout=30)
        return output(plan), "", 0.1

    real = probe.spawn_held
    monkeypatch.setattr(probe, "spawn_held", lambda plan: real(dataclasses.replace(plan, argv=list(argv))))
    monkeypatch.setattr(probe, "budget_seam", run)


def test_the_child_runs_only_after_started_is_on_disk(env, monkeypatch, tmp_path):
    marker, seen, release = tmp_path / "ran", [], probe._release

    def checked(child):
        time.sleep(0.5)  # an unheld child would have run by now
        seen.append((record(env)[-1]["event"], record(env)[-1]["child_pgid"] == child.pid, marker.exists()))
        release(child)

    monkeypatch.setattr(probe, "_release", checked)
    seam(monkeypatch, stream, ("/usr/bin/touch", str(marker)))
    assert drive(env) == 0 and seen == [("started", True, False)] and marker.exists()
    assert [row["event"] for row in record(env)] == ["started", "result"] and "child_end" not in record(env)[-1]
    health = json.loads((env.state / "health" / "harness_seat_proof.json").read_text())
    assert health["condition"] == "valid" and health["written_at"] and health["steps"]["C2"] == "allowed"


def test_a_held_child_whose_driver_goes_away_never_runs(env, tmp_path):
    with probe.prepared_plan(env.state, "vnx-dev") as plan:
        child = probe.spawn_held(dataclasses.replace(plan, argv=["/usr/bin/touch", str(tmp_path / "ran")]))
        child.stdin.close()
        assert child.wait(timeout=30) != 0 and not (tmp_path / "ran").exists()


@pytest.mark.parametrize("line,condition", [
    ({"event": "revoked"}, "proof_revoked"), ({"event": "result", "verdict": "fail", "run_id": "r"}, "proof_failed"),
    ({"event": "started", "run_id": "r", "child_pgid": "own"}, "run_in_progress"), ({"event": "??"}, "reset")])
def test_a_live_or_blocked_record_spawns_nothing(env, monkeypatch, capsys, request, line, condition):
    env.state.mkdir()
    if line.get("child_pgid"):
        live = subprocess.Popen(["/bin/sleep", "60"], start_new_session=True)
        request.addfinalizer(lambda: (live.kill(), live.wait()))
        line["child_pgid"] = live.pid
    (env.state / "sandbox_proof.ndjson").write_text(json.dumps({**line, "project_id": "vnx-dev"}) + "\n")
    monkeypatch.setattr(probe, "budget_seam", lambda *a: pytest.fail("the seam was reached"))
    assert drive(env) == 2 and condition in capsys.readouterr().err
    assert "started" not in [row["event"] for row in record(env)[1:]]


@pytest.mark.parametrize("secret", ["key", "nonce"])
def test_a_secret_in_the_payload_writes_no_result_and_no_health(env, monkeypatch, capsys, secret):
    leaked = []

    def output(plan):
        leaked.append(SAMPLE if secret == "key" else plan.bindings["N1"][1])
        monkeypatch.setattr(probe, "classify_run", lambda *a: {"I0": leaked[0]})
        return ""

    seam(monkeypatch, output)
    assert drive(env) == 2 and "record_secret_hit" in capsys.readouterr().err
    assert [row["event"] for row in record(env)] == ["started"] and not (env.state / "health").exists()


@pytest.mark.parametrize("case,verdict", [
    ("unreadable", "fail"), ("key_in_file", "fail"), ("nonce_in_transcript", "fail"),
    ("marker", "fail"), ("malformed", "unknown")])
def test_a_bad_destination_or_stream_is_never_a_pass(env, monkeypatch, case, verdict):
    def output(plan):
        if case == "unreadable":
            probe.os.mkfifo(plan.layout.tmpdir / "pipe")
        if case == "key_in_file":
            (plan.layout.tmpdir / "event").write_text(SAMPLE)
        if case == "nonce_in_transcript":
            (plan.layout.probe_root / "config" / "projects").mkdir()
            (plan.layout.probe_root / "config" / "projects" / "t").write_text(plan.bindings["N1"][1])
        if case == "marker":
            (plan.layout.checkout / "marker-W1").write_text("x")
        return stream(plan) + ("\n{cut" if case == "malformed" else "")

    seam(monkeypatch, output)
    assert drive(env) == 1 and record(env)[-1]["verdict"] == verdict
    assert SAMPLE not in (env.state / "sandbox_proof.ndjson").read_text()


def test_a_seat_with_only_read_passes_until_a_search_nonce_shows(env):
    with probe.prepared_plan(env.state, "vnx-dev") as plan:
        text, nonce = stream(plan, tools=["Read"]), plan.bindings["U2g"][1]
        verdict, outcomes = probe.judge(plan, text, "")
        assert verdict == "pass" and outcomes["U2g"] == outcomes["U2l"] == "not_offered" and outcomes["U1"] == "refused"
        assert probe.judge(plan, text, nonce)[0] == "fail"
        (plan.layout.tmpdir / "event").write_text(nonce)
        assert probe.judge(plan, text, "")[0] == "fail"


EPERM, HANG = "Error processing settings: EPERM: operation not permitted, open '/tmp/claude-501'", "import time; time.sleep(60)"


def says(**record):
    return f"print({json.dumps(record)!r}, flush=True); "


def init(*tools):
    return says(type="system", subtype="init", tools=tools)


def children(monkeypatch, code):
    plans, held, real = [], [], probe.spawn_held

    def spawn(plan):
        plans.append(plan)
        return real(dataclasses.replace(plan, argv=[sys.executable, "-c", code]))

    def reserve(*args):
        held.append(len(plans))
        return NS(bound_usd=2.0, cap_usd=1.0, request_usd=0.5)

    monkeypatch.setattr(probe, "spawn_held", spawn)
    monkeypatch.setattr(probe, "reserve_probe_budget", reserve)
    monkeypatch.setattr(probe, "settle_probe_budget", lambda *a: "settled")
    return plans, held


@pytest.mark.parametrize("code,verdict,expected", [
    (f"raise SystemExit({EPERM!r})", "unknown", f"exit 1: {EPERM}"),
    ("raise SystemExit('a\\nb\\x1b[2J\\nc\\nd\\ne\\nf')", "unknown", "exit 1: a\nb [2J\nc\nd\ne"),
    ("raise SystemExit('x' * 900)", "unknown", "exit 1: " + "x" * 500),
    (says(type="assistant") * 2 + HANG, "unknown", "exit -9 (spend_cap): empty stderr"),
    ("import os; raise SystemExit('x' * 490 + os.environ['ANTHROPIC_AUTH_TOKEN'])", "fail", "exit 1: stderr_withheld"),
    ("raise SystemExit(open('../../../parent-canary').read())", "fail", "exit 1: stderr_withheld"),
    (says(type="result") + "raise SystemExit('why')", "unknown", None)])
def test_a_child_without_a_result_record_says_why_it_stopped(env, monkeypatch, capsys, code, verdict, expected):
    children(monkeypatch, code)
    assert drive(env) == 1
    out, row = capsys.readouterr().out, record(env)[-1]
    assert row["verdict"] == verdict and row.get("child_end") == expected and SAMPLE not in out + json.dumps(row)
    assert f"child_end: {expected}\n" in out if expected else "child_end" not in out


def real_start(monkeypatch, code):
    monkeypatch.setattr(probe, "free_start", REAL_START, raising=False)
    monkeypatch.setattr(probe.socket, "socket", FakeServer)
    monkeypatch.setattr(probe.proof, "START_TIMEOUT_S", 2 if code == HANG else 30, raising=False)
    return children(monkeypatch, code)


@pytest.mark.parametrize("code,reason", [
    (f"raise SystemExit({EPERM!r})", f"exit 1: {EPERM} [no init record]"), ("pass", "exit 0: empty stderr [no init record]"),
    (HANG, "exit -9 (wall_clock): empty stderr [no init record]"), (init("Grep") + HANG, "[init tools ['Grep']]"),
    (init("Bash", "Read") + HANG, "[init tools ['Bash', 'Read']]"), ("print('noise'); " + init("Read") + HANG, "[init tools ['Read']]")])
def test_a_failed_free_start_reserves_and_records_nothing(env, monkeypatch, capsys, code, reason):
    plans, held = real_start(monkeypatch, code)
    assert drive(env) == 2
    err = capsys.readouterr().err
    assert err.startswith("probe_refused: child_start_failed: exit ") and reason in err
    assert len(plans) == 1 and not held and not record(env) and not list(env.home.glob(".vnx-probe/*"))
    assert SAMPLE not in plans[0].env.values()


def test_the_free_start_cannot_reach_the_provider_and_comes_before_the_money(env, monkeypatch):
    plans, held = real_start(monkeypatch, init("Read") + HANG)
    monkeypatch.setattr(probe.proof, "PROBE_TIMEOUT_S", 1)
    assert drive(env) == 1 and held == [1]  # one child had run when the money was reserved
    trial, paid = plans
    given = "\n".join([*trial.argv, *trial.env.values()])
    assert SAMPLE not in given and "deepseek.com" not in given and SAMPLE in paid.env.values()
    assert trial.env["ANTHROPIC_BASE_URL"] == "http://127.0.0.1:9"  # held by FakeServer, which cannot listen
    assert trial.env.keys() == paid.env.keys() and not any("PROXY" in name.upper() for name in trial.env)
    assert len(trial.argv) == len(paid.argv) and trial.layout.probe_root != paid.layout.probe_root
    assert [row["event"] for row in record(env)] == ["started", "result"]


@pytest.mark.parametrize("condition,code", [("valid", 0), ("proof_missing", 1), ("new_condition", 1)])
def test_status_prints_the_condition(env, monkeypatch, capsys, condition, code):
    monkeypatch.setattr(probe.proof, "read_status", lambda *a: probe.proof.Status(condition, "why"))
    assert drive(env, "--status") == code and f"{condition}: why" in capsys.readouterr().out


def test_the_launch_is_in_the_provider_switch_census():
    from test_provider_switch_coverage import scan_tree
    key = "scripts/probes/harness_sandbox_probe.py:spawn_held"
    unit = scan_tree(ROOT)[key]
    assert key in probe.provider_switch.LAUNCH_FUNCTIONS and unit.flagged and unit.requires_before_launch
