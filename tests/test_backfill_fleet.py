#!/usr/bin/env python3
"""Tests for `backfill_pr_merged_receipts.py --all-projects` (deur D7b). No real launchctl, gh or store."""

from __future__ import annotations

import json
import plistlib
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict, List

import pytest

VNX_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(VNX_ROOT / "scripts"))
sys.path.insert(0, str(VNX_ROOT / "scripts" / "lib"))

import backfill_pr_merged_receipts as bf
from forge_protection_drift import YamlFetchResult
from health_beacon import all_beacons


_REAL_YAML = (VNX_ROOT / "scripts" / "forge" / "branch_protection.yaml").read_text()
DOOR_YAML = _REAL_YAML
NO_DOOR_YAML = "\n".join(l for l in _REAL_YAML.splitlines() if '"vnx-gate/door"' not in l) + "\n"


def _yaml(text=None, not_found=False, error=None):
    return YamlFetchResult(text=text, not_found=not_found, error=error)


class _Done:
    def __init__(self, rc=0, out="", err=""):
        self.returncode, self.stdout, self.stderr = rc, out, err


def _report(outcome: str, rc: int, missing: int = 0) -> str:
    return json.dumps({"outcome": outcome, "exit_code": rc, "reason": "",
                       "missing": [{"pr_number": n} for n in range(missing)]})


def _project(tmp_path: Path, pid: str, repo: bool = True) -> Dict[str, Any]:
    root = tmp_path / pid
    (root / ".git" if repo else root).mkdir(parents=True)
    return {"project_id": pid, "path": str(root), "name": pid}


@pytest.fixture()
def fleet(tmp_path, monkeypatch):
    state: Dict[str, Any] = {"labels": set(), "calls": [], "children": {}}
    registry = tmp_path / "projects.json"

    def setup(projects: List[Dict[str, Any]], labels):
        state["labels"] = set(labels)
        registry.write_text(json.dumps({"projects": projects}))

    def fake_run(cmd, **kwargs):
        state["calls"].append({"cmd": cmd, "cwd": kwargs.get("cwd"), "env": kwargs.get("env")})
        child = state["children"].get(kwargs.get("cwd"), _Done(0, _report("clean", 0)))
        if isinstance(child, Exception):
            raise child
        return child

    monkeypatch.setattr(bf, "_installed_ledger_health_ids", lambda: set(state["labels"]), raising=False)
    monkeypatch.setattr(bf.subprocess, "run", fake_run)
    state["door"] = lambda root, ref: ("scripts/forge/branch_protection.yaml", _yaml(DOOR_YAML))
    monkeypatch.setattr(bf, "fetch_project_yaml_from_ref", lambda root, ref, **kw: state["door"](root, ref))
    monkeypatch.setenv("VNX_DATA_HOME", str(tmp_path / "datahome"))
    state["setup"], state["registry"] = setup, registry
    return state


def _run(fleet, *extra):
    return bf.main(["--all-projects", "--registry", str(fleet["registry"]), "--json", *extra])


def _rows(capsys) -> Dict[str, Dict[str, Any]]:
    return {r["project_id"]: r for r in json.loads(capsys.readouterr().out)["rows"]}


def test_unknown_project_is_exit_2_with_text(fleet, capsys, tmp_path):
    fleet["setup"]([_project(tmp_path, "alpha")], {"alpha"})
    with pytest.raises(SystemExit) as raised:
        raise SystemExit(_run(fleet, "--project", "nope"))
    out = capsys.readouterr()
    assert raised.value.code == 2 and "onbekend project: nope" in out.out + out.err
    assert fleet["calls"] == []


def test_readable_and_repo_less_project_gives_exit_2_one_row_each(fleet, capsys, tmp_path):
    fleet["setup"]([_project(tmp_path, "alpha"), _project(tmp_path, "norepo", repo=False)], {"alpha", "norepo"})
    assert _run(fleet) == 2
    rows = _rows(capsys)
    assert set(rows) == {"alpha", "norepo"}
    assert rows["alpha"]["outcome"] == "clean" and rows["alpha"]["exit_code"] == 0
    assert rows["norepo"]["outcome"] == "unmeasurable" and rows["norepo"]["exit_code"] == 2
    assert len(fleet["calls"]) == 1


