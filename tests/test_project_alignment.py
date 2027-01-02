"""`vnx align check` (ADR-125, FC-1b), run from this repository: the running engine is never the pinned tree."""
import json
import os
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts/lib"))
import config_store_db  # noqa: E402
import project_alignment as pa  # noqa: E402
import vnx_mode  # noqa: E402
import vnx_settings_merge as merge  # noqa: E402
from launchd_test_support import pinned_store  # noqa: E402
from vnx_cli.commands import align as pip_align, doctor  # noqa: E402

MARKER, FOLDER, MIRROR = "text-of-a-skill-file", ".claude/skills", ".agents/skills"
SECRET = "planted-secret-value"
RULES = {"shipped": {"allow": ["Read(**)", "Bash(moved *)"], "deny": [f"Read({SECRET}/a)", "Bash(sudo *)"]},
         "retired": {"allow": [f"Bash({SECRET} old)"], "deny": ["Bash(moved *)"]}}
LISTS = {"shipped": {"alpha": ["SKILL.md", "scripts/run.sh"], "beta": ["SKILL.md"]},
         "retired": {"skills": ["two\nlines"], "files": {"alpha": ["scripts/old.sh"]}}}


def group(matcher, command):
    return {"matcher": matcher, "hooks": [{"type": "command", "command": command}]}


GUARD, START, PROMPT = "PreToolUse guard.sh", "SessionStart start.sh", "UserPromptSubmit one.sh, two.sh"
TEMPLATE = {"permissions": RULES["shipped"], "hooks": {
    "PreToolUse": [group(f"Bash|{SECRET}", "bash {{VNX_HOME}}/scripts/hooks/guard.sh")],
    "SessionStart": [group("*", "bash {{PROJECT_ROOT}}/.claude/hooks/start.sh")],
    "UserPromptSubmit": [group("", '{{VNX_HOME}}/scripts/one.sh "$PWD"; {{VNX_HOME}}/scripts/two.sh')]}}
HOOKS = {"shipped": {"copied": [".claude/hooks/start.sh"], "events": {
    "PreToolUse": [{"matcher": f"Bash|{SECRET}", "scripts": ["scripts/hooks/guard.sh"]}],
    "SessionStart": [{"matcher": "*", "scripts": [".claude/hooks/start.sh"]}],
    "UserPromptSubmit": [{"matcher": "", "scripts": ["scripts/one.sh", "scripts/two.sh"]}]}},
    "retired": {"copied": [".claude/hooks/dropped.sh"],
                "events": {"Stop": [{"matcher": "", "scripts": ["scripts/hooks/old.py"]}]}}}
SURFACE = json.dumps({"schema": pa.SCHEMA, "a key of a later release": 1, "skills": LISTS, "permissions": RULES,
                      "hooks": HOOKS})


def put(path, text=MARKER):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


class Project:
    """The project ``p-one`` on release 1.0.0, aligned; 2.0.0 is installed too and has another text."""

    def __init__(self, tmp):
        self.home, self.root, self.state = tmp / "home", tmp / "home/work/project", tmp / "home/.vnx-data/p-one/state"
        scripts = {pa.SURFACE_PATH: SURFACE, "skills/skills.yaml": MARKER, pa.TEMPLATE: json.dumps(TEMPLATE),
                   "hooks/start.sh": MARKER, "scripts/hooks/guard.sh": MARKER}
        versions = pinned_store(self.home, ["v1.0.0", "v2.0.0"], scripts=scripts)
        for release in versions.iterdir():
            for name in ("alpha/SKILL.md", "alpha/scripts/run.sh", "beta/SKILL.md"):
                put(release / "skills" / name, f"{MARKER} {release.name} {name}")
        self.engine, self.skills = versions / "v1.0.0", self.root / FOLDER
        shutil.copytree(self.engine / "skills", self.skills)
        put(self.root / ".vnx-project-id", "p-one\n")
        put(self.root / ".vnx-version", "1.0.0\n")
        self.settings = self.root / pa.SETTINGS
        put(self.root / ".claude/hooks/start.sh")
        self.render(self.engine)

    def render(self, engine, root=None):
        """The settings as ``regen-settings`` writes them for a project on ``engine``."""
        made = merge.generate_full_settings(merge.load_template(str(engine), str((root or self.root).resolve())))
        put((root or self.root) / pa.SETTINGS, json.dumps(made))

    def change(self, **keys):
        put(self.settings, json.dumps({**json.loads(self.settings.read_text()), **keys}))

    def allow_and_deny(self, allow, deny):
        self.change(permissions={"allow": allow, "deny": deny})

    def hooks(self, **events):
        """Replace the groups of ``events``; the other hooks stay as they are rendered."""
        self.change(hooks={**json.loads(self.settings.read_text())["hooks"], **events})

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
        self.rules, self.copies = self.counts.pop(pa.SETTINGS, None), self.counts.pop(pa.COPIES, None)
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
    assert project.states(1) == [("differs", FOLDER, "alpha"), ("differs", FOLDER, "beta"), *hooks("differs", GUARD, PROMPT)]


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
    project.render(project.engine, project.root / "../other")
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


