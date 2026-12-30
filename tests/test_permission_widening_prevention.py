"""AO-4 (ADR-117 decision 4): a project widening counts only with an operator row outside the project."""
import ast
import json
import os
import shutil
import pytest
from test_pre_merge_gate_permission_policy import ROLE, _commit, _git, _pr_head, _spec, gate
from test_permission_widening_report import BASE, ROOT, pp, wp

SHIPPED = ROOT / ".vnx" / "worker_permissions.yaml"
RO = {"allowed_tools": ["Read"], "denied_tools": ["Edit", "Write", "MultiEdit"], "file_write_scope": ["reports/**"]}
KINDS = [("allowed_tools", ["Read", "Edit", "Bash"], "Bash"), ("bash_allow_patterns", ["git*", "gh*"], "gh*"), ("mcp_servers", ["db"], "db"),
         ("denied_tools", [], "WebFetch"), ("bash_deny_patterns", ["x"], "rm -rf*"), ("file_write_scope", ["docs/**", "/etc/**"], "/etc/**"), ("file_write_scope", [], "")]
MAIN = {"backend-developer": "5508e2aa6831", "code-reviewer": "806928c8d7c3", "deliberation-panelist": "50b056d63914", "finding-verifier": "d70f2b8ff8a0", "frontend-developer": "0c8b31c37939",
        "plan-reviewer": "50b056d63914", "quality-engineer": "c39347a4c3b8", "research-analyst": "08efa6d6d32e", "security-engineer": "d5ffbfa1cb61", "system-architect": "97d9eb050000"}
ROW = {**dict.fromkeys(pp.Widening._fields, "x"), "decision": "B-1"}
BROKEN = ["", "[]", "\udcff", "[" * 99999, "chmod", "dir", "fifo", "link", '{"version": 1}'] + [json.dumps(d) for d in ({"version": 2, "exceptions": []}, {"version": True, "exceptions": []}, {"version": 1, "exceptions": {}},
    *({"version": 1, "exceptions": [r]} for r in ({}, {**ROW, "role": ""}, {**ROW, "value": None}, {**ROW, "z": "x"})))]


@pytest.fixture
def proj(tmp_path, monkeypatch):
    root, exceptions = tmp_path / "proj", tmp_path / "home" / ".vnx" / "permission_exceptions.json"
    [folder.mkdir(parents=True) for folder in (root / ".vnx", root / "agents" / "ro", exceptions.parent)]
    (root / ".vnx-project-id").write_text("proj-a\n")
    (root / "agents" / "ro" / "CLAUDE.md").write_text("# role\n")
    (tmp_path / "shipped.yaml").write_text(json.dumps({"profiles": {"dev": BASE, "ro": RO}}))
    monkeypatch.setattr(wp, "BASELINE_YAML", tmp_path / "shipped.yaml")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("VNX_PROJECT_ROOT", str(root))
    write = lambda **profiles: (root / ".vnx" / "worker_permissions.yaml").write_text(json.dumps({"profiles": profiles}))
    write.root, write.file = root, exceptions
    write.door = lambda base: gate._permission_outcome("#1", root, tmp_path / "d", _pr_head(base))["outcome"]
    _git(root, "init", "-q", "-b", "main")
    write.rows = lambda *rows: exceptions.write_text(json.dumps({"version": 1, "exceptions": [{**ROW, **dict(zip(ROW, r))} for r in rows]}))
    return write


@pytest.mark.parametrize("key,own,value", KINDS)
def test_only_the_exact_row_keeps_a_widening(proj, key, own, value):
    proj(dev={**BASE, key: own})
    for other in (("b", "dev", key, value), ("proj-a", "ro", key, value), ("proj-a", "dev", "x", value), ("proj-a", "dev", key, "y")):
        proj.rows(other)
        got = wp.resolve_worker_profile("dev")
        assert pp.find_widenings(vars(got), BASE, project="p", role="dev", project_root=proj.root) == ()
        assert got.policy_digest == wp._with_policy(got, None, None, None).policy_digest  # the fields and the policy agree
    proj.rows(("proj-a", "dev", key, value))
    assert getattr(wp.resolve_worker_profile("dev"), key) == own


def test_read_only_role_and_emptied_lists_never_get_wider(proj):
    proj(ro={}, dev={**BASE, "allowed_tools": ["Bash"], "file_write_scope": ["/etc/**", "*"]})
    ro, dev = wp.resolve_worker_profile("ro"), wp.resolve_worker_profile("dev")
    assert ro.allowed_tools == ["Read"] and {"Edit", "Write"} <= set(ro.denied_tools) and not wp.role_grants_write("ro")
    assert dev.file_write_scope == ["scripts/**"] and not wp.match_file_write_scope("/etc/passwd", dev)
    assert dev.allowed_tools == [] and "Bash(git:*)" in wp.build_claude_scope_args(dev)  # the whole --allowedTools value


