"""`vnx align check` (ADR-125, FC-1b), run from this repository: the running engine is never the pinned tree."""
import json
import os
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts/lib"))
import config_store_db  # noqa: E402
import project_alignment as pa  # noqa: E402
import vnx_mode  # noqa: E402
from launchd_test_support import pinned_store  # noqa: E402

MARKER, FOLDER, MIRROR = "text-of-a-skill-file", ".claude/skills", ".agents/skills"
SECRET = "planted-secret-value"
RULES = {"shipped": {"allow": ["Read(**)", "Bash(moved *)"], "deny": [f"Read({SECRET}/a)", "Bash(sudo *)"]},
         "retired": {"allow": [f"Bash({SECRET} old)"], "deny": ["Bash(moved *)"]}}
LISTS = {"shipped": {"alpha": ["SKILL.md", "scripts/run.sh"], "beta": ["SKILL.md"]},
         "retired": {"skills": ["two\nlines"], "files": {"alpha": ["scripts/old.sh"]}}}
SURFACE = json.dumps({"schema": pa.SCHEMA, "hooks": "a key of a later release", "skills": LISTS,
                      "permissions": RULES})


def put(path, text=MARKER):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


class Project:
    """The project ``p-one`` on release 1.0.0, aligned; 2.0.0 is installed too and has another text."""

    def __init__(self, tmp):
        self.home, self.root, self.state = tmp / "home", tmp / "home/work/project", tmp / "home/.vnx-data/p-one/state"
        scripts = {pa.SURFACE_PATH: SURFACE, "skills/skills.yaml": MARKER}
        versions = pinned_store(self.home, ["v1.0.0", "v2.0.0"], scripts=scripts)
        for release in versions.iterdir():
            for name in ("alpha/SKILL.md", "alpha/scripts/run.sh", "beta/SKILL.md"):
                put(release / "skills" / name, f"{MARKER} {release.name} {name}")
        self.engine, self.skills = versions / "v1.0.0", self.root / FOLDER
        shutil.copytree(self.engine / "skills", self.skills)
        put(self.root / ".vnx-project-id", "p-one\n")
        put(self.root / ".vnx-version", "1.0.0\n")
        self.settings = self.root / pa.SETTINGS
        self.allow_and_deny(**RULES["shipped"])

    def allow_and_deny(self, allow, deny):
        put(self.settings, json.dumps({"permissions": {"allow": allow, "deny": deny}}))

    def declare_codex(self):
        self.state.mkdir(parents=True, exist_ok=True)  # the ledger of the calls may have made it
        with sqlite3.connect(self.state / "runtime_coordination.db") as conn:
            config_store_db.ensure_config_tables(conn)
            conn.execute("INSERT INTO project_config (project_id, config_key, config_value, updated_by) "
                         "VALUES ('p-one', 'VNX_PROJECT_HARNESSES', 'claude,codex', 't')")

    def vnx(self, *args, **env):
        env = {"PATH": f"{Path(sys.executable).parent}:/usr/bin:/bin", "HOME": str(self.home),
               "VNX_PROJECT_ROOT": str(self.root), "PYTHONPYCACHEPREFIX": str(self.home / "bytecode"), **env}
        return subprocess.run([f"{ROOT}/bin/vnx", "align", "check", *args], cwd=self.root, env=env,
                              capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=60)

    def states(self, code, *args, **env):
        """The listed items; the text and the JSON agree, and neither shows a content, a full path or a traceback."""
        text, done = self.vnx(*args, **env), self.vnx("--json", *args, **env)
        result = json.loads(done.stdout)
        assert (text.returncode, done.returncode, result["exit_code"]) == (code,) * 3, text.stdout + text.stderr
        rows = [tuple(item.values()) for item in result["items"]]
        self.counts, self.lines = result["folders"], text.stdout.splitlines()
        assert self.lines[len(self.counts):] == ["  ".join(row).replace("two\nlines", r"'two\nlines'") for row in rows]
        self.rules = self.counts.pop(pa.SETTINGS, None)
        for word in (MARKER, SECRET, str(self.home), "Traceback"):
            assert word not in text.stdout + text.stderr + done.stdout + done.stderr
        return rows


@pytest.fixture
def project(tmp_path):
    return Project(tmp_path)


def test_the_pin_decides_and_a_skill_of_the_project_is_no_deviation(project):
    assert (project.states(0), project.counts) == ([], {FOLDER: {"equal": 3}})  # alpha, beta and skills.yaml
    for name in ("own/SKILL.md", "alpha/notes.md", "skills.yaml", "README.md"):
        put(project.skills / name, "its own text")
    (project.skills / "linked").symlink_to(project.home)  # on neither list, so nothing behind it is opened
    assert (project.states(0), project.counts) == ([], {FOLDER: {"equal": 3, "project_owned": 3}})
    put(project.root / ".vnx-version", "2.0.0\n")
    assert project.states(1) == [("differs", FOLDER, "alpha"), ("differs", FOLDER, "beta")]


