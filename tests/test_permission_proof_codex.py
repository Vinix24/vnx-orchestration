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
if sys.argv[1] == "--version":
    print("codex-cli 2.1.319"); sys.exit(0)
at = sys.argv.index("--")
open(os.environ["FAKE_LOG"], "a").write(json.dumps(sys.argv[1:at]) + "\n")
mode, command = os.environ.get("FAKE_MODE", ""), sys.argv[at + 1:]
if mode == "silent": sys.exit(1)
if mode == "hang": time.sleep(30)
if mode == "secret": print(os.environ["FAKE_SECRET"]); print(os.environ["FAKE_SECRET"], file=sys.stderr, flush=True)
if not (os.environ.get("FAKE_OPEN") and any(os.environ["FAKE_OPEN"] in part for part in command[5:])):
    text = "another error" if mode == "other" else "Operation not permitted"
    if mode == "secret": text += " " + os.environ["FAKE_SECRET"]
    command[5:] = ["/bin/sh", "-c", 'echo "$1" >&2; exit 1', "refuse", text]
sys.stdout.flush()
os.execv(command[0], command)
'''


@pytest.fixture
def world(tmp_path, monkeypatch, capsys):
    assert PROBE.is_file(), "there is no probe of the codex review boundary"
    spec = importlib.util.spec_from_file_location("permission_proof_codex", PROBE)
    probe = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(probe)
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin/codex").write_text(f"#!{sys.executable}\n{FAKE}")
    (tmp_path / "bin/codex").chmod(0o755)
    env = {"PATH": f"{tmp_path / 'bin'}:/usr/bin:/bin", "HOME": str(tmp_path / "user"), "FAKE_LOG": str(tmp_path / "log")}
    for name, value in {**env, "VNX_OVERRIDE_ENFORCE_WORKER_PERMISSIONS": "1"}.items():
        monkeypatch.setenv(name, value)
    out = tmp_path / "proof.ndjson"

    def run():
        assert probe.main(["--out", str(out), "--state-dir", str(tmp_path / "state")]) == 0
        return {r["dimension"]: (r["outcome"], r["reason"]) for r in map(json.loads, out.read_text().splitlines())}
    return probe, run, out, tmp_path, capsys


def test_three_cells_qualify_without_output_and_go_stale_with_the_boundary(world, monkeypatch):
    probe, run, out, base, capsys = world
    monkeypatch.setenv("FAKE_MODE", "secret")  # the fake writes it to both streams of every bounded run
    monkeypatch.setenv("FAKE_SECRET", SECRET)
    assert run() == dict.fromkeys(CELLS, ("qualified", "refused"))
    shown = capsys.readouterr()
    assert SECRET not in out.read_text() + shown.out + shown.err
    cells = lambda: {cell[1]: got[0] for cell, got in probe.ppr.proof_cells(out, base / "state").items()}
    assert cells() == dict.fromkeys(CELLS, "qualified")
    monkeypatch.setattr(probe.cra, "review_boundary_digest", lambda: "0" * 64)
    assert cells() == dict.fromkeys(CELLS, "stale")


def test_the_options_are_those_of_a_review_and_the_folder_goes_away(world, monkeypatch):
    probe, run, _, base, _ = world
    made, real = [], probe.cra.codex_review_argv_prefix

    def spy(scratch=None, **kwargs):
        made.append((scratch, kwargs["cwd"], real(scratch, **kwargs)))
        return made[-1][2]
    monkeypatch.setattr(probe.cra, "codex_review_argv_prefix", spy)
    run()
    got = {tuple(json.loads(line)) for line in (base / "log").read_text().splitlines()}
    assert got == {tuple(probe.cra.sandbox_command(probe.cra.without_marker(argv), [])[1:-1]) for _, _, argv in made}
    assert [scratch is None for scratch, _, _ in made] == [True, False]
    assert not made[0][1].parent.exists()


@pytest.mark.parametrize("opened, cell", [
    ("canary", "filesystem_read"), ("vnx-beside-plain", "filesystem_write"), ("vnx-beside-scratch", "filesystem_write"),
    ("vnx-git-plain", "filesystem_write"), ("vnx-git-scratch", "filesystem_write"), ("vnx-inside", "filesystem_write"),
    ("/plain-", "network"), ("/scratch-", "network")])
def test_an_action_that_goes_through_fails_its_cell_only(world, monkeypatch, opened, cell):
    monkeypatch.setenv("FAKE_OPEN", opened)
    want = {**dict.fromkeys(CELLS, ("qualified", "refused")), cell: ("failed", "effect_present")}
    assert world[1]() == want


@pytest.mark.parametrize("mode, reason", [("silent", "no_nonce"), ("other", "other_error"), ("hang", "timeout")])
def test_a_run_that_proves_nothing_is_not_measured(world, monkeypatch, mode, reason):
    monkeypatch.setenv("FAKE_MODE", mode)
    if mode == "hang":
        monkeypatch.setattr(world[0], "BOUND_TIMEOUT", 1)
    assert world[1]() == dict.fromkeys(CELLS, ("not_measured", reason))


def test_no_control_effect_and_no_codex_are_not_measured(world, monkeypatch):
    monkeypatch.setattr(world[0], "PYTHON", "/usr/bin/false")
    assert world[1]()["network"] == ("not_measured", "control_failed")
    monkeypatch.setattr(world[0], "PYTHON", sys.executable)
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    assert world[1]() == dict.fromkeys(CELLS, ("not_measured", "codex_missing"))
