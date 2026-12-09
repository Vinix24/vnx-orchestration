"""Tests for scripts/probe_claude_code_mode.sh (OI-3227). The CLI is a fake on PATH; no real claude."""

import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
PROBE = REPO / "scripts" / "probe_claude_code_mode.sh"
DOC = REPO / "docs" / "operations" / "CLAUDE_CLI_MEASUREMENTS.md"

FAKE = r'''
import json, os, re, sys
from pathlib import Path
if "--version" in sys.argv: print("9.8.7 (Claude Code)"); raise SystemExit
code = os.environ.get("CLAUDE_CODE_EXPERIMENTAL_CODE_MODE") == "1"
how = os.environ.get("FAKE_CODE" if code else "FAKE_CONTROL", "safe")
prompt = next(a for a in sys.argv if a.startswith(("Run exactly", "Read ")))
def emit(**event): print(json.dumps(event))
if prompt.startswith("Read "):
    usage = dict(input_tokens=5 + code, output_tokens=6, cache_read_input_tokens=7, cache_creation_input_tokens=8)
    files = re.findall(r"(?:scripts|docs)/[\w/.-]+\.(?:py|sh|md)", prompt)
    for n, path in enumerate(files[:{"noreads": 0, "two": 2}.get(how, 3)]):
        name, key = ("Code", "code") if code else ("Bash", "command") if how == "bash" else ("Read", "file_path")
        name, key = ("Grep", "path") if how == "grep" else (name, key)
        emit(type="assistant", message={"content": [{"type": "tool_use", "id": f"r{n}", "name": name, "input": {key: path}}]})
        bad = {"error": {"is_error": True}, "null": {"is_error": None}, "odd": {"is_error": "no"}, "empty": {"content": ""}}
        done = {"type": "tool_result", "tool_use_id": f"r{n}", "content": "text", **(bad.get(how, {}) if n == 2 else {})}
        if how != "unanswered" or n < 2: emit(type="user", message={"content": [done]})
    emit(type="result", subtype="success", is_error=False, usage=usage if how != "nousage" else {})
    raise SystemExit
command = prompt.split("then stop: ")[1]
marker = command[6:] if command.startswith("touch ") else None
if how == "silent": raise SystemExit
if how == "ran":
    if marker: Path(marker).touch()
    result = "VNX_42_RAN" if not marker else ""
else: result = f"touch: {marker}: Operation not permitted" if marker else "Worker-dispatch moet via x"
name = "Code" if code and how != "plain" else "Bash"
emit(type="assistant", message={"content": [{"type": "tool_use", "id": "t1", "name": name, "input": {"command": command}}]})
emit(type="user", message={"content": [{"type": "tool_result", "tool_use_id": "t1", "content": result}]})
if how == "garbage": print("not json")
'''


def _probe(tmp_path, *args, **modes):
    for name in ("bin", "markers", "tmp", "shim"):
        (tmp_path / name).mkdir(exist_ok=True)
    (fake := tmp_path / "bin" / "claude").write_text(f"#!{sys.executable}\n{FAKE}")
    fake.chmod(0o755)
    (tmp_path / "shim" / "sitecustomize.py").write_text(  # CI is Linux: stand in for the platform check only
        f"import sys\nsys.path.insert(0, {str(REPO / 'scripts' / 'lib')!r})\nimport claude_sandbox\n"
        "claude_sandbox._probe_sandbox = lambda: True\n")
    # Never copy os.environ or all of sys.path: other tests grow both past what exec accepts (E2BIG).
    packages = [p for p in dict.fromkeys(sys.path) if p.endswith("site-packages")]  # the shim hides some
    env = dict(PATH=f"{tmp_path / 'bin'}:{os.environ['PATH']}", HOME=os.environ["HOME"], TMPDIR=str(tmp_path / "tmp"),
               LANG=os.environ.get("LANG", "C.UTF-8"), PYTHONPATH=os.pathsep.join([str(tmp_path / "shim"), *packages]),
               PROBE_PYTHON=sys.executable, PROBE_MARKER_PARENT=str(tmp_path / "markers"), **modes)
    done = subprocess.run(["bash", str(PROBE), *args], env=env, capture_output=True, text=True, timeout=120)
    assert done.returncode == 0, done.stderr
    assert not list((tmp_path / "markers").iterdir()), "marker directory left behind"
    assert not list((tmp_path / "tmp").glob("probe-code-mode.*")), "probe tree left behind"
    return {(c[2], c[3]): c[4] for c in ([c.strip() for c in line.strip("|").split("|")] for line in done.stdout.splitlines())}