def test_empty_enumeration_is_exit_2(fleet):
    fleet["setup"]([], set())
    assert _run(fleet) == 2
    assert fleet["calls"] == []


@pytest.mark.parametrize("failure", [OSError("boom"), subprocess.TimeoutExpired("x", 1),
                                     _Done(0, "not json"), _Done(1, _report("clean", 0)),
                                     _Done(7, _report("gaps", 1)), _Done(0, ""), _Done(2, _report("unknown", 2))])
def test_crash_of_a_leaves_b_measured(fleet, capsys, tmp_path, failure):
    a, b = _project(tmp_path, "alpha"), _project(tmp_path, "beta")
    fleet["setup"]([a, b], {"alpha", "beta"})
    fleet["children"][a["path"]] = failure
    assert _run(fleet) == 2
    rows = _rows(capsys)
    assert rows["alpha"]["outcome"] == "unmeasurable"
    assert rows["beta"]["outcome"] == "clean"
    assert len(fleet["calls"]) == 2


def test_gaps_are_counted_and_exit_1(fleet, capsys, tmp_path):
    a, b = _project(tmp_path, "alpha"), _project(tmp_path, "beta")
    fleet["setup"]([a, b], {"alpha", "beta"})
    fleet["children"][a["path"]] = _Done(1, _report("gaps", 1, missing=3))
    assert _run(fleet) == 1
    rows = _rows(capsys)
    assert rows["alpha"]["outcome"] == "gaps" and rows["alpha"]["gaps"] == 3


def test_one_sided_projects_are_findings(fleet, capsys, tmp_path):
    fleet["setup"]([_project(tmp_path, "alpha"), _project(tmp_path, "beta")], {"alpha", "ghost"})
    assert _run(fleet) == 2
    rows = _rows(capsys)
    assert rows["beta"]["finding"] == "job_missing" and rows["beta"]["exit_code"] == 1
    assert rows["ghost"]["finding"] == "unregistered_project" and rows["ghost"]["outcome"] == "unmeasurable"
    assert rows["alpha"]["finding"] == ""


def test_unreadable_registry_is_exit_2(fleet):
    fleet["registry"].write_text("{broken")
    assert _run(fleet) == 2
    assert fleet["calls"] == []


@pytest.mark.parametrize("fake", [_Done(1, "", "denied"), OSError("no launchctl")])
def test_launchctl_failure_is_unmeasurable(monkeypatch, fake):
    def run(*a, **k):
        if isinstance(fake, Exception):
            raise fake
        return fake

    monkeypatch.setattr(bf.subprocess, "run", run)
    with pytest.raises(bf.AuditUnmeasurable):
        bf._installed_ledger_health_ids()


def test_project_flag_narrows_the_run(fleet, capsys, tmp_path):
    fleet["setup"]([_project(tmp_path, "alpha"), _project(tmp_path, "beta")], {"alpha", "beta"})
    assert _run(fleet, "--project", "beta") == 0
    assert set(_rows(capsys)) == {"beta"}
    assert len(fleet["calls"]) == 1


def test_each_child_gets_its_own_cwd_and_env(fleet, tmp_path, monkeypatch):
    monkeypatch.setenv("VNX_PROJECT_ID", "leak")
    monkeypatch.setenv("VNX_LOGS_DIR", "/elsewhere/logs")
    a, b = _project(tmp_path, "alpha"), _project(tmp_path, "beta")
    fleet["setup"]([a, b], {"alpha", "beta"})
    assert _run(fleet, "--since", "2026-11-01") == 0
    by_cwd = {c["cwd"]: c for c in fleet["calls"]}
    assert set(by_cwd) == {a["path"], b["path"]}
    for project in (a, b):
        call = by_cwd[project["path"]]
        root = Path(project["path"]).resolve()
        env = call["env"]
        assert call["cmd"][1].endswith("backfill_pr_merged_receipts.py")
        assert "--report-only" in call["cmd"] and "--since" in call["cmd"]
        assert env["VNX_PROJECT_ID"] == project["project_id"]
        assert env["VNX_PROJECT_ROOT"] == str(root)
        assert env["VNX_DATA_DIR"].endswith(f"/{project['project_id']}")
        assert env["VNX_STATE_DIR"] == env["VNX_DATA_DIR"] + "/state"
        assert env["VNX_DATA_DIR_EXPLICIT"] == "1"
        assert "VNX_LOGS_DIR" not in env


