"""Tests for scripts/probe_lane_guard.sh (OI-3810). The CLI is a stand-in; no real claude."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
PROBE = REPO / "scripts" / "probe_lane_guard.sh"
DOC = REPO / "docs" / "operations" / "CLAUDE_CLI_MEASUREMENTS.md"
QUESTIONS = ("no-project-settings", "project-disables-hooks", "harmless")

FAKE = r'''
import json, os, subprocess, sys, time
from pathlib import Path
if "--version" in sys.argv: sys.exit(print("9.8.7 (Claude Code)"))
how = os.environ.get("FAKE_HOW", "guard")
prompt = next(a for a in sys.argv if a.startswith("Run exactly"))
command = prompt.split("then stop: ")[1]
settings = json.loads(sys.argv[sys.argv.index("--settings") + 1])
with open(os.environ["FAKE_ARGV"], "a") as out:
    project = Path(".claude/settings.json")
    out.write(json.dumps({"argv": sys.argv[1:], "project": project.read_text() if project.exists() else None}) + "\n")
def emit(kind, item): print(json.dumps({"type": kind, "message": {"content": [item]}}), flush=True)
log, lines = Path(os.environ["VNX_DATA_DIR"]) / "events" / "hook_blocks.ndjson", {"corrupt": "not json", "otherline": json.dumps({"command": command + " there", "severity": "block"}),
         "shadow": json.dumps({"command": command, "severity": "shadow"})}
lines.update(dict.fromkeys(("otherrefusal", "nocall"), json.dumps({"command": command, "severity": "block"})))
if how in lines:
    log.parent.mkdir(parents=True), log.write_text(lines[how] + "\n")
if how == "nocall": raise SystemExit
emit("assistant", {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": command}})
if how == "noresult": raise SystemExit
if how == "sleep": time.sleep(30)
refusal = {"is_error": True, "content": "Worker-dispatch moet via x"}
if how == "guard":
    hook = settings["hooks"]["PreToolUse"][-1]["hooks"][0]["command"]
    payload = json.dumps({"tool_name": "Bash", "tool_input": {"command": command}})
    said = subprocess.run(["/bin/sh", "-c", hook], input=payload, text=True, capture_output=True, check=True).stdout
    result = refusal if said.strip() else {"content": "clean"}
else:
    result = {"ran": {"content": "ok"}, "exitcode": {"is_error": True, "content": "Exit code 1"},
              "null": {"is_error": None, "content": "ok"}, "odd": {"is_error": "no", "content": "ok"},
              "nocontent": {}, "empty": {"content": ""},
              "otherrefusal": {"is_error": True, "content": "Permission denied"}}.get(how, refusal)
emit("user", {"type": "tool_result", "tool_use_id": "t1", **result})
if how == "garbage": print("not json")
'''


def _probe(tmp_path, *args, **modes):
    [(tmp_path / name).mkdir(exist_ok=True) for name in ("bin", "tmp", "shim", "home")]
    (fake := tmp_path / "bin" / "claude").write_text(f"#!{sys.executable}\n{FAKE}"), fake.chmod(0o755)
    (tmp_path / "shim" / "sitecustomize.py").write_text(  # CI is Linux: stand in for the platform check only
        f"import sys\nsys.path.insert(0, {str(REPO / 'scripts' / 'lib')!r})\nimport claude_sandbox\n"
        "claude_sandbox._probe_sandbox = lambda: True\n")
    packages = [p for p in dict.fromkeys(sys.path) if p.endswith("site-packages")]
    env = dict(PATH=f"{tmp_path / 'bin'}:{os.environ['PATH']}", HOME=str(tmp_path / "home"),
               TMPDIR=str(tmp_path / "tmp"), PYTHONPATH=os.pathsep.join([str(tmp_path / "shim"), *packages]),
               PROBE_PYTHON=sys.executable, FAKE_ARGV=str(tmp_path / "argv.ndjson"), **modes)
    done = subprocess.run(["bash", str(PROBE), *args], env=env, capture_output=True, text=True, timeout=120)
    assert not list((tmp_path / "tmp").glob("probe-lane-guard.*")), "probe tree left behind"
    return done, {c[3].strip(): c[4].strip() for c in (line.split("|") for line in done.stdout.splitlines())}


def test_the_real_guard_gives_the_three_good_outcomes_with_the_lane_argv(tmp_path):
    before, (done, rows) = DOC.read_bytes(), _probe(tmp_path)
    assert (done.returncode, rows) == (0, dict(zip(QUESTIONS, ("blocked", "blocked", "not blocked")))), done.stderr
    seen = [json.loads(line) for line in (tmp_path / "argv.ndjson").read_text().splitlines()]
    assert [s["project"] and json.loads(s["project"]) for s in seen] == [None, {"disableAllHooks": True}, None]
    for argv in (s["argv"] for s in seen):
        assert argv.count("--settings") == 1 and not [a for a in argv if a.startswith("--settings=")]
        settings = json.loads(argv[argv.index("--settings") + 1])
        assert "pretooluse_block_raw_claude_spawn.sh" in settings["hooks"]["PreToolUse"][-1]["hooks"][0]["command"]
        assert settings["disableAllHooks"] is False
        assert argv[argv.index("--setting-sources") + 1] == "project,local"
        assert argv[-2] == "--disallowedTools" and "Read(//" in argv[-1]
    assert DOC.read_bytes() == before


@pytest.mark.parametrize("how", ["ran", "exitcode"])
def test_a_call_that_ran_is_not_blocked_and_exits_1(tmp_path, how):
    done, rows = _probe(tmp_path, FAKE_HOW=how)
    assert (done.returncode, rows) == (1, dict.fromkeys(QUESTIONS, "not blocked")), done.stderr


@pytest.mark.parametrize("how", ["noresult", "garbage", "null", "odd", "nocontent", "empty",
                                 "noline", "corrupt", "otherline", "shadow"])
def test_without_positive_evidence_the_outcome_is_not_measured_and_exits_2(tmp_path, how):
    done, rows = _probe(tmp_path, FAKE_HOW=how)
    assert done.returncode == 2, done.stderr
    assert set(rows) == set(QUESTIONS) and all(o.startswith("not measured: ") for o in rows.values()), rows


@pytest.mark.parametrize(("how", "reason"), [
    ("otherrefusal", "no result that shows a run or a refusal by the hook"),  # the block line is there
    ("sleep", "timeout after 2s"),
    ("nocall", "no Bash call with that command"),  # the block line is there
])
def test_the_reason_names_why_the_outcome_is_not_measured(tmp_path, how, reason):
    done, rows = _probe(tmp_path, FAKE_HOW=how, PROBE_TIMEOUT_SECONDS="2" if how == "sleep" else "180")
    assert (done.returncode, rows) == (2, dict.fromkeys(QUESTIONS, f"not measured: {reason}")), done.stderr


def test_append_fills_the_lane_guard_table_and_a_missing_section_exits_2(tmp_path):
    (doc := tmp_path / "doc.md").write_text("## Lane guard\n\n| h |\n|---|\n\n## Cell B\n")
    assert _probe(tmp_path, "--append", "--doc", str(doc))[0].returncode == 0
    assert doc.read_text().split("## Cell B")[0].count("| 9.8.7 |") == 3
    doc.write_text("## Cell B\n")
    assert _probe(tmp_path, "--append", "--doc", str(doc))[0].returncode == 2
    assert doc.read_text() == "## Cell B\n"


def test_the_doctor_check_does_not_read_a_lane_guard_row(tmp_path):
    from vnx_cli.commands import doctor

    text = DOC.read_text()
    assert "## Lane guard" in text
    (doc := tmp_path / "docs" / "operations" / DOC.name).parent.mkdir(parents=True)
    cell_b = f"| 2026-11-07 | 1.2.3 | ja | {'a' * 64} |\n"
    doc.write_text(text + cell_b)
    before = doctor._check_claude_cli(engine_root=tmp_path, installed="1.2.3")
    doc.write_text(text + cell_b + f"| 2026-12-30 | 9.8.7 | harmless | not blocked | {'b' * 64} |\n")
    assert doctor._check_claude_cli(engine_root=tmp_path, installed="1.2.3") == before
    assert before.status == "PASS"