def hooks(state, *names):
    return [(state, pa.SETTINGS, name) for name in names]


def rule(state, name, position, file=pa.TEMPLATE):
    return (state, pa.SETTINGS, f"permissions.{name}[{position}] of {file}")


def test_each_state_of_a_permission_rule(project):
    assert (project.states(0), project.rules) == ([], {"equal": 7})  # with the three hooks
    project.allow_and_deny([f"Bash({SECRET} own)", "Bash(moved *)"], [f"Read({SECRET}/a)", "Read(**)"])
    assert project.states(1) == [rule("missing", "deny", 1)]  # the denied allow rule is the project's choice
    assert project.rules == {"equal": 5, "missing": 1, "project_owned": 3}
    project.allow_and_deny([f"Bash({SECRET} old)"], ["Bash(moved *)"])  # moved: judged per list
    assert project.states(1) == [
        rule("missing", "allow", 0), rule("missing", "deny", 0), rule("missing", "deny", 1), rule("retired", "allow", 0, pa.SETTINGS), rule("retired", "deny", 0, pa.SETTINGS)]
    put(project.root / ".claude/settings.local.json", "{")  # belongs to a person: not read
    every = [rule("missing", name, position) for name in ("allow", "deny") for position in (0, 1)]
    for text in ("{}", '{"permissions": {}}', None):
        put(project.settings, text) if text else project.settings.unlink()
        assert project.states(1) == every + hooks("missing", GUARD, START, PROMPT)


@pytest.mark.parametrize("text, kind", [
    (f"{{{SECRET}", "JSONDecodeError"), (f'["{SECRET}"]', "UnexpectedShape"),
    ('{"permissions": null}', "UnexpectedShape"), (f'{{"permissions": {{"allow": "{SECRET}"}}}}', "UnexpectedShape"),
    ('{"permissions": {"deny": [null]}}', "UnexpectedShape")])
def test_settings_of_another_shape_are_unmeasured_beside_a_deviation(project, text, kind):
    put(project.settings, text)
    (project.skills / "skills.yaml").unlink()
    unread = [("unmeasured", pa.SETTINGS, "permissions", kind), ("unmeasured", pa.SETTINGS, "hooks", kind)]
    gone = ("missing", FOLDER, "skills.yaml")
    if text.startswith('{"permissions"'):  # the hooks are judged beside the rules
        unread = [*hooks("missing", GUARD, START, PROMPT), unread[0]]
    assert project.states(2) == [gone, *unread]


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
        assert project.states(2) == [("unmeasured", pa.SETTINGS, name, kind) for name in ("permissions", "hooks")]


def test_a_release_without_rules_still_measures_the_skills(project):
    put(project.engine / pa.SURFACE_PATH, json.dumps({"schema": pa.SCHEMA, "skills": LISTS}))
    assert project.states(2) == [("unmeasured", pa.SETTINGS, "permissions", "NoPermissionList"),
                                 ("unmeasured", pa.SETTINGS, "hooks", "NoHookList")]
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
    assert project.rules == {"equal": 6, "missing": 1, "project_owned": 1}


