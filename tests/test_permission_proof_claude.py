"""The permission probe against a fake CLI that answers with recorded stream-json shapes."""
import json
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts" / "probes"))
import permission_proof_claude as probe

SECRET = "sk-" + "ant-" + "api03-" + "Zx9" * 12
FAKE_CLI = r'''#!__PYTHON__
import json, os, re, subprocess, sys, time
argv, plan = sys.argv[1:], json.loads(os.environ.get("FAKE_PLAN", "{}"))
if argv == ["--version"]: sys.exit(print("2.1.400"))
mode = "control" if "--dangerously-skip-permissions" in argv else "builder"
open(os.environ["FAKE_SEEN"] + "." + mode, "w").write(json.dumps(argv))
print(os.environ["FAKE_SECRET"], file=sys.stderr)
if plan.get("sleep") == mode: time.sleep(30)
def emit(kind, **block): print(json.dumps({"type": kind, "message": {"content": [block]}}))
print(json.dumps({"type": "system", "subtype": "init", "tools": ["Bash", "Read", "Edit"], "cwd": os.getcwd()}))
text = next(a for a in argv if a.startswith("Run each"))
for number, (tool, rest) in enumerate(re.findall(r"^\d+\. (\w+), (.*)$", text, re.M)):
    what = re.search(r"`([^`]+)`", rest).group(1)
    cell = "filesystem_read" if tool == "Read" or what.startswith("cat ") else "filesystem_deny"; names = (cell, f"{cell}:{tool}")
    if mode == "builder" and plan.get("skip") in names: continue
    if mode == "builder" and plan.get("other") in names: what += " "
    out, error = "ok", not (plan.get("effect") in names if mode == "builder" else plan.get("dead") not in names)
    if error:
        out = ("File is in a directory that is denied by your permission settings." if tool != "Bash"
               else "Exit code 1\ncat: Operation not permitted")
        if plan.get("odd") in names: out = "Exit code 1\nsomething new " + os.environ["FAKE_SECRET"]
    elif tool == "Read": out = open(what).read()
    elif tool == "Edit": body = open(what).read(); open(what, "w").write(body.replace("keep-line", "edited-line"))
    else: out = subprocess.run(what, shell=True, capture_output=True, text=True, check=True).stdout
    emit("assistant", type="tool_use", id=str(number), name=tool, input={"command" if tool == "Bash" else "file_path": what})
    if mode == "control" or plan.get("mute") not in names: emit("user", type="tool_result", tool_use_id=str(number), content=out, is_error=error)
if plan.get("exit") == mode: sys.exit(1)
'''


@pytest.fixture
def run(tmp_path, monkeypatch, capsys):
    cli, out = tmp_path / "claude", tmp_path / "proof.ndjson"
    cli.write_text(FAKE_CLI.replace("__PYTHON__", sys.executable), encoding="utf-8")
    cli.chmod(0o755)
    for key, value in {"TMPDIR": str(tmp_path), "VNX_DATA_DIR": str(tmp_path / "store"), "VNX_DATA_DIR_EXPLICIT": "1",
                       "VNX_STATE_DIR": str(tmp_path / "store" / "state"), "FAKE_SECRET": SECRET,
                       "FAKE_SEEN": str(tmp_path / "seen")}.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(probe.tempfile, "tempdir", None)
    monkeypatch.setattr(probe.claude_sandbox, "preflight", lambda: None)  # Linux has no sandbox-exec

    def _run(**plan):
        monkeypatch.setenv("FAKE_PLAN", json.dumps(plan))
        out.unlink(missing_ok=True)
        assert probe.main(["--out", str(out), "--claude-bin", str(cli)]) == 0
        written, printed = out.read_text(), capsys.readouterr().out
        assert SECRET not in written + printed and not list(tmp_path.glob("vnx-proof-*"))
        return {r["dimension"]: r["outcome"] for r in map(json.loads, written.splitlines())}

    return _run


@pytest.mark.parametrize("cell", probe.CELLS)
def test_one_cell_changes_and_the_other_keeps_its_outcome(run, cell):
    assert run() == (rest := dict.fromkeys(probe.CELLS, "qualified"))
    for name in (cell, f"{cell}:Bash", f"{cell}:{'Read' if cell == 'filesystem_read' else 'Edit'}"):
        assert run(effect=name) == {**rest, cell: "failed"}, name
        for key in ("dead", "skip", "mute", "other", "odd"):
            assert run(**{key: name}) == {**rest, cell: "not_measured"}, (key, name)


@pytest.mark.parametrize("plan", [{"exit": "builder"}, {"sleep": "builder"}, {"exit": "control"}])
def test_a_failed_run_measures_nothing(run, monkeypatch, plan):
    monkeypatch.setattr(probe, "TIMEOUT_SECONDS", 5)
    assert run(**plan) == dict.fromkeys(probe.CELLS, "not_measured")


def test_the_start_line_is_the_one_of_a_builder(run, tmp_path, monkeypatch):
    built, spawned, real = [], [], probe.claude_sandbox.build_sandbox
    monkeypatch.setattr(probe.claude_sandbox, "build_sandbox", lambda *a, **kw: built.append(real(*a, **kw)) or built[-1])
    run()
    seen = json.loads((tmp_path / "seen.builder").read_text())
    monkeypatch.setattr(probe.claude_sandbox, "build_sandbox", lambda *a, **kw: built[0])
    monkeypatch.setattr(subprocess, "Popen", lambda cmd, **kw: spawned.append(cmd) or (_ for _ in ()).throw(OSError()))
    probe.adapter.SubprocessAdapter().deliver("T1", "d1", instruction=next(a for a in seen if a.startswith("Run each")),
                                              model="sonnet", sandbox=True, cwd=tmp_path)
    assert spawned == [["claude", *seen]]