@pytest.mark.parametrize("text", BROKEN, ids=range(len(BROKEN)))
def test_a_broken_exceptions_file_refuses_only_widened_roles(proj, text):
    make = {"dir": proj.file.mkdir, "fifo": lambda: os.mkfifo(proj.file), "link": lambda: proj.file.symlink_to("gone"), "chmod": lambda: (proj.rows(), proj.file.chmod(0))}
    make.get(text, lambda: proj.file.write_bytes(text.encode("utf-8", "surrogateescape")))()
    proj(dev={**BASE, "mcp_servers": ["db"]}, ro=RO)
    with pytest.raises(pp.PermissionPolicyRefused) as info:
        wp.resolve_worker_profile("dev")
    assert info.value.reason == "permission-exceptions-unreadable"
    assert wp.resolve_worker_profile("ro").allowed_tools == ["Read"]


def test_narrowing_and_own_paths_stay_no_proof_refuses_and_no_digest_of_main_moves(proj, monkeypatch):
    own = {**BASE, "denied_tools": ["WebFetch", "Bash"], "file_write_scope": ["docs/**", f"{proj.root}/a/**"]}
    proj(dev=own, ro={**RO, "file_write_scope": ["/a\0b"]})
    (worktree := proj.root.parent / "wt").mkdir()  # its root is the main checkout
    (worktree / ".git").write_text(f"gitdir: {proj.root}/.git/worktrees/wt\n")
    for root in (proj.root, worktree):
        got = wp.resolve_worker_profile("dev", proj.root / ".vnx" / "worker_permissions.yaml", project_root=root)
        assert {k: getattr(got, k) for k in pp.PROFILE_KEYS} == own
    with pytest.raises(pp.PermissionPolicyRefused, match="cannot be compared"):
        wp.resolve_worker_profile("ro")
    wp.BASELINE_YAML.write_text('{"profiles": {}}')
    with pytest.raises(pp.PermissionPolicyRefused, match="baseline"):
        wp.resolve_worker_profile("dev")
    monkeypatch.setattr(wp, "BASELINE_YAML", SHIPPED)
    shutil.copy(SHIPPED, proj.root / ".vnx")  # a copy, so every role is compared
    assert {role: wp.resolve_worker_profile(role, agents_dir=ROOT / "agents").policy_digest[:12] for role in pp.load_role_profiles(SHIPPED)} == MAIN


def test_the_warning_names_the_row_and_hides_a_secret(proj, monkeypatch, caplog):
    secret = "ghp_" + "a1B2" * 9
    proj(dev={**BASE, "bash_allow_patterns": [f"echo {secret}*"]})
    wp.resolve_worker_profile("dev")
    assert "'proj-a' role 'dev' key 'bash_allow_patterns' value 'echo <secret>" in caplog.text
    monkeypatch.setattr("secret_patterns.mask", lambda text: 1 / 0)
    wp.resolve_worker_profile("dev")
    assert "<unmaskable>" in caplog.text and secret not in caplog.text


def test_callers_that_name_their_own_file_are_known():
    calls = [(p.name, n) for d in ("scripts", "vnx_cli") for p in (ROOT / d).rglob("*.py") for n in ast.walk(ast.parse(p.read_text()))
             if isinstance(n, ast.Call) and {getattr(n.func, "attr", ""), getattr(n.func, "id", "")} & {"resolve_worker_profile", "role_grants_write"}]
    found = {name for name, n in calls if "project_root" not in (keys := {k.arg for k in n.keywords}) and (len(n.args) > 1 or keys & {"yaml_path", None})}
    assert found == {"permission_posture_report.py", "worker_permissions.py"}


@pytest.mark.parametrize("kind,want", [("directory", "evidence_refused"), ("symlink", "evidence_refused"), ("empty agents", "match"), ("no file", "match"), (".vnx symlink", "evidence_refused")])
def test_the_door_reads_the_object_type(proj, tmp_path, monkeypatch, kind, want):
    monkeypatch.setattr(wp, "BASELINE_YAML", SHIPPED)
    shutil.rmtree(proj.root / ("agents/ro" if kind == "empty agents" else "agents"))
    path = proj.root / ".vnx" / "worker_permissions.yaml"
    if kind == "empty agents":  # a register with nothing the gate unpacks
        (proj.root / "agents" / ".gitkeep").write_text("")
    _spec(tmp_path / "d", wp.resolve_worker_profile(ROLE).policy_digest)  # what the runtime gives
    if kind == "directory":
        path.mkdir()
        (path / "x").write_text("x")
    elif kind == "symlink":
        path.symlink_to('{"profiles": {}}')
    elif kind == ".vnx symlink":
        path.parent.rmdir()
        path.parent.symlink_to("elsewhere")
    assert proj.door(_commit(proj.root, kind)) == want


def test_merge_door(proj, tmp_path, monkeypatch):
    proj(dev={**BASE, "mcp_servers": ["db"]})
    proj.rows(("proj-a", "dev", "mcp_servers", "db"))
    sha = _commit(proj.root, "base")
    _spec(tmp_path / "d", wp.resolve_worker_profile("dev").policy_digest, role="dev")
    assert [proj.door(sha), proj.door("0" * 40)] == ["match", "evidence_refused"]
    for change, want in ((lambda: proj.file.write_text("{"), "evidence_refused"), (proj.file.unlink, "mismatch")):
        change()
        assert proj.door(sha) == want
