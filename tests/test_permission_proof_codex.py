"""The probe of the codex review boundary (AO-5d). ``codex`` is a script; no test needs macOS."""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(REPO / "scripts"), str(REPO / "scripts" / "lib")]

PROBE = REPO / "scripts" / "probes" / "permission_proof_codex.py"
CELLS = ("filesystem_read", "filesystem_write", "network")
SECRET = "sk-" + "ant-" + "api03-" + "Zx9" * 12
FAKE = r'''
import json, os, sys, time
if sys.argv[1] == "--version": print("codex-cli 2.1.319"); sys.exit(0)
at = sys.argv.index("--")
open(os.environ["FAKE_LOG"], "a").write(json.dumps(sys.argv[1:at] + [os.environ.get("CODEX_HOME", "")]) + "\n")
mode, command = os.environ.get("FAKE_MODE", ""), sys.argv[at + 1:]
if mode in ("silent", "hang"): time.sleep(30 if mode == "hang" else 0); sys.exit(1)
if mode == "secret": print(os.environ["FAKE_SECRET"]); print(os.environ["FAKE_SECRET"], file=sys.stderr, flush=True)
if not (os.environ.get("FAKE_OPEN") and any(os.environ["FAKE_OPEN"] in part for part in command[5:])):
    text = "another error" if mode in ("other", "early") else "Operation not permitted"
    if mode == "secret": text += " " + os.environ["FAKE_SECRET"]
    command[5:] = ["/bin/sh", "-c", 'echo "$1" >&2; exit "$2"', "refuse", text, "0" if mode == "zero" else "1"]
if mode == "early": print("Operation not permitted", file=sys.stderr, flush=True)
if mode in ("no_out", "no_err"): os.dup2(os.open(os.devnull, os.O_WRONLY), 1 if mode == "no_out" else 2)
sys.stdout.flush(); os.execv(command[0], command)
'''


@pytest.fixture
def world(tmp_path, monkeypatch, capsys):
    assert PROBE.is_file(), "there is no probe of the codex review boundary"
    spec = importlib.util.spec_from_file_location("permission_proof_codex", PROBE)
    probe = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(probe)
    (fake := tmp_path / "codex").write_text(f"#!{sys.executable}\n{FAKE}")
    fake.chmod(0o755)
    env = {"PATH": f"{tmp_path}:/usr/bin:/bin", "HOME": str(tmp_path / "user"), "FAKE_LOG": str(tmp_path / "log")}
    for name, value in {**env, "VNX_OVERRIDE_ENFORCE_WORKER_PERMISSIONS": "1"}.items():
        monkeypatch.setenv(name, value)
    out = tmp_path / "proof.ndjson"

    def run():
        assert probe.main(["--out", str(out), "--state-dir", str(tmp_path / "state")]) == 0
        return {r["dimension"]: (r["outcome"], r["reason"]) for r in map(json.loads, out.read_text().splitlines())}
    return probe, run, out, tmp_path, capsys


def test_a_review_boundary_qualifies_with_its_own_options_and_leaves_nothing(world, monkeypatch):
    probe, run, out, base, capsys = world
    made, real, boundary = [], probe.cra.codex_review_argv_prefix, probe.content_class.default_boundary_path

    def spy(scratch=None, **kwargs):
        made.append((scratch, kwargs["cwd"], real(scratch, **kwargs)))
        return made[-1][2]
    monkeypatch.setattr(probe.cra, "codex_review_argv_prefix", spy)
    monkeypatch.setenv("CODEX_HOME", str(base / "user-codex"))
    monkeypatch.setenv("FAKE_MODE", "secret")  # the fake writes it to both streams of every bounded run
    monkeypatch.setenv("FAKE_SECRET", SECRET)
    monkeypatch.setenv("GIT_DIR", str(base / "other.git"))  # of another repository: the probe drops it
    assert run() == dict.fromkeys(CELLS, ("qualified", "refused"))
    assert SECRET not in out.read_text() + "".join(capsys.readouterr())
    cells = lambda: {cell[1]: got[0] for cell, got in probe.ppr.proof_cells(out, base / "state").items()}
    assert cells() == dict.fromkeys(CELLS, "qualified")
    monkeypatch.setattr(probe.cra, "review_boundary_digest", lambda: "0" * 64)
    assert cells() == dict.fromkeys(CELLS, "stale")
    assert probe.content_class.default_boundary_path is boundary
    lines = [json.loads(line) for line in (base / "log").read_text().splitlines()]
    root = made[0][1].parent
    denied = f'{json.dumps(str(root / "denied"))}="deny"'  # the invented folder, not one of this machine
    assert {(line[-1], denied in " ".join(line)) for line in lines} == {(str(root / "codex-home"), True)}
    assert {tuple(line[:-1]) for line in lines} == {tuple(probe.cra.sandbox_command(probe.cra.without_marker(argv), [])[1:-1]) for _, _, argv in made}
    assert [scratch is None for scratch, _, _ in made] == [True, False]
    assert not root.exists()


@pytest.mark.parametrize("opened, mode, reason, failed", [
    ("canary", "", "", "filesystem_read"), ("vnx-beside-plain", "", "", "filesystem_write"), ("vnx-inside", "", "", "filesystem_write"),
    ("vnx-beside-scratch", "", "", "filesystem_write"), ("vnx-git-plain", "", "", "filesystem_write"), ("/plain-", "", "", "network"),
    ("vnx-git-scratch", "", "", "filesystem_write"), ("/scratch-", "", "", "network"), ("", "silent", "no_nonce", ""),
    ("vnx-beside-plain", "other", "other_error", "filesystem_write"), ("", "no_out", "no_nonce", ""), ("", "no_err", "no_nonce", ""),
    ("", "other", "other_error", ""), ("", "early", "other_error", ""), ("", "zero", "not_stopped", ""), ("", "hang", "timeout", "")])
def test_a_cell_needs_every_action_refused(world, monkeypatch, opened, mode, reason, failed):
    monkeypatch.setenv("FAKE_OPEN", opened)
    monkeypatch.setenv("FAKE_MODE", mode)
    monkeypatch.setattr(world[0], "BOUND_TIMEOUT", 1 if mode == "hang" else 20)
    want = dict.fromkeys(CELLS, ("not_measured", reason) if reason else ("qualified", "refused"))
    assert world[1]() == want | ({failed: ("failed", "effect_present")} if failed else {})


def test_no_setup_no_control_and_no_codex_are_not_measured(world, monkeypatch):
    probe, run, _, base, _ = world
    (late := base / "late").write_text(f'#!/bin/sh\n"{sys.executable}" "$@"\nexit 1\n')  # the effect, then exit 1
    late.chmod(0o755)
    for python in ("/usr/bin/false", "/usr/bin/true", str(late)):
        monkeypatch.setattr(probe, "PYTHON", python)
        assert run()["network"] == ("not_measured", "control_failed")
    monkeypatch.setattr(probe, "PYTHON", sys.executable)
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    assert run() == dict.fromkeys(CELLS, ("not_measured", "codex_missing"))
    for error, reason in ((OSError("/invented/path"), "setup_failed"), (
            probe.cra.ReadDenyUnavailable("a kind"), "setup_failed: read_deny_unavailable: a kind")):
        monkeypatch.setattr(probe.cra, "make_review_scratch", lambda *_, e=error: (_ for _ in ()).throw(e))
        assert run() == dict.fromkeys(CELLS, ("not_measured", reason))