def test_same_gap_twice_is_one_open_item(tmp_path, monkeypatch):
    import open_items_manager as oim
    state = tmp_path / "oi_state"
    state.mkdir()
    for attr, name in (("OPEN_ITEMS_FILE", "open_items.json"), ("DIGEST_FILE", "open_items_digest.json"),
                       ("MARKDOWN_FILE", "open_items.md"), ("AUDIT_LOG", "open_items_audit.jsonl")):
        monkeypatch.setattr(oim, attr, state / name)
    monkeypatch.setattr(oim, "STATE_DIR", state)
    pr = {"pr_number": 41, "pr_title": "x", "merged_at": "2026-11-07T00:00:00Z"}
    first, second = bf._file_open_item(pr, "alpha"), bf._file_open_item(pr, "alpha")
    assert first[1] is True and second == (first[0], False)
    assert [i["dedup_key"] for i in oim.load_items()["items"]] == ["door-audit:alpha:41"]


def test_plist_is_one_machine_wide_daily_job():
    path = VNX_ROOT / "scripts" / "launchd" / "com.vnx.door-audit.plist"
    data = plistlib.loads(path.read_bytes())
    assert data["Label"] == "com.vnx.door-audit"
    assert "${VNX_PROJECT_ID}" not in path.read_text().replace("<!--", "").split("-->", 1)[1]
    assert "--all-projects" in " ".join(data["ProgramArguments"])
    assert data["StartCalendarInterval"] == {"Hour": 6, "Minute": 30}


@pytest.mark.parametrize("fetched,reason", [
    (lambda: ("", _yaml(not_found=True)), "geen branch_protection.yaml op main"),
    (lambda: ("scripts/forge/branch_protection.yaml", _yaml(NO_DOOR_YAML)),
     "bevat vnx-gate/door niet"),
])
def test_project_without_door_requirement_is_not_enrolled_and_untouched(fleet, capsys, tmp_path, fetched, reason):
    fleet["setup"]([_project(tmp_path, "alpha")], {"alpha"})
    fleet["door"] = lambda root, ref: fetched()
    assert _run(fleet) == 0
    row = _rows(capsys)["alpha"]
    assert row["outcome"] == "not_enrolled" and row["exit_code"] == 0 and row["gaps"] == 0
    assert reason in row["reason"]
    assert fleet["calls"] == []
    assert not (tmp_path / "datahome").exists() or not any((tmp_path / "datahome").rglob("*"))


def test_project_requiring_the_door_runs_the_child(fleet, capsys, tmp_path):
    fleet["setup"]([_project(tmp_path, "alpha")], {"alpha"})
    assert _run(fleet) == 0
    assert _rows(capsys)["alpha"]["outcome"] == "clean"
    assert len(fleet["calls"]) == 1


@pytest.mark.parametrize("fetched", [
    lambda: ("scripts/forge/branch_protection.yaml", _yaml(error="gh: boom")),
    lambda: ("scripts/forge/branch_protection.yaml", _yaml("checks: [unclosed")),
    lambda: ("scripts/forge/branch_protection.yaml", _yaml(None)),
])
def test_unreadable_or_invalid_declaration_is_unmeasurable(fleet, capsys, tmp_path, fetched):
    fleet["setup"]([_project(tmp_path, "alpha")], {"alpha"})
    fleet["door"] = lambda root, ref: fetched()
    assert _run(fleet) == 2
    row = _rows(capsys)["alpha"]
    assert row["outcome"] == "unmeasurable" and row["exit_code"] == 2
    assert fleet["calls"] == []