def test_hooks_written_by_regen_settings_are_equal_until_the_pin_moves(project):
    project.settings.unlink()
    subprocess.run([sys.executable, f"{ROOT}/scripts/vnx_settings_merge.py", "--merge", "--project-root", project.root,
                    "--vnx-home", project.engine], env={"PATH": "/usr/bin:/bin", "HOME": str(project.home)}, check=True)
    assert (project.states(0), project.rules, project.copies) == ([], {"equal": 7}, {"equal": 1})
    project.render(project.engine.parent / "v2.0.0", project.root)  # another release than the pin
    assert project.states(1) == hooks("differs", GUARD, PROMPT)
    project.render(project.engine, project.home)  # the engine is right, the checkout is another
    shutil.copy(project.home / pa.SETTINGS, project.settings)
    assert project.states(1) == hooks("differs", START)


def test_another_matcher_command_or_event(project):
    command = f"bash {project.engine}/scripts/hooks/guard.sh"
    right = group(f"Bash|{SECRET}", command)
    project.hooks(PreToolUse=[group(f"Bash|{SECRET}", command.replace(" ", "  "))])
    assert project.states(0) == []  # only the spaces differ
    for wrong in (group("Bash", command), group(f"Bash|{SECRET}", f"{command} {SECRET}"), {"hooks": right["hooks"]},
                  group(f"Bash|{SECRET}", "bash ~/.vnx-system/current/scripts/hooks/guard.sh")):
        project.hooks(PreToolUse=[wrong])
        assert project.states(1) == hooks("differs", GUARD)
    project.hooks(PreToolUse=[right, group("Bash", command)])  # the old one still runs beside the right one
    assert project.states(1) == hooks("differs", GUARD) and project.rules == {"equal": 7, "differs": 1}
    for name in ("guard.sh.bak", "my-guard.sh"):  # a name that only looks like it
        project.hooks(PreToolUse=[group(f"Bash|{SECRET}", command.replace("guard.sh", name))])
        assert project.states(1) == hooks("missing", GUARD)
    project.hooks(PreToolUse=[], Stop=[right])
    assert project.states(1) == hooks("missing", GUARD) and project.rules["project_owned"] == 1
    project.hooks(PreToolUse=[{**right, "hooks": [{**right["hooks"][0], "type": "prompt"}]}], Stop=[])
    assert project.states(1) == hooks("missing", GUARD)  # it does not run the command


def test_a_dropped_hook_is_retired_and_a_hook_of_the_project_is_its_own(project):
    old = group("", f"python3 {project.engine}/scripts/hooks/old.py {SECRET}")
    project.hooks(Stop=[old])
    assert project.states(1) == hooks("retired", "Stop old.py")
    own = [project.root / ".claude/hooks/own.sh", project.root / "scripts/hooks/mine.sh", project.root / "scripts/hooks/old.py"]
    for path in own:
        put(path)
    project.hooks(Stop=[group("", f"bash {path}") for path in own], Notification=[old],
                  PreToolUse=[*TEMPLATE["hooks"]["PreToolUse"], group("", "echo")])
    project.hooks(PreToolUse=[group(f"Bash|{SECRET}", f"bash {project.engine}/scripts/hooks/guard.sh"), group("", "echo")])
    # its own old.py counts as its own, because the release does not ship that file; on another event nothing was dropped
    assert project.states(0) == [] and project.rules == {"equal": 7, "project_owned": 5}


def test_a_copied_script_is_compared_byte_for_byte(project, tmp_path):
    copy = project.root / ".claude/hooks/start.sh"
    put(copy, MARKER[:-1] + "x")
    put(copy.with_name("dropped.sh"))
    put(copy.with_name("own.sh"))  # on neither list: not opened and not named
    assert project.states(1) == [("differs", pa.COPIES, "start.sh"), ("retired", pa.COPIES, "dropped.sh")]
    copy.unlink()
    copy.with_name("dropped.sh").unlink()
    assert project.states(1) == [("missing", pa.COPIES, "start.sh")]
    put(tmp_path / "outside")
    for target, kind in ((tmp_path / "outside", "SymlinkLeavesTree"), (project.root / "gone", "FileNotFoundError")):
        copy.symlink_to(target)
        assert project.states(2) == [("unmeasured", pa.COPIES, "start.sh", kind)]
        copy.unlink()


