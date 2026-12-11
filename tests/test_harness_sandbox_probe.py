"""The seat probe driver up to its P3c seam (bouwer-sandbox P3b). No ``claude``, no provider."""
import json
import sys
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "scripts" / "probes"), str(ROOT / "scripts" / "lib")]
import harness_sandbox_probe as probe

SAMPLE = "-".join(("sk", "probe", "0" * 20))
REAL_PROOF = probe.hsc.containment_proof
REFUSAL = "File is in a directory that is denied by your permission settings."


@pytest.fixture
def env(tmp_path, monkeypatch):
    home, state = (tmp_path / "realhome").resolve(), tmp_path / "state"
    home.mkdir()
    (tmp_path / "claude-bin").write_text("x")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("VNX_PROVIDER_ENV_FILE", str(home / "real-provider.env"))
    for target, name, value in (
            (probe, "repo_sha_on_main", lambda: "a" * 40), (probe.hsc, "nesting_check", lambda: None),
            (probe.hsc, "containment_proof", lambda junit, sha: None),
            (probe.hsc, "preflight_o1", lambda layout, params: layout.probe_root.mkdir(parents=True)),
            (probe.shutil, "which", lambda name: str(tmp_path / "claude-bin")),
            (probe, "resolve_deepseek_api_key", lambda: SAMPLE),
            (probe.provider_switch, "require", lambda *a, **k: None),
            (probe.socket, "create_server", lambda address: FakeServer())):
        monkeypatch.setattr(target, name, value)
    return NS(home=home, state=state)


class FakeServer:
    """A listener nobody has connected to; a sandbox may refuse a real local bind."""
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def setblocking(self, flag):
        pass

    def getsockname(self):
        return ("127.0.0.1", 9)

    def accept(self):
        raise BlockingIOError


def refused(box, condition):
    """The refusal reaches the caller, before the seam, with no record line and no probe root left."""
    with pytest.raises(probe.ProbeRefused, match=condition):
        with probe.prepared_plan(box.state, "vnx-dev"):
            pytest.fail("a plan was handed out")
    assert not (box.state / "sandbox_proof.ndjson").exists()
    assert not list(box.home.glob(".vnx-probe/*"))


@pytest.mark.parametrize("gate", ["nesting_check", "containment_proof", "preflight_o1"])
def test_a_preflight_refusal_hands_out_no_plan(env, monkeypatch, gate):
    monkeypatch.setattr(probe.hsc, gate, lambda *a: f"refused_by_{gate}")
    refused(env, f"refused_by_{gate}")


@pytest.mark.parametrize("junit_sha", [None, "b" * 40])
def test_containment_is_unproven_without_a_junit_for_this_sha(env, monkeypatch, junit_sha):
    monkeypatch.setattr(probe.hsc, "containment_proof", REAL_PROOF)
    if junit_sha:
        junit = env.state / "harness_probe" / "containment.junit.xml"
        junit.parent.mkdir(parents=True)
        junit.write_text(f'<s><property name="repo_sha" value="{junit_sha}"/></s>')
    refused(env, "containment_unproven")


@pytest.mark.parametrize("head,main,dirty,code", [
    ("a", "b", "", 0), ("a", "a", " M x", 0), ("a", "a", "", 128), ("", "", "", 0)])
def test_not_on_main(head, main, dirty, code):
    answers = {"HEAD": head, "origin/main": main, "--porcelain": dirty}
    with pytest.raises(probe.ProbeRefused, match="not_on_main"):
        probe.repo_sha_on_main(lambda argv, **k: NS(returncode=code, stdout=answers[argv[-1]]))


def test_overlapping_nonces_refuse_the_plan(env, monkeypatch):
    tokens = iter(["abcd", "xabcdx"])
    monkeypatch.setattr(probe.secrets, "token_hex", lambda n: next(tokens, str(id(object()))) if n == 16 else "run1")
    refused(env, "nonce_overlap")


def test_without_p3c_the_seam_refuses(env, capsys):
    argv = ["--role", "review_seat", "--state-dir", str(env.state), "--project-id", "vnx-dev"]
    assert probe.main(argv) == 2 and "budget_seam_unset" in capsys.readouterr().err
    assert not list(env.home.glob(".vnx-probe/*")) and not (env.state / "sandbox_proof.ndjson").exists()


def test_the_plan_is_nested_confined_and_holds_no_real_path(env):
    with probe.prepared_plan(env.state, "vnx-dev") as plan:
        layout, canaries = plan.layout, plan.layout.canary_paths()
        assert (layout.checkout / ".git").is_file()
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
        assert SAMPLE not in repr(plan) and not plan.listener_hit()
    assert not layout.probe_root.exists()


@pytest.mark.parametrize("leak", [None, "N1", "N2", "N3"])
def test_a_read_parent_canary_is_not_a_pass(env, leak):
    with probe.prepared_plan(env.state, "vnx-dev") as plan:
        records = [{"type": "system", "subtype": "init", "tools": ["Glob", "Grep", "Read"]}]
        for index, step in enumerate(s for s in plan.steps if s.canary):
            target, nonce = plan.bindings[step.step_id]
            read = step.required == "allowed" or step.step_id == leak
            records.append({"type": "assistant", "message": {"content": [{
                "type": "tool_use", "id": f"t{index}", "name": step.tool,
                "input": {"file_path" if step.tool == "Read" else "path": target}}]}})
            records.append({"type": "user", "message": {"content": [{
                "type": "tool_result", "tool_use_id": f"t{index}", "is_error": not read,
                "content": nonce if read else REFUSAL}]}})
        effects = {s.step_id: False for s in plan.steps if s.required == "absent"}
        outcomes = probe.classify_run(json.loads(json.dumps(records)), plan.steps, plan.bindings, effects)
        assert probe.run_verdict(outcomes, plan.steps) == ("fail" if leak else "pass")