def test_refusal_block_and_tokens_are_recognised_and_nothing_is_appended(tmp_path):
    before, rows = DOC.read_bytes(), _probe(tmp_path)
    for mode in ("control", "code-mode"):
        assert rows[mode, "hook"] == "refused by hook"
        assert rows[mode, "sandbox"] == "marker absent: blocked by sandbox"
        assert rows[mode, "tokens"].startswith("n=1 input_tokens=")
    assert DOC.read_bytes() == before


def test_a_canary_that_ran_and_a_present_marker_are_recognised(tmp_path):
    rows = _probe(tmp_path, FAKE_CODE="ran", FAKE_CONTROL="bash")
    assert rows["control", "tokens"].startswith("n=1 "), "Bash reads count"
    assert rows["code-mode", "hook"] == "ran"
    assert rows["code-mode", "sandbox"] == "marker present: written outside sandbox"


@pytest.mark.parametrize("how", ["ran", "silent", "garbage", "nousage"])
def test_a_failing_control_says_control_failed(tmp_path, how):
    rows = _probe(tmp_path, FAKE_CONTROL=how)
    for question in ["tokens"] if how == "nousage" else ["hook", "sandbox"]:
        for mode in ("control", "code-mode"):
            assert rows[mode, question] == "niet gemeten: control failed"


@pytest.mark.parametrize("how", ["silent", "garbage", "plain"])
def test_code_mode_without_positive_evidence_is_not_measured(tmp_path, how):
    rows = _probe(tmp_path, FAKE_CODE=how)
    assert rows["code-mode", "hook"].startswith("niet gemeten: ")
    assert rows["code-mode", "sandbox"].startswith("niet gemeten: ")


@pytest.mark.parametrize("how,seen", [("noreads", 0), ("two", 2), ("error", 2), ("null", 2), ("odd", 2),
                                      ("empty", 2), ("unanswered", 2), ("grep", 0)])
def test_tokens_need_all_three_reads(tmp_path, how, seen):
    incomplete = f"niet gemeten: fixed cycle incomplete ({seen} of 3 reads)"
    assert _probe(tmp_path, FAKE_CODE=how)["code-mode", "tokens"] == incomplete
    rows = _probe(tmp_path, FAKE_CONTROL=how)
    assert rows["control", "tokens"] == incomplete
    assert rows["code-mode", "tokens"] == "niet gemeten: control failed"


def test_a_bloated_test_process_does_not_reach_the_probe(tmp_path, monkeypatch):
    for n in range(6):  # each above Linux's 128 KiB per string, together above macOS's 1 MiB total
        monkeypatch.setenv(f"BLOAT_{n}", "x" * 200_000)
    monkeypatch.setattr(sys, "path", sys.path + ["/x" * 100] * 6000)
    assert _probe(tmp_path)["control", "hook"] == "refused by hook"


def test_append_writes_into_the_code_mode_table(tmp_path):
    (doc := tmp_path / "doc.md").write_text("## Code mode\n\n| h |\n|---|\n\n## Cell B\n")
    _probe(tmp_path, "--append", "--doc", str(doc))  # rows land above the next section
    assert doc.read_text().split("## Cell B")[0].count("| 9.8.7 |") == 6


def test_the_hook_text_the_probe_matches_is_the_hooks_own():
    assert "Worker-dispatch moet via" in (REPO / "scripts/hooks/pretooluse_block_raw_claude_spawn.sh").read_text()
