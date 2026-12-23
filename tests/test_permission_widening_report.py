"""AO-3 (ADR-117 decision 4): does a project widen its own worker permissions."""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "scripts" / "lib"))

import permission_policy as pp
import permission_posture_report as ppr
import worker_permissions as wp

BASE = {"allowed_tools": ["Read", "Edit"], "denied_tools": ["WebFetch"], "bash_allow_patterns": ["git*"],
        "bash_deny_patterns": ["rm -rf*"], "file_write_scope": ["scripts/**"], "mcp_servers": []}
BAD = ["", "a: [", "- a\n", "profiles: {dev: []}", "profiles: {1: {}}"]


def found(tmp_path, **change):
    rows = pp.find_widenings({**BASE, **change}, BASE, project="p", role="r", project_root=tmp_path / "root")
    return [(w.key, w.value) for w in rows]


@pytest.mark.parametrize("key,value,want", [
    ("allowed_tools", ["Read", "Edit", "Bash"], "Bash"), ("bash_allow_patterns", ["git*", "gh*"], "gh*"),
    ("mcp_servers", ["db"], "db"), ("denied_tools", [], "WebFetch"), ("bash_deny_patterns", ["x"], "rm -rf*"),
    ("file_write_scope", ["/etc/**"], "/etc/**"), ("file_write_scope", ["~/x"], "~/x"), ("file_write_scope", [], ""),
    ("file_write_scope", ["a/../../x"], "a/../../x"), ("file_write_scope", ["**/*.py"], "**/*.py"),
])
def test_widening(tmp_path, key, value, want):
    assert found(tmp_path, **{key: value}) == [(key, want)]


def test_no_widening(tmp_path):
    assert found(tmp_path, denied_tools=["WebFetch", "Bash"], allowed_tools=["Edit", "Read"]) == []
    assert found(tmp_path, file_write_scope=["docs/**", f"{tmp_path}/root/a/**", "a/../b"]) == []
    assert pp._FALLBACK_SCOPE == wp.FALLBACK_FILE_WRITE_SCOPE


@pytest.mark.parametrize("own,ship", [(["*"], None), (wp.FALLBACK_FILE_WRITE_SCOPE[::-1], None),
    (wp.FALLBACK_FILE_WRITE_SCOPE[1:], None), (None, None), (None, ["scripts/**"])])  # None: the fallback list
def test_fallback_scope_matches_runtime(tmp_path, own, ship):
    own, ship = ({"file_write_scope": s or wp.FALLBACK_FILE_WRITE_SCOPE} for s in (own, ship))
    allows = [wp.match_file_write_scope("/outside/file", wp.PermissionProfile(role="r", **s)) for s in (own, ship)]
    assert bool(pp.find_widenings(own, ship, project="p", role="r", project_root=tmp_path)) == (allows == [True, False])


def project(tmp_path, name, profiles=None, text=None):
    root = tmp_path / name
    (root / ".vnx").mkdir(parents=True)
    if profiles is not None:
        text = json.dumps({"profiles": profiles})  # JSON is YAML
    if text is not None:
        (root / ".vnx" / "worker_permissions.yaml").write_text(text)
    return root


@pytest.fixture(autouse=True)
def shipped(tmp_path, monkeypatch):
    path = project(tmp_path, "shipped", {"dev": BASE}) / ".vnx" / "worker_permissions.yaml"
    monkeypatch.setattr(ppr, "BASELINE_YAML", path)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))


def run(tmp_path, capsys, rows, *extra):
    registry = tmp_path / "projects.json"
    registry.write_text(json.dumps({"projects": [
        {"project_id": i, "path": str(p)} if p else {"project_id": i} for i, p in rows]}))
    code = ppr.main(["--projects", "--registry", str(registry), *extra])
    return code, capsys.readouterr().out


def test_missing_deny_and_project_only_role(tmp_path):
    same = {k: getattr(wp.default_code_worker_profile(), k) for k in pp.PROFILE_KEYS}
    root = project(tmp_path, "a", {"dev": {**BASE, "bash_deny_patterns": []}, "own": same})
    status, rows = ppr.project_widening("a", root)
    assert (status, [(w.role, w.value) for w in rows]) == ("widened", [("dev", "rm -rf*")])
    more = {**same, "allowed_tools": same["allowed_tools"] + ["WebFetch"]}
    root = project(tmp_path, "b", {"dev": BASE, "own": more})
    assert [(w.role, w.value) for w in ppr.project_widening("b", root)[1]] == [("own", "WebFetch")]


@pytest.mark.parametrize("text", BAD)
def test_bad_file_is_unreadable(tmp_path, text):
    assert ppr.project_widening("a", project(tmp_path, "a", text=text)) == ("unreadable", ())


@pytest.mark.parametrize("text", BAD + ["profiles: {}", None])  # None: no baseline file
def test_bad_baseline_is_unreadable(tmp_path, capsys, text):
    ppr.BASELINE_YAML.unlink() if text is None else ppr.BASELINE_YAML.write_text(text)
    code, out = run(tmp_path, capsys, [("a", project(tmp_path, "a"))])
    assert code == 2 and re.fullmatch(r"error: baseline cannot be read \([a-z-]+\)\ntotal: unreadable\n", out)


def test_outcomes_and_total(tmp_path, monkeypatch, capsys):
    plain, broken = project(tmp_path, "plain"), project(tmp_path, "broken")
    (broken / ".vnx" / "worker_permissions.yaml").symlink_to(tmp_path / "nowhere")
    fabric = project(tmp_path, "fabric", {})
    (fabric / ".vnx-project-id").write_text("vnx-dev\n")
    assert ppr.project_widening("vnx-dev", fabric)[0] == "widened"  # the marker alone is not enough
    (tmp_path / "home" / ".vnx").mkdir(parents=True)
    (tmp_path / "home" / ".vnx" / "projects.json").write_text(
        json.dumps({"projects": [{"project_id": "vnx-dev", "path": str(fabric)}]}))
    code, out = run(tmp_path, capsys, [("a", plain), ("same-path", plain), ("vnx-dev", fabric)])
    assert code == 0 and "no_project_file" in out and "fabric_source" in out and "same-path" not in out
    rows = [("a", plain), ("b", broken), ("c", tmp_path / "gone"), ("d", None)]
    code, out = run(tmp_path, capsys, rows)
    assert code == 2 and "total: unreadable" in out and out.count("not_scanned") == 2
    assert run(tmp_path, capsys, [("a", plain), ("c", tmp_path / "gone")])[0] == 1
    for variable in ("PROJECT_ROOT", "VNX_PROJECT_ROOT", "VNX_HOME"):
        monkeypatch.setenv(variable, str(fabric))
    assert run(tmp_path, capsys, rows) == (code, out)
    assert run(tmp_path, capsys, [])[0] == 2
    assert ppr.main(["--projects", "--registry", str(tmp_path / "none.json")]) == 2


def test_secret_never_shown(tmp_path, capsys):
    secret = "ghp_" + "a1B2" * 9
    wide = project(tmp_path, "a", {secret: {"allowed_tools": ["X"], "bash_allow_patterns": [f"echo {secret}*"]}})
    bad = project(tmp_path, "b", text=f"profiles: [{secret}\n")
    out_file = tmp_path / "report"
    for extra in ((), ("--json",)):
        code, out = run(tmp_path, capsys, [("a", wide), ("b", bad)], "--out", str(out_file), *extra)
        assert code == 2 and "<secret>" in out
        assert secret not in out + out_file.read_text()