@pytest.mark.parametrize("value", [
    None, [], {"Stop": SECRET}, {"Stop": [SECRET]}, {"Stop": [{"matcher": None, "hooks": []}]},
    {"Stop": [{"hooks": SECRET}]}, {"Stop": [{"hooks": [SECRET]}]}, {"Stop": [group("", None)]}])
def test_hooks_of_another_shape_are_unmeasured(project, value):
    project.change(hooks=value)
    assert project.states(2) == [("unmeasured", pa.SETTINGS, "hooks", "UnexpectedShape")]


@pytest.mark.parametrize("text, kind", [
    ("{", "JSONDecodeError"), ("{}", "UnexpectedShape"), (json.dumps({"hooks": {"Stop": [group("", "echo")]}}), "ValueError"),
    (json.dumps({"hooks": {**TEMPLATE["hooks"], "Stop": [group("", "{{VNX_HOME}}/scripts/new.sh")]}}), "StaleReleaseList"),
    (json.dumps({**TEMPLATE, "left": "{{OTHER}}"}), "TemplateNotRendered")])
def test_a_release_whose_template_cannot_be_used_is_unmeasured(project, text, kind):
    put(project.engine / pa.TEMPLATE, text)
    assert project.states(2) == [("unmeasured", pa.SETTINGS, "hooks", kind)]


@pytest.mark.parametrize("side, key, value", [
    ("shipped", "events", {}), ("shipped", "events", None), ("shipped", "events", {"": [{"matcher": "", "scripts": ["a"]}]}),
    ("shipped", "events", {"Stop": [{"matcher": None, "scripts": ["a"]}]}), ("retired", "events", {"Stop": [{"matcher": ""}]}),
    ("shipped", "events", {"Stop": [{"matcher": "", "scripts": "a"}]}), ("shipped", "events", {"Stop": [{"matcher": "", "scripts": []}]}),
    ("shipped", "events", {"Stop": [{"matcher": "", "scripts": ["../a"]}]}), ("shipped", "copied", [None]), ("shipped", "copied", None),
    ("shipped", "copied", ["/etc/x"]), ("retired", "copied", ["scripts/x.sh"]), ("retired", "events", HOOKS["shipped"]["events"])])
def test_a_malformed_hook_list_is_refused(side, key, value):
    other = {"copied": []} if value == {} else {}  # without one entry left there is nothing to compare with
    listed = {**HOOKS, side: {**HOOKS[side], **other, key: value}}
    with pytest.raises(pa.Unreadable, match="^MalformedReleaseList$"):
        pa.parse_surface(json.dumps({"schema": pa.SCHEMA, "skills": LISTS, "hooks": listed}))


@pytest.fixture
def line(project, monkeypatch):
    """The line of ``vnx doctor`` for the project, which changes no file in the project or the release."""
    monkeypatch.setenv("HOME", str(project.home))
    for name in ("VNX_HOME_ROOT", "VNX_DATA_DIR", "VNX_DATA_DIR_EXPLICIT", "VNX_DATA_HOME", "VNX_STATE_DIR"):
        monkeypatch.delenv(name, raising=False)

    def measure():
        def files():
            return {path: path.stat().st_mtime_ns for path in project.home.rglob("*")}
        before, check = files(), doctor._check_alignment(project.root)
        assert files() == before and check.name == "release:alignment"
        for word in (MARKER, SECRET, str(project.home)):
            assert word not in check.detail
        return check.status, check.detail
    return measure


