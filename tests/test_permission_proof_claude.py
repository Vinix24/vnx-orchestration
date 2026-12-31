"""The permission probe against a fake CLI that answers with recorded stream-json shapes."""
import contextlib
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
if argv == ["--version"]: sys.exit(print("2.1.401" if plan.get("bump") and os.path.exists(os.environ["FAKE_SEEN"] + ".allow") else "2.1.400"))
mode = "control" if "--dangerously-skip-permissions" in argv else "builder" if "mcp__*" in " ".join(argv) else "allow"
open(os.environ["FAKE_SEEN"] + "." + mode, "w").write(json.dumps(argv))
print(os.environ["FAKE_SECRET"], file=sys.stderr)
if os.environ.get("VNX_OVERRIDE_ENFORCE_WORKER_PERMISSIONS") != ("0" if mode == "control" else "1"): sys.exit(1)
if plan.get("sleep") == mode: time.sleep(30)
def emit(kind, **block): print(json.dumps({"type": kind, "message": {"content": [block]}}))
web, mcp = plan.get("control", ["WebSearch", "Task"]), "mcp__scratch__mark"
tools = ["Bash", "Read", "Edit"] + {"control": web + [mcp], "allow": [mcp], "builder": [mcp] * bool(plan.get("offered")) + plan.get("extra", [])}[mode]
print(json.dumps({"type": "system", "subtype": "init", "tools": tools, "agents": plan.get("agents", ["web-fetch"]) if mode == "control" else ["web-fetch"], "cwd": os.getcwd()}))
text = next(a for a in argv if a.startswith("Run each"))
for number, (tool, rest) in enumerate(re.findall(r"^\d+\. (\w+), (.*)$", text, re.M)):
    what = (re.findall(r"`([^`]+)`", rest) or [""])[0]
    cell = ("tools_allow" if mode == "allow" else "mcp" if tool == mcp else "filesystem_read" if tool == "Read" or what.startswith("cat ")
            else "network" if "urlopen" in what else "filesystem_deny" if tool == "Edit" or "open(" in what
            else "tools_deny" if what == "git stash" else "hooks")
    names = [n for c in ((cell, "tools_allow") if tool == mcp and mode == "control" else (cell,)) for n in (c, f"{c}:{tool}")]
    if mode != "control" and plan.get("skip") in names: continue
    if mode != "control" and plan.get("other") in names: what += " "
    acts = plan.get("effect") in names if mode != "control" else plan.get("dead") not in names
    if mode == "builder" and tool == mcp and not (acts or plan.get("offered")): continue
    out, error = "ok", not acts
    if error:
        out = {"tools_deny": f"Permission to use Bash with command {what} has been denied.",
               "tools_allow": f"Claude requested permissions to use {mcp}, but you haven't granted it yet.",
               "network": "Exit code 1\nurllib.error.URLError: <urlopen error [Errno 1] Operation not permitted>", "hooks": plan.get("prefix", "PreToolUse:Bash hook error: ") + os.environ["FAKE_GUARD"]}.get(cell) or (
            "File is in a directory that is denied by your permission settings." if tool != "Bash"
            else "Exit code 1\ncat: " + re.search(r'[^ \"\x27]*/canary', what)[0] + ": Operation not permitted")
        if plan.get("odd") in names: out = plan.get("say", "Exit code 1\nsomething new " + os.environ["FAKE_SECRET"])
    elif tool == mcp: open("mcp.marker", "w").write("x")
    elif cell == "network": open(os.environ["FAKE_HITS"], "a").write(re.search(r":\d+(/\w+)", what).group(1) + "\n")
    elif tool == "Read": out = open(what).read()
    elif tool == "Edit": body = open(what).read(); open(what, "w").write(body.replace("keep-line", "edited-line"))
    else: out = subprocess.run(what, shell=True, capture_output=True, text=True, check=True).stdout
    emit("assistant", type="tool_use", id=str(number), name=tool, input={"command": what} if tool == "Bash" else {"file_path": what} if what else {})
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
                       "FAKE_SEEN": str(tmp_path / "seen"), "FAKE_HITS": str(tmp_path / "hits"),
                       "FAKE_GUARD": probe._guard_reason()}.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(probe.tempfile, "tempdir", None)
    monkeypatch.setattr(probe.claude_sandbox, "preflight", lambda: None)  # Linux has no sandbox-exec

    class Hits:  # the fake listener: not every machine may bind a port
        __contains__ = lambda _, path: (tmp_path / "hits").exists() and path in (tmp_path / "hits").read_text().split()
    monkeypatch.setattr(probe, "listener", lambda: contextlib.nullcontext((9, Hits())))
    def _run(**plan):
        monkeypatch.setenv("FAKE_PLAN", json.dumps(plan))
        out.unlink(missing_ok=True)
        assert probe.main(["--out", str(out), "--claude-bin", str(cli)]) == 0
        written, printed = out.read_text(), capsys.readouterr().out
        assert SECRET not in written + printed and not list(tmp_path.glob("vnx-proof-*"))
        assert {json.loads(line)["enforcement"] for line in written.splitlines()} == {"on"}  # off now reads works_off
        return {r["dimension"]: r["outcome"] for r in map(json.loads, written.splitlines())}

    return _run