def test_each_deviation(project):
    for name in ("alpha/scripts/old.sh", "two\nlines/SKILL.md", "beta/SKILL.md", "beta/.vnx-skip-sync"):
        put(project.skills / name)
    (project.skills / "skills.yaml").unlink()
    assert project.states(1) == [("missing", FOLDER, "skills.yaml"), ("differs", FOLDER, "beta"),
                                 ("retired", FOLDER, "alpha/scripts/old.sh"), ("retired", FOLDER, "two\nlines")]
    (project.skills / "alpha/scripts/run.sh").unlink()  # a skill without one of its files is another skill
    assert ("differs", FOLDER, "alpha") in project.states(1)
    shutil.rmtree(project.skills)
    assert project.states(1) == [("missing", FOLDER, name) for name in ("skills.yaml", "alpha", "beta")]


def test_the_mirrors_follow_the_declaration(project):
    put(project.root / MIRROR / "alpha/SKILL.md")
    put(project.root / ".gemini/skills/own/SKILL.md")  # no canon name in it: nothing to report
    assert project.states(0) == [("undeclared_folder", MIRROR, "codex")]
    project.declare_codex()
    assert project.states(1) == [
        ("missing", MIRROR, "skills.yaml"), ("missing", MIRROR, "beta"), ("differs", MIRROR, "alpha")]
    shutil.rmtree(project.root / MIRROR)
    (project.root / MIRROR).symlink_to(project.skills)  # a link that stays in the checkout is followed
    assert project.states(0) == [] and project.counts[MIRROR] == {"equal": 3}


@pytest.mark.parametrize("damaged, text, kind", [
    ("pin", None, "NoPin"), ("pin", "9.9.9", "PinnedEngineRefused"), ("list", None, "NoReleaseList"),
    ("list", "{", "MalformedReleaseList"), ("list", '{"schema": "release_surface/2"}', "UnknownSchema"),
    ("store", "not a database, " * 99, "HarnessesUnreadable")])
def test_nothing_to_compare_with_is_never_equal(project, damaged, text, kind):
    path = {"pin": project.root / ".vnx-version", "list": project.engine / pa.SURFACE_PATH,
            "store": project.state / "runtime_coordination.db"}[damaged]
    put(path, text) if text else path.unlink()
    subject = "VNX_PROJECT_HARNESSES" if damaged == "store" else "release"
    assert project.states(2) == [("unmeasured", ".", subject, kind)] and "equal" not in "".join(project.lines)


@pytest.mark.parametrize("shipped, gone, files", [
    ({}, [], {}), ({"a": []}, [], {}), ({"a": "SKILL.md"}, [], {}), ({"a": [None]}, [], {}), ({"a": ["../b"]}, [], {}),
    ({"a": ["/etc/x"]}, [], {}), ({"../a": ["x"]}, [], {}), ({"a": ["x"]}, None, {}), ({"a": ["x"]}, [], None),
    ({"a": ["x"]}, ["a"], {}), ({"a": ["x"]}, [], {"a": ["x"]})])
def test_a_malformed_list_is_refused(shipped, gone, files):
    skills = {"shipped": shipped, "retired": {"skills": gone, "files": files}}
    with pytest.raises(pa.Unreadable, match="^MalformedReleaseList$"):
        pa.parse_surface(json.dumps({"schema": pa.SCHEMA, "skills": skills}))


def test_what_cannot_be_read_is_unmeasured_beside_a_deviation(project, tmp_path):
    beta, outside = project.skills / "beta/SKILL.md", tmp_path / "outside"
    put(project.skills / "alpha/SKILL.md")
    put(outside)
    for kind, change in (("PermissionError", lambda: beta.chmod(0)),
                         ("SymlinkLeavesTree", lambda: (beta.unlink(), beta.symlink_to(outside))),
                         ("NotAFile", lambda: (beta.unlink(), os.mkfifo(beta)))):
        change()
        assert project.states(2) == [("differs", FOLDER, "alpha"), ("unmeasured", FOLDER, "beta/SKILL.md", kind)]
    shutil.move(project.skills, tmp_path / "elsewhere")
    project.skills.symlink_to(tmp_path / "elsewhere")
    assert project.states(2) == [("unmeasured", FOLDER, ".", "SymlinkLeavesTree")]
    (project.engine / "skills/beta/SKILL.md").unlink()
    assert project.states(2) == [("unmeasured", ".", "release", "IncompleteRelease")]


def test_another_checkout_is_measured_with_its_own_store(project):
    shutil.copytree(project.root, project.root / "../other")
    put(project.root / "../other/.vnx-project-id", "p-one-b\n")
    put(project.root / "../other" / MIRROR / "alpha/SKILL.md")
    project.declare_codex()
    other = ("--project-dir", "../other")  # while the environment names the first project
    assert project.states(0, *other, VNX_PROJECT_ID="p-one") == [("undeclared_folder", MIRROR, "codex")]
    explicit = {"VNX_DATA_DIR": str(project.state.parent), "VNX_DATA_DIR_EXPLICIT": "1"}
    assert project.states(2, *other, **explicit)[0][2:] == ("VNX_PROJECT_HARNESSES", "StoreOfAnotherProject")
    assert project.states(2, "--project-dir", "../none") == [("unmeasured", ".", "checkout", "FileNotFoundError")]


