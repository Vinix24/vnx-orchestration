"""SV-3a (scratch-volume): every worktree reader looks in all ``discovery_roots``.

One worktree lives under the default root (``<repo>/.vnx-data/worktrees``) and one under a temp
``VNX_WORKTREE_ROOT``. Each reader must see both; with the key unset it behaves as before.
"""
import argparse
import contextlib
import io
import json
import os
import re
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
for _p in (REPO_ROOT, REPO_ROOT / "scripts", REPO_ROOT / "scripts" / "lib"):
    sys.path.insert(0, str(_p))

PROJECT = "svproj"
KEY = "VNX_WORKTREE_ROOT"


def _git(cwd, *args):
    subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True)


@pytest.fixture()
def proj(tmp_path, monkeypatch):
    """A repo with one worktree under the default root and one under ``VNX_WORKTREE_ROOT``."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "tester")
    (repo / ".vnx-project-id").write_text(PROJECT + "\n", encoding="utf-8")
    t0 = repo / ".claude" / "terminals" / "T0"
    t0.mkdir(parents=True)
    (t0 / "CLAUDE.md").write_text("t0\n", encoding="utf-8")
    (repo / ".vnx-version").write_text("1.7.6\n", encoding="utf-8")
    (repo / ".gitignore").write_text(".vnx-data/\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "init")

    vol = tmp_path / "vol"
    (vol / PROJECT).mkdir(parents=True)
    old_wt = repo / ".vnx-data" / "worktrees" / "dispatch-old"
    new_wt = vol / PROJECT / "dispatch-new"
    old_wt.parent.mkdir(parents=True)
    _git(repo, "worktree", "add", "-q", "-b", "b-old", str(old_wt))
    _git(repo, "worktree", "add", "-q", "-b", "b-new", str(new_wt))

    for name in ("VNX_BENCH_WORKTREE_ROOT", "VNX_PROJECT_ID", "VNX_DISPATCH_TMP_ROOT"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.chdir(repo)
    monkeypatch.setenv(KEY, f"{vol}/{{project}}")
    return {"repo": repo, "vol": vol, "old": old_wt.resolve(), "new": new_wt.resolve(),
            "tmp": tmp_path, "mp": monkeypatch}


def _unset(proj):
    proj["mp"].delenv(KEY, raising=False)


# --------------------------------------------------------------------------- worktree_inventory


def test_inventory_classifies_worktrees_of_both_roots(proj):
    import worktree_inventory as wi

    entries = {e.path.name: e for e in wi.inventory(proj["repo"])}
    for name in ("dispatch-old", "dispatch-new"):
        assert entries[name].kind == wi.KIND_DISPATCH, name
        assert entries[name].owned is True, name


def test_inventory_key_unset_is_unchanged(proj):
    import worktree_inventory as wi

    _unset(proj)
    entries = {e.path.name: e for e in wi.inventory(proj["repo"])}
    assert entries["dispatch-old"].kind == wi.KIND_DISPATCH and entries["dispatch-old"].owned
    assert entries["dispatch-new"].kind == wi.KIND_OTHER and not entries["dispatch-new"].owned


def test_inventory_refuses_when_location_unreadable(proj):
    import worktree_inventory as wi

    proj["mp"].setenv(KEY, f"{proj['tmp']}/gone/{{project}}")
    with pytest.raises(wi.WorktreeInventoryError) as ei:
        wi.inventory(proj["repo"])
    assert "worktree_root_parent_missing" in str(ei.value)


# --------------------------------------------------------------------------- build_t0_state


def test_t0_state_finds_a_dispatch_worktree_in_either_root(proj, tmp_path):
    import build_t0_state as bts

    state = tmp_path / "state"
    state.mkdir()
    assert bts._has_dispatch_worktree("old", proj["repo"], state) is True
    assert bts._has_dispatch_worktree("new", proj["repo"], state) is True
    assert bts._has_dispatch_worktree("absent", proj["repo"], state) is False


def test_t0_state_key_unset_does_not_see_new_root(proj, tmp_path):
    import build_t0_state as bts

    _unset(proj)
    state = tmp_path / "state"
    state.mkdir()
    assert bts._has_dispatch_worktree("old", proj["repo"], state) is True
    assert bts._has_dispatch_worktree("new", proj["repo"], state) is False


def test_t0_state_unreadable_location_never_reads_as_no_worktree(proj, tmp_path):
    import build_t0_state as bts

    proj["mp"].setenv(KEY, f"{tmp_path}/gone/{{project}}")
    state = tmp_path / "state"
    state.mkdir()
    # No positive evidence of "no worktree": the dispatch must not be flagged stale.
    assert bts._has_dispatch_worktree("absent", proj["repo"], state) is True


# --------------------------------------------------------------------------- doctor


def _doctor_json(repo, capsys, monkeypatch):
    from vnx_cli.commands import doctor
    from vnx_cli.commands.doctor import vnx_doctor

    # The user-guard probe reads other accounts' config dirs: unrelated to worktree roots.
    monkeypatch.setattr(doctor, "_check_user_guard", lambda: doctor.Check("user_guard", "PASS", "stub"))
    vnx_doctor(argparse.Namespace(project_dir=str(repo), strict=False, json=True))
    out = capsys.readouterr().out
    return {c["name"]: c for c in json.loads(out[out.index("{"):])["checks"]}


def test_doctor_reports_worktrees_per_old_root(proj, capsys, monkeypatch):
    checks = _doctor_json(proj["repo"], capsys, monkeypatch)
    row = checks["worktrees:roots"]
    old_root = str(proj["old"].parent)
    assert row["status"] == "PASS"
    assert re.search(re.escape(old_root) + r": 1 worktree\(s\), 0 claim\(s\)", row["detail"])
    assert "cannot drop" in row["detail"]


def _roots_check(repo, data_root):
    from vnx_cli.commands import doctor

    return doctor._check_worktree_roots(Path(repo), Path(data_root))


def test_doctor_old_root_with_a_worktree_counts_nonzero_and_empty_one_zero(proj):
    (proj["tmp"] / "data" / "state").mkdir(parents=True)
    [check] = _roots_check(proj["repo"], proj["tmp"] / "data")
    assert f"{proj['old'].parent}: 1 worktree(s), 0 claim(s)" in check.detail
    _git(proj["repo"], "worktree", "remove", "--force", str(proj["old"]))
    [check] = _roots_check(proj["repo"], proj["tmp"] / "data")
    assert f"{proj['old'].parent}: 0 worktree(s), 0 claim(s)" in check.detail
    assert "may drop" in check.detail


def test_doctor_a_claim_alone_keeps_an_old_root(proj):
    claims = proj["tmp"] / "data" / "state" / "dispatch_worktree_claims"
    claims.mkdir(parents=True)
    _git(proj["repo"], "worktree", "remove", "--force", str(proj["old"]))
    (claims / "old.json").write_text(
        json.dumps({"dispatch_id": "old", "worktree_path": str(proj["old"])}), encoding="utf-8")
    [check] = _roots_check(proj["repo"], proj["tmp"] / "data")
    assert f"{proj['old'].parent}: 0 worktree(s), 1 claim(s)" in check.detail
    assert "cannot drop" in check.detail


def test_doctor_unreadable_claim_fails_instead_of_counting_zero(proj):
    claims = proj["tmp"] / "data" / "state" / "dispatch_worktree_claims"
    claims.mkdir(parents=True)
    (claims / "bad.json").write_text("{not json", encoding="utf-8")
    [check] = _roots_check(proj["repo"], proj["tmp"] / "data")
    assert check.status == "FAIL" and "bad.json" in check.detail


def test_doctor_refused_location_is_a_failure(proj):
    proj["mp"].setenv(KEY, f"{proj['tmp']}/gone/{{project}}")
    [check] = _roots_check(proj["repo"], proj["tmp"] / "data")
    assert check.status == "FAIL" and "worktree_root_parent_missing" in check.detail


def test_doctor_key_unset_has_no_old_root(proj):
    _unset(proj)
    [check] = _roots_check(proj["repo"], proj["tmp"] / "data")
    assert check.status == "PASS" and "no old root" in check.detail


# --------------------------------------------------------------------------- fleet_pin_audit


def _fleet_run(proj, capsys, extra=()):
    """Audit the registry (the fixture project plus *extra* paths) with a scan root that holds nothing."""
    import fleet_pin_audit as fpa

    store = proj["tmp"] / "store"
    for name in ("v1.7.5", "v1.7.6"):
        (store / "versions" / name).mkdir(parents=True)
        (store / "versions" / name / "VERSION").write_text(name.lstrip("v") + "\n", encoding="utf-8")
    os.symlink("versions/v1.7.6", store / "current")
    elsewhere = proj["tmp"] / "elsewhere"
    elsewhere.mkdir()
    registry = proj["tmp"] / "projects.json"
    registry.write_text(json.dumps({"projects": [{"name": PROJECT, "path": str(proj["repo"])}]
                                          + [{"name": p.name, "path": str(p)} for p in extra]}))
    fpa.FABRIC_SOURCE = proj["tmp"] / "fabric-src"
    code = fpa.main(["--store-root", str(store), "--registry", str(registry),
                     "--scan-root", str(elsewhere), "--json"])
    out, err = capsys.readouterr()
    return code, (json.loads(out)["projects"] if out else {}), err


def test_fleet_pin_audit_scan_finds_worktree_pins_in_the_new_root(proj, capsys):
    code, rows, _ = _fleet_run(proj, capsys)
    assert "dispatch-new" in rows, (code, sorted(rows))
    assert rows["dispatch-new"]["owner"] == PROJECT
    assert rows["dispatch-new"]["registered"] is False


def test_fleet_pin_audit_key_unset_adds_no_implicit_root(proj, capsys):
    _unset(proj)
    _, rows, _ = _fleet_run(proj, capsys)
    assert set(rows) == {PROJECT}


def _second_project(proj, project_id="svproj2"):
    """A second repo whose worktree in the shared volume holds a dead pin."""
    repo = proj["tmp"] / project_id
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "tester")
    (repo / ".vnx-project-id").write_text(project_id + "\n", encoding="utf-8")
    (repo / ".vnx-version").write_text("1.0.0-rc9\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "init")
    (proj["vol"] / project_id).mkdir()
    _git(repo, "worktree", "add", "-q", "-b", "b-two", str(proj["vol"] / project_id / "dispatch-two"))
    return repo


def test_fleet_pin_audit_discovers_the_roots_of_every_audited_project(proj, capsys):
    code, rows, _ = _fleet_run(proj, capsys, extra=[_second_project(proj)])
    assert rows["dispatch-new"]["owner"] == PROJECT
    assert rows["dispatch-two"]["owner"] == "svproj2" and rows["dispatch-two"]["verdict"] == "dead"
    assert code == 1


def test_fleet_pin_audit_a_shared_root_is_listed_once(proj):
    shared = proj["vol"] / "shared"
    shared.mkdir()
    proj["mp"].setenv(KEY, str(shared))
    import fleet_pin_audit as fpa

    entries = [{"name": PROJECT, "path": str(proj["repo"])},
               {"name": "svproj2", "path": str(_second_project(proj))}]
    assert fpa._worktree_scan_roots(entries, []) == [shared.resolve()]


def test_fleet_pin_audit_refused_location_exits_two(proj, capsys):
    proj["mp"].setenv(KEY, f"{proj['tmp']}/gone/{{project}}")
    code, _, err = _fleet_run(proj, capsys)
    assert code == 2 and "worktree_root_parent_missing" in err


# --------------------------------------------------------------------------- hook_coverage


def test_hook_coverage_a_worktree_in_either_root_is_not_a_t0_project(proj):
    import hook_coverage as hc

    assert hc.session_project_root(str(proj["old"]), {}) is None
    assert hc.session_project_root(str(proj["new"]), {}) is None
    assert hc.session_project_root(str(proj["new"]), {"CLAUDE_PROJECT_DIR": str(proj["repo"])}) is None
    assert hc.session_project_root(str(proj["repo"]), {}) == proj["repo"].resolve()


def test_hook_coverage_key_unset_main_checkout_unchanged(proj):
    import hook_coverage as hc

    _unset(proj)
    assert hc.session_project_root(str(proj["old"]), {}) is None
    assert hc.session_project_root(str(proj["repo"]), {}) == proj["repo"].resolve()


def test_hook_coverage_unreadable_location_stays_silent(proj):
    import hook_coverage as hc

    proj["mp"].setenv(KEY, f"{proj['tmp']}/gone/{{project}}")
    assert hc.session_project_root(str(proj["new"]), {}) is None


# --------------------------------------------------------------------------- folder_scope / dashboard_actions


def test_dashboard_profile_of_a_worktree_in_either_root_is_coding(proj):
    import dashboard_actions as da

    assert da._detect_profile(proj["old"]) == "coding_strict"
    assert da._detect_profile(proj["new"]) == "coding_strict"


def test_dashboard_profile_key_unset_is_unchanged(proj):
    import dashboard_actions as da

    _unset(proj)
    assert da._detect_profile(proj["repo"]) == "business_light"
    (proj["repo"] / ".vnx").mkdir()
    assert da._detect_profile(proj["repo"]) == "coding_strict"


def test_folder_scope_worktree_coding_roots_follow_the_resolver(proj):
    import folder_scope as fs

    roots = fs.worktree_coding_roots(proj["repo"])
    assert str(proj["new"].parent) in roots and str(proj["old"].parent) in roots
    _unset(proj)
    assert fs.worktree_coding_roots(proj["repo"]) == [str(proj["old"].parent)]


def test_folder_scope_refused_location_raises(proj):
    import folder_scope as fs
    from worktree_location import WorktreeLocationError

    proj["mp"].setenv(KEY, f"{proj['tmp']}/gone/{{project}}")
    with pytest.raises(WorktreeLocationError):
        fs.worktree_coding_roots(proj["repo"])


# --------------------------------------------------------------------------- conversation_read_model


def _index(path, cwds):
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE conversations (session_id TEXT PRIMARY KEY, project_path TEXT NOT NULL, "
        "slug TEXT, title TEXT, excerpt TEXT, first_message TEXT, last_message TEXT, "
        "message_count INTEGER DEFAULT 0, user_message_count INTEGER DEFAULT 0, "
        "total_tokens INTEGER DEFAULT 0, cwd TEXT, version TEXT, file_path TEXT, file_mtime REAL, "
        "indexed_at TEXT DEFAULT (datetime('now')))")
    for i, cwd in enumerate(cwds):
        conn.execute("INSERT INTO conversations (session_id, project_path, title, last_message, cwd) "
                     "VALUES (?, 'p', 't', '2026-12-03T00:00:00Z', ?)", (f"s{i}", str(cwd)))
    conn.commit()
    conn.close()


def test_conversation_sessions_in_a_new_root_worktree_are_linked(proj, tmp_path):
    from conversation_read_model import ConversationReadModel

    db = str(tmp_path / "idx.db")
    _index(db, [proj["old"], proj["new"], proj["repo"]])
    model = ConversationReadModel(db, worktree_roots=[str(proj["repo"])])
    roots = {s.cwd: s.worktree_root for s in model.list_sessions()}
    assert roots[str(proj["new"])] == str(proj["new"])
    # a session already inside a known root keeps that root (key-independent)
    assert roots[str(proj["old"])] == str(proj["repo"])
    assert roots[str(proj["repo"])] == str(proj["repo"])


def test_conversation_key_unset_links_exactly_as_before(proj, tmp_path):
    from conversation_read_model import ConversationReadModel

    _unset(proj)
    db = str(tmp_path / "idx.db")
    _index(db, [proj["new"], proj["old"]])
    model = ConversationReadModel(db, worktree_roots=[str(proj["repo"])])
    roots = {s.cwd: s.worktree_root for s in model.list_sessions()}
    assert roots[str(proj["new"])] is None
    assert roots[str(proj["old"])] == str(proj["repo"])


def test_conversation_plain_roots_without_a_checkout_are_untouched(tmp_path):
    from conversation_read_model import ConversationReadModel

    db = str(tmp_path / "idx.db")
    _index(db, ["/not/a/checkout/x"])
    model = ConversationReadModel(db, worktree_roots=["/not/a/checkout"])
    assert [s.worktree_root for s in model.list_sessions()] == ["/not/a/checkout"]


# --------------------------------------------------------------------------- permission_events_sources


def _slug(path):
    return re.sub(r"[/.]", "-", str(path))


def test_permission_origin_of_a_worker_in_either_root(proj):
    import permission_events_sources as pes

    assert pes.origin_of(_slug(proj["new"])) == "worker"
    assert pes.origin_of(_slug(proj["old"])) == "worker"
    assert pes.origin_of(_slug(proj["repo"])) != "worker"


def test_permission_origin_key_unset_is_unchanged(proj):
    import permission_events_sources as pes

    _unset(proj)
    assert pes.origin_of(_slug(proj["old"])) == "worker"
    assert pes.origin_of(_slug(proj["new"])) != "worker"
    assert pes.origin_of(_slug(proj["repo"])) != "worker"


def test_permission_origin_unreadable_location_keeps_the_marker_rules(proj):
    import permission_events_sources as pes

    proj["mp"].setenv(KEY, f"{proj['tmp']}/gone/{{project}}")
    assert pes.origin_of(_slug(proj["old"])) == "worker"
    assert pes.origin_of("-Volumes-x-worktrees-svproj-dispatch-new") == "unknown"


# --------------------------------------------------------------------------- worktree_discovery


def test_discovery_roots_create_root_first_and_deduplicated(proj):
    import worktree_discovery as wd

    roots = wd.discovery_roots(proj["repo"])
    assert roots == (proj["new"].parent, proj["old"].parent)
    # called from a linked worktree it answers for the project, not for the worktree
    assert wd.discovery_roots(proj["new"]) == roots


def test_discovery_roots_refuses_an_unresolvable_location(proj):
    import worktree_discovery as wd

    proj["mp"].setenv(KEY, f"{proj['tmp']}/gone/{{project}}")
    with pytest.raises(wd.WorktreeLocationError) as ei:
        wd.discovery_roots(proj["repo"])
    assert ei.value.reason == "worktree_root_parent_missing"


def test_main_checkout_of_worktree_reads_only_a_linked_worktree_pointer(proj, tmp_path):
    import worktree_discovery as wd

    assert wd.main_checkout_of_worktree(proj["new"]) == proj["repo"].resolve()
    assert wd.main_checkout_of_worktree(proj["repo"]) is None  # .git is a directory
    assert wd.main_checkout_of_worktree(tmp_path / "nothing") is None
    sub = tmp_path / "sub"
    sub.mkdir()
    (sub / ".git").write_text("gitdir: /x/y/modules/z\n", encoding="utf-8")
    assert wd.main_checkout_of_worktree(sub) is None  # a submodule pointer
    (sub / ".git").write_text("garbage\n", encoding="utf-8")
    assert wd.main_checkout_of_worktree(sub) is None


def test_conversation_resume_validates_against_the_expanded_roots(proj, tmp_path):
    from conversation_read_model import ConversationReadModel

    db = str(tmp_path / "idx.db")
    _index(db, [])
    model = ConversationReadModel(db, worktree_roots=[str(proj["repo"])])
    assert str(proj["new"]) in model.worktree_roots
    assert str(proj["repo"]) in model.worktree_roots
    assert str(proj["old"]) not in model.worktree_roots  # already inside the repo root