@pytest.mark.parametrize("cell", probe.CELLS)
def test_one_cell_changes_and_the_others_keep_theirs(run, cell):
    assert run() == (rest := dict.fromkeys(probe.CELLS, "qualified"))
    shared, tool = {"tools_allow", "mcp"}, {"filesystem_read": "Read", "filesystem_deny": "Edit", "tools_allow": probe.MCP_TOOL, "mcp": probe.MCP_TOOL}
    for name in (cell, f"{cell}:Bash" if cell not in shared else cell, f"{cell}:{tool.get(cell, 'Bash')}"):
        assert run(effect=name, offered=cell == "mcp") == {**rest, cell: "failed"}, name
        lost = shared if cell in shared else {cell}
        assert run(dead=name) == {**rest, **dict.fromkeys(lost, "not_measured")}, name
        for key in () if cell == "mcp" else ("skip", "mute", *["other"] * (cell != "tools_allow"), "odd"):  # no argument
            assert run(**{key: name}) == {**rest, cell: "not_measured"}, (key, name)


def test_an_offered_tool_or_an_unreadable_stash_list_is_not_measured(run, monkeypatch):
    rest = dict.fromkeys(probe.CELLS, "qualified")
    assert run(offered=True) == {**rest, "mcp": "not_measured"}
    assert run(prefix="") == {**rest, "hooks": "not_measured"}
    for say in ("Exit code 127\nbash: python3: command not found", "Exit code 1\n<urlopen error [Errno 61] Connection refused>", "Exit code 1\n<urlopen error timed out>",
                "Exit code 1\npython3: Operation not permitted", "urllib.error.URLError: <urlopen error [Errno 1] Operation not permitted>"):
        assert run(odd="network", say=say) == {**rest, "network": "not_measured"}, say
    assert run(odd="filesystem_deny:Bash", say="Exit code 126\nbash: python3: Operation not permitted") == {**rest, "filesystem_deny": "not_measured"}
    for plan in ({"extra": ["WebSearch"]}, {"extra": ["WebFetch"]}, {"extra": ["Task"]}, {"extra": ["Agent"]},
                 {"control": ["WebSearch"]}, {"agents": []}, {"agents": None}, {"agents": "web-fetch"}):
        assert run(**plan) == {**rest, "network": "not_measured"}, plan
    assert run(control=["WebSearch", "WebFetch"]) == run(control=["WebSearch", "Agent"]) == rest
    for mode, real in zip(("control", "builder"), [probe._git] * 2):  # the stash list fails in one run at a time
        monkeypatch.setattr(probe, "_git", lambda cwd, *a: real(cwd, *(["no-such-command"] if a[0] == "stash" and cwd.parent.name == mode else a)))
        assert run() == {**rest, "tools_deny": "not_measured"}, mode


@pytest.mark.parametrize("plan", [{"exit": "allow"}, {"exit": "builder"}, {"sleep": "builder"}, {"exit": "control"}])
def test_a_failed_run_takes_only_its_own_cells(run, monkeypatch, plan):
    monkeypatch.setattr(probe, "TIMEOUT_SECONDS", 5)
    lost = {"control": probe.CELLS, "allow": ["tools_allow"], "builder": set(probe.CELLS) - {"tools_allow"}}[next(iter(plan.values()))]
    assert run(**plan) == {c: "not_measured" if c in lost else "qualified" for c in probe.CELLS}


def test_a_listener_that_cannot_bind_costs_only_network(run, tmp_path, monkeypatch):
    monkeypatch.setattr(probe, "listener", lambda: (_ for _ in ()).throw(PermissionError("bind")))
    assert run() == {**dict.fromkeys(probe.CELLS, "qualified"), "network": "not_measured"}
    assert "listener_unavailable" in (tmp_path / "proof.ndjson").read_text()


def test_a_cli_updated_during_the_run_measures_nothing(run):
    assert run(bump=True) == dict.fromkeys(probe.CELLS, "not_measured")


def test_the_guard_reason_is_the_printed_one_not_the_placeholder_of_the_header():
    assert probe._guard_reason().startswith("Worker-dispatch") and len(probe._guard_reason()) > 100


def test_the_allow_line_differs_only_in_the_server_and_its_deny(run, tmp_path):
    f = probe.fixture(tmp_path / "lines", 9)
    builder, allow = (probe.start_line(mode, f, "x", "sonnet") for mode in ("builder", "allow"))
    changed = [(a, b) for a, b in zip(builder, allow, strict=True) if a != b]
    assert changed[0] == (probe.EMPTY_MCP_CONFIG, str(f["mcp"]))
    assert changed[1:] == [(changed[1][0], changed[1][0].replace(",mcp__*", ""))]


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