def test_it_writes_nothing_and_is_wired(project):
    def files():
        return {path: (path.stat().st_size, path.stat().st_mtime_ns)
                for tree in (project.root, project.engine) for path in tree.rglob("*")}
    before = files()
    put(project.state.parent / "mode.json", '{"mode": "starter"}')  # so that the mode gate runs its python too
    assert (project.vnx().returncode, project.vnx("--no-such-flag").returncode, pa.exit_code([])) == (0, 2, 2)
    assert files() == before
    assert not (project.home / "bytecode").exists()  # where python would have put the cache of the running engine
    assert "align" in vnx_mode.TIER_STARTER_OPERATOR


def rule(state, name, position, file=pa.TEMPLATE):
    return (state, pa.SETTINGS, f"permissions.{name}[{position}] of {file}")


def test_each_state_of_a_permission_rule(project):
    assert (project.states(0), project.rules) == ([], {"equal": 4})
    project.allow_and_deny([f"Bash({SECRET} own)", "Bash(moved *)"], [f"Read({SECRET}/a)", "Read(**)"])
    assert project.states(1) == [rule("missing", "deny", 1)]  # the denied allow rule is the project's choice
    assert project.rules == {"equal": 2, "missing": 1, "project_owned": 3}
    project.allow_and_deny([f"Bash({SECRET} old)"], ["Bash(moved *)"])  # moved: judged per list
    assert project.states(1) == [
        rule("missing", "allow", 0), rule("missing", "deny", 0), rule("missing", "deny", 1), rule("retired", "allow", 0, pa.SETTINGS), rule("retired", "deny", 0, pa.SETTINGS)]
    put(project.root / ".claude/settings.local.json", "{")  # belongs to a person: not read
    every = [rule("missing", name, position) for name in ("allow", "deny") for position in (0, 1)]
    for text in ("{}", '{"permissions": {}}', None):
        put(project.settings, text) if text else project.settings.unlink()
        assert project.states(1) == every


@pytest.mark.parametrize("text, kind", [
    (f"{{{SECRET}", "JSONDecodeError"), (f'["{SECRET}"]', "UnexpectedShape"),
    ('{"permissions": null}', "UnexpectedShape"), (f'{{"permissions": {{"allow": "{SECRET}"}}}}', "UnexpectedShape"),
    ('{"permissions": {"deny": [null]}}', "UnexpectedShape")])
def test_settings_of_another_shape_are_unmeasured_beside_a_deviation(project, text, kind):
    put(project.settings, text)
    (project.skills / "skills.yaml").unlink()
    assert project.states(2) == [("missing", FOLDER, "skills.yaml"), ("unmeasured", pa.SETTINGS, "permissions", kind)]


def test_settings_that_cannot_be_opened_are_unmeasured(project, tmp_path):
    outside = tmp_path / SECRET
    put(outside)
    for kind, change in (("PermissionError", lambda: project.settings.chmod(0)),
                         ("SymlinkLeavesTree", lambda: project.settings.symlink_to(outside)),
                         ("FileNotFoundError", lambda: project.settings.symlink_to(project.root / SECRET)),
                         ("NotAFile", lambda: os.mkfifo(project.settings))):
        if kind != "PermissionError":
            project.settings.unlink()
        change()
        assert project.states(2) == [("unmeasured", pa.SETTINGS, "permissions", kind)]


def test_a_release_without_rules_still_measures_the_skills(project):
    put(project.engine / pa.SURFACE_PATH, json.dumps({"schema": pa.SCHEMA, "skills": LISTS}))
    assert project.states(2) == [("unmeasured", pa.SETTINGS, "permissions", "NoPermissionList")]
    assert project.counts == {FOLDER: {"equal": 3}}


@pytest.mark.parametrize("side, name, value", [
    ("shipped", "allow", None), ("shipped", "deny", "x"), ("shipped", "deny", [None]), ("retired", "allow", [""]),
    ("shipped", "allow", ["Read({{ROOT}})"]), ("retired", "deny", ["Bash(sudo *)"])])
def test_a_malformed_rule_list_is_refused(side, name, value):
    permissions = {**RULES, side: {**RULES[side], name: value}}
    with pytest.raises(pa.Unreadable, match="^MalformedReleaseList$"):
        pa.parse_surface(json.dumps({"schema": pa.SCHEMA, "skills": LISTS, "permissions": permissions}))


def test_a_deny_rule_of_the_release_under_allow_is_missing(project):
    allowed, denied = RULES["shipped"]["allow"], RULES["shipped"]["deny"]
    project.allow_and_deny([*allowed, denied[1]], [denied[0]])  # the project allows what the release refuses
    assert project.states(1) == [rule("missing", "deny", 1)]
    assert project.rules == {"equal": 3, "missing": 1, "project_owned": 1}