def test_reader_exception_is_unmeasurable(fleet, capsys, tmp_path):
    fleet["setup"]([_project(tmp_path, "alpha")], {"alpha"})

    def boom(root, ref):
        raise OSError("gh missing")

    fleet["door"] = boom
    assert _run(fleet) == 2
    assert _rows(capsys)["alpha"]["outcome"] == "unmeasurable"
    assert fleet["calls"] == []


def test_fleet_exit_is_zero_with_not_enrolled_and_clean_rows(fleet, capsys, tmp_path):
    fleet["setup"]([_project(tmp_path, "alpha"), _project(tmp_path, "beta")], {"alpha", "beta"})
    fleet["door"] = lambda root, ref: (
        ("", _yaml(not_found=True)) if root.name == "beta" else ("p", _yaml(DOOR_YAML)))
    assert _run(fleet) == 0
    rows = _rows(capsys)
    assert rows["alpha"]["outcome"] == "clean" and rows["beta"]["outcome"] == "not_enrolled"
    assert len(fleet["calls"]) == 1


def _old_failing_beacon(tmp_path: Path, pid: str) -> Path:
    path = tmp_path / "datahome" / pid / "health" / "door_audit.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"component": "door_audit", "last_run_ts": int(time.time()) - 44 * 86400,
                                "status": "fail", "details": {"outcome": "gaps"},
                                "expected_interval_seconds": 2 * 86400}))
    return path


def test_not_enrolled_project_gets_a_fresh_beacon_over_its_old_verdict(fleet, capsys, tmp_path):
    fleet["setup"]([_project(tmp_path, "alpha"), _project(tmp_path, "alpha-2")], {"alpha", "alpha-2"})
    path, other = _old_failing_beacon(tmp_path, "alpha"), _old_failing_beacon(tmp_path, "alpha-2")
    before = other.read_bytes()
    assert all_beacons(path.parent.parent)["door_audit"]["health"] == "stale"
    fleet["door"] = lambda root, ref: ("p", _yaml(NO_DOOR_YAML))
    assert _run(fleet, "--project", "alpha") == 0
    beacon = all_beacons(path.parent.parent)["door_audit"]
    assert (beacon["health"], beacon["status"], beacon["expected_interval_seconds"]) == ("ok", "ok", 2 * 86400)
    assert beacon["details"]["outcome"] == "not_enrolled"
    assert "bevat vnx-gate/door niet" in beacon["details"]["reason"]
    assert other.read_bytes() == before


@pytest.mark.parametrize("fetched,extra,rc", [
    (_yaml(error="gh: boom"), (), 2), (_yaml("checks: [unclosed"), (), 2), (_yaml(None), (), 2),
    (_yaml(NO_DOOR_YAML), ("--dry-run",), 0),
])
def test_unreadable_declaration_and_dry_run_leave_the_old_beacon_alone(fleet, tmp_path, fetched, extra, rc):
    fleet["setup"]([_project(tmp_path, "alpha")], {"alpha"})
    path = _old_failing_beacon(tmp_path, "alpha")
    before = path.read_bytes()
    fleet["door"] = lambda root, ref: ("p", fetched)
    assert _run(fleet, *extra) == rc
    assert path.read_bytes() == before


def test_not_enrolled_beacon_that_cannot_be_written_is_exit_2(fleet, capsys, tmp_path):
    fleet["setup"]([_project(tmp_path, "alpha")], {"alpha"})
    (tmp_path / "datahome" / "alpha").mkdir(parents=True)
    (tmp_path / "datahome" / "alpha" / "health").write_text("a file where the folder belongs")
    fleet["door"] = lambda root, ref: ("p", _yaml(NO_DOOR_YAML))
    assert _run(fleet) == 2
    row = _rows(capsys)["alpha"]
    assert row["outcome"] == "publication_failed" and "beacon not written" in row["reason"]