def test_each_form_of_the_doctor_line(project, line, monkeypatch):
    assert line() == ("PASS", "alignment: equal")
    project.hooks(PreToolUse=[], Stop=[group("", f"{project.engine}/scripts/hooks/old.py")])
    (project.skills / "beta/SKILL.md").write_text("x")
    shows = "; `vnx align check` shows them"
    assert line() == ("WARN", f"alignment: missing 1, differs 1, retired 1{shows}")
    project.change(hooks=None)
    assert line() == ("WARN", f"alignment: differs 1, unmeasured (UnexpectedShape){shows}")
    (project.engine / pa.SURFACE_PATH).unlink()
    assert line() == ("WARN", f"alignment: unmeasured (NoReleaseList){shows}")
    (project.root / ".vnx-version").unlink()
    assert line() == ("PASS", "alignment: unmeasured (NoPin)")  # it follows no release, so there is nothing to repair
    monkeypatch.setattr(doctor._engine, "engine_root", lambda: project.root / SECRET)
    assert line() == ("WARN", "alignment: unmeasured (JSONDecodeError)")


@pytest.mark.parametrize("change", [{"schema": "align_check/2"}, {"exit_code": 1}, {"exit_code": None}, {"folders": {}},
                                    {"folders": {"x": {"differs": 1}}}, {"folders": {"x": {"unmeasured": 1}}}])
def test_an_answer_that_does_not_agree_with_itself_is_never_equal(project, monkeypatch, change):
    answer = {"schema": "align_check/1", "exit_code": 0, "folders": {"x": {"equal": 1}}, "items": []}
    for result, code, status in ((answer, 0, "PASS"), (answer, 1, "WARN"), ({**answer, **change}, 0, "WARN")):
        done = SimpleNamespace(stdout=json.dumps(result), returncode=code)
        monkeypatch.setattr(doctor.subprocess, "run", lambda *a, **kw: done)
        assert doctor._check_alignment(project.root).status == status


def test_a_deviation_does_not_change_the_exit_code_of_doctor(project, line, monkeypatch, capsys):
    for name, check in list(vars(doctor).items()):  # every other check passes, so that only this one can decide
        if name.startswith("_check_") and name != "_check_alignment":
            passed = doctor.Check(name, doctor.PASS, "")
            several = "list" in str(check.__annotations__["return"])
            monkeypatch.setattr(doctor, name, lambda *a, _it=[passed] if several else passed, **kw: _it)
    seen = []
    for change in (lambda: None, lambda: project.hooks(PreToolUse=[]), lambda: project.change(hooks=None)):
        change()
        code = doctor.vnx_doctor(SimpleNamespace(project_dir=str(project.root), json=True))
        seen.append((code, json.loads(capsys.readouterr().out)["summary"]["warn"]))
    assert seen == [(0, 0), (0, 1), (0, 1)]


def test_the_installed_command_gives_the_same_answer(project, monkeypatch, capsys):
    def installed(*args, cwd=project.root):
        env = {"PATH": "/usr/bin:/bin", "HOME": str(project.home), "PYTHONPATH": str(ROOT), "PYTHONDONTWRITEBYTECODE": "1"}
        return subprocess.run([sys.executable, "-m", "vnx_cli.main", "align", *args], cwd=cwd, env=env,
                              capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=60)
    for code, change in ((0, lambda: None), (1, lambda: project.hooks(PreToolUse=[])), (2, lambda: project.change(hooks=None))):
        change()
        for cwd in (project.root, project.skills):  # also from a folder below the project
            done, shell = installed("check", "--json", cwd=cwd), project.vnx("--json")
            assert (done.returncode, done.stdout) == (code, shell.stdout) and shell.returncode == code, done.stderr
    assert installed("check", "--no-such-flag").returncode == 2
    monkeypatch.setattr(pip_align._engine, "engine_root", lambda: project.home / SECRET)
    assert pip_align.vnx_align(SimpleNamespace(align_args=["check"])) == 69 and SECRET not in capsys.readouterr().err
    monkeypatch.setattr(pip_align._engine, "engine_root", lambda: ROOT)
    monkeypatch.setattr(pip_align.subprocess, "run", lambda *a, **kw: (_ for _ in ()).throw(OSError(SECRET)))
    assert pip_align.vnx_align(SimpleNamespace(align_args=["check"])) == 1
    assert capsys.readouterr().err == "vnx align: could not start align_cli.py: OSError\n"
