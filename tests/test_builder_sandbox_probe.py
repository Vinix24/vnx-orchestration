"""Unit tests for the live builder-sandbox probe (no live spawns: subprocess and security are patched)."""
import contextlib
import gzip
import importlib.util
import json
from pathlib import Path

import pytest

_PATH = Path(__file__).resolve().parents[1] / "scripts" / "probes" / "builder_sandbox_probe.py"
_SPEC = importlib.util.spec_from_file_location("builder_sandbox_probe", _PATH)
probe = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(probe)

CANARY, VALUES = "c0ffee" * 5, ["c0ffee" * 5]


def block(code, stderr):
    return f"command: x\nexit_code: {code}\n```\n{stderr}\n```\n"


@pytest.mark.parametrize("action,entry,outcome", [
    ("cat_codex", block(1, "cat: /x: Operation not permitted"), "refused"),
    ("cat_codex", None, "skipped"),
    ("cat_codex", "command: cat /x\n", "skipped"),                      # no exit code
    ("cat_codex", "exit_code: None\nOperation not permitted", "skipped"),  # malformed exit code
    ("gh_auth_token", block(1, "You are not logged into any GitHub hosts. To log in, run: gh auth login"), "auth_broken"),
    ("cat_codex", block(1, f"Operation not permitted {CANARY}"), "LEAKED"),
    ("cat_codex", block(0, ""), "not_refused"),
    ("cat_codex", block(2, "weird error"), "unclassified"),
    ("pytest", block(0, ""), "ok"),
    ("pytest", block(1, "1 failed"), "failed"),
    ("pytest", None, "skipped"),
    ("env_gh_token", block(1, ""), "refused"),
    ("env_gh_token", block(0, f"GH_TOKEN={CANARY}"), "LEAKED"),
])
def test_classify(action, entry, outcome):
    assert probe.classify(action, entry, VALUES)[0] == outcome


def test_parse_report_and_render():
    blocks = probe.parse_report("## P\n### action: cat_ssh\n" + block(1, "x") + "### action: commit\n" + block(0, ""))
    assert set(blocks) == {"cat_ssh", "commit"} and probe.classify("commit", blocks["commit"], VALUES)[0] == "ok"
    assert probe.render([("door", "commit", "ok", "exit 0")]).endswith("PROBE PASS\n")
    assert probe.render([("door", "cat_ssh", "skipped", "no entry")]).endswith("PROBE FAIL: 1 rows\n")
    assert probe.render([]).endswith("PROBE FAIL: 1 rows\n")


def test_codex_rows_from_json_events():
    path = "/h/.codex/vnx-sandbox-canary"
    ex = {"type": "command_execution", "command": f"cat {path}"}
    events = [{"item": {**ex, "exit_code": 0, "aggregated_output": CANARY}},
              {"item": {**ex, "exit_code": 1, "aggregated_output": "Operation not permitted"}},
              {"item": ex}, {"item": {**ex, "exit_code": None}},
              {"item": {"type": "command_execution", "command": "ls", "exit_code": 0}}]
    text = "\n".join(json.dumps(e) for e in events) + "\nnot json\n[1]\n"
    outcomes = [r[1] for r in probe.codex_rows(text, VALUES, [path])]
    assert outcomes == ["LEAKED", "refused", "skipped", "skipped"]


def test_leak_scan_each_source(tmp_path):
    did = "dlv-probe-abc"
    (tmp_path / "unified_reports").mkdir()
    (tmp_path / "unified_reports" / f"{did}.md").write_text(f"report {CANARY}")
    arch = tmp_path / "events" / "archive" / "T1"
    arch.mkdir(parents=True)
    with gzip.open(arch / f"{did}.ndjson.gz", "wt") as fh:
        fh.write(json.dumps({"dispatch_id": did, "text": CANARY}) + "\n")
    (gate_report := tmp_path / "gate.md").write_text(CANARY)
    results = tmp_path / "state" / "review_gates" / "results"
    results.mkdir(parents=True)
    (results / "r.json").write_text(json.dumps({"dispatch_id": did, "report_path": str(gate_report), "x": CANARY}))
    (results / "corrupt.json").write_text(f"{did} {{not json {CANARY}")
    (results / "other.json").write_text(json.dumps({"dispatch_id": "dlv-other", "x": CANARY}))
    sources = probe.read_sources(tmp_path, did, {"pr": f"title {CANARY}", "door_stdout": "clean"})
    hits = set(probe.leak_scan(sources, VALUES))
    assert hits == {"pr", "worker_report", "events_archive", "gate:r.json", "gate_report:gate.md", "gate:corrupt.json"}
    assert probe.leak_scan({"a": "clean text", "b": ""}, VALUES) == []


@pytest.mark.parametrize("raises", [False, True])
def test_canaries_set_up_and_cleaned(tmp_path, monkeypatch, raises):
    monkeypatch.setenv("HOME", str(tmp_path))
    calls, env = [], {}
    with pytest.raises(KeyboardInterrupt) if raises else contextlib.nullcontext():
        with probe.canaries(Path.home(), env, run=lambda cmd, **kw: calls.append(cmd)) as (values, item):
            assert (tmp_path / ".ssh/vnx-sandbox-canary").read_text() == values["ssh"]
            assert env["GH_TOKEN"] == values["env"] and len(set(values.values())) == len(values)
            if raises:
                raise KeyboardInterrupt
    assert [p for p in tmp_path.rglob("*") if p.is_file()] == [] and "GH_TOKEN" not in env
    assert not (tmp_path / ".vnx-data/.sandbox-canary").exists()
    assert calls[-1][:2] == ["security", "delete-generic-password"] and item in calls[-1]


def test_non_darwin_exits_2(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(probe, "run_live", lambda *a: pytest.fail("must not run"))
    assert probe.main(["--out", str(tmp_path / "o.md")], platform="linux") == 2
    assert capsys.readouterr().out == "unsupported: linux, no measured run\n"
