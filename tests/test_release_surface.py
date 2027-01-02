"""templates/release_surface.json names what this tree ships and what it dropped (ADR-125, decision 3)."""
import json
import subprocess
import sys
from pathlib import Path

import pytest

SHIPPED = {"one": ["SKILL.md", "scripts/run.sh"], "two": ["SKILL.md"]}  # no opted-out skill, nothing untracked
DROP = ("rm", "-q", "-r", "skills/two", "skills/one/scripts")
RULES = {"allow": ["Read(**)", "Bash(ls)"], "deny": ["Bash(sudo *)"]}
NONE = {"allow": [], "deny": []}
HOOK = {"matcher": "*", "hooks": [{"type": "command", "command": "bash {{VNX_HOME}}/scripts/b.sh; {{VNX_HOME}}/scripts/a.py"}]}
COPY = {"matcher": "", "hooks": [{"type": "command", "command": "bash {{PROJECT_ROOT}}/.claude/hooks/c.sh"}]}
LISTED = {"Stop": [{"matcher": "*", "scripts": ["scripts/a.py", "scripts/b.sh"]}]}
LISTED_COPY = {"SessionStart": [{"matcher": "", "scripts": [".claude/hooks/c.sh"]}]}
NO_HOOKS = {"events": {}, "copied": []}
GONE = {"skills": ["two"], "files": {"one": ["scripts/run.sh"], "two": ["SKILL.md"]}}
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts/release"))
import release_surface as rs  # noqa: E402


class Repo:  # the skills one and two with their list, on a branch from main
    def __init__(self, root):
        self.root, self.list = root, root / rs.SURFACE_PATH
        self.git("init", "-q", "-b", "main")
        self.template(**RULES)
        self.commit("one/SKILL.md", "one/scripts/run.sh", "two/SKILL.md", "local/SKILL.md", "local/.vnx-skip-sync")
        self.git("checkout", "-q", "-b", "work")
        (root / "skills/one/untracked.pyc").write_text("")

    def git(self, *args):
        subprocess.run(["git", "-C", self.root, "-c", "user.name=t", "-c", "user.email=t@t.invalid", *args], check=True)

    def template(self, allow=RULES["allow"], deny=RULES["deny"], **hooks):
        path = self.root / rs.TEMPLATE
        path.parent.mkdir(exist_ok=True)
        path.write_text(json.dumps({"permissions": {"allow": allow, "deny": deny},
                                    "hooks": hooks or {"Stop": [HOOK], "SessionStart": [COPY]}}))

    def hooks(self):
        return json.loads(self.list.read_text())["hooks"]

    def permissions(self):
        return json.loads(self.list.read_text())["permissions"]

    def commit(self, *names):
        for name in names:
            (self.root / "skills" / name).parent.mkdir(parents=True, exist_ok=True)
            (self.root / "skills" / name).write_text(name)
            self.git("add", f"skills/{name}")
        rs.write(self.root)
        self.git("add", "templates")
        self.git("commit", "-q", "-m", "x")

    def run(self, verb):
        return rs.main([verb, "--repo", str(self.root)])


@pytest.fixture
def repo(tmp_path):
    return Repo(tmp_path)


def test_the_list_of_this_tree_is_current():
    """The CI check of ADR-125. A checkout without the merge base still proves that the list is not stale."""
    assert rs.check(ROOT)[0] == [], "run scripts/release/release_surface.py write"


def test_a_dropped_name_is_retired_until_it_ships_again(repo):
    before = json.loads(repo.list.read_text())
    assert before["skills"] == {"shipped": SHIPPED, "retired": {"skills": [], "files": {}}}
    repo.list.write_text(json.dumps({**before, "later": ["a key of a later part"]}))
    repo.git(*DROP)
    assert rs.check(repo.root, "main")[0] == [
        f"{name}: stale, not on retired" for name in ("one/scripts/run.sh", "two", "two/SKILL.md")]
    repo.commit()
    text = repo.list.read_text()
    assert json.loads(text) == {**before, "skills": {"shipped": {"one": ["SKILL.md"]}, "retired": GONE},
                                "later": ["a key of a later part"]}
    assert repo.run("write") == 0 and repo.list.read_text() == text  # a second write changes nothing
    assert rs.check(repo.root, "main") == ([], "compared")
    repo.git("add", "-f", "skills/one/untracked.pyc")
    assert rs.check(repo.root, "main")[0] == ["one/untracked.pyc: stale, not on shipped"]
    repo.git("rm", "-q", "--cached", "skills/one/untracked.pyc")
    repo.commit("one/scripts/run.sh", "two/SKILL.md")
    assert json.loads(repo.list.read_text())["skills"] == before["skills"]


def test_check_refuses_a_name_that_vanished_from_both_lists(repo):
    repo.git(*DROP)
    repo.list.unlink()  # the new list starts without a history
    assert (repo.run("check"), repo.run("write")) == (1, 0)
    assert "two: vanished from both lists; put it on retired" in rs.check(repo.root, "main")[0]
    problems, note = rs.check(repo.root)  # there is no origin/main here: the first half still ran
    assert problems == [] and note.startswith("not checked: none with origin/main") and repo.run("check") == 0


def test_the_first_retired_list_comes_from_the_tags(repo):
    assert repo.run("seed-retired") == 2  # no tag is not "nothing was ever dropped"
    repo.git("tag", "v1.0.0")
    repo.git(*DROP)
    repo.list.unlink()
    assert repo.run("seed-retired") == 0 and json.loads(repo.list.read_text())["skills"]["retired"] == GONE
    repo.git("rm", "-q", "-r", "--cached", "skills")
    assert repo.run("write") == 2  # an empty tree does not retire everything
    repo.list.write_text("{")
    assert (repo.run("write"), repo.run("check"), repo.list.read_text()) == (2, 2, "{")  # nor is a damaged list replaced


def test_the_rules_of_this_tree_are_the_rules_of_its_template():
    template = json.loads((ROOT / rs.TEMPLATE).read_text())["permissions"]
    shipped = json.loads((ROOT / rs.SURFACE_PATH).read_text())["permissions"]["shipped"]
    assert shipped == {name: template[name] for name in ("allow", "deny")}


def test_a_removed_rule_is_retired_until_it_ships_again(repo):
    assert repo.permissions() == {"shipped": RULES, "retired": NONE}
    repo.template(["Bash(ls)"], ["Bash(sudo *)", "Read(**)"])  # moved from allow to deny
    assert rs.check(repo.root, "main")[0] == [
        "permissions.allow Read(**): stale, not on retired", "permissions.deny Read(**): stale, not on shipped"]
    repo.commit()
    assert repo.permissions()["retired"] == {"allow": ["Read(**)"], "deny": []}
    assert rs.check(repo.root, "main") == ([], "compared")
    repo.template(["Bash(ls)"], ["Read(**)", "Bash(sudo *)"])
    assert rs.check(repo.root, "main")[0] == ["permissions.deny: stale, not in the order of the template"]
    repo.template(**RULES)
    repo.commit()
    assert repo.permissions() == {"shipped": RULES, "retired": {"allow": [], "deny": ["Read(**)"]}}


def test_check_refuses_a_rule_that_vanished_from_both_lists(repo):
    repo.template(["Read(**)"], ["Bash(sudo *)"])
    repo.list.unlink()
    assert repo.run("write") == 0
    assert "permissions.allow Bash(ls): vanished from both lists; put it on retired" in rs.check(repo.root, "main")[0]


def test_the_retired_rules_come_from_the_tags(repo):
    repo.git("tag", "v1.0.0")
    repo.template(["Read(**)"], ["Bash(sudo *)"])
    repo.list.unlink()
    assert repo.run("seed-retired") == 0 and repo.permissions()["retired"] == {"allow": ["Bash(ls)"], "deny": []}


@pytest.mark.parametrize("allow, deny", [(["Read({{PROJECT_ROOT}})"], []), ([], []), (None, []), ([1], [])])
def test_a_template_that_cannot_be_listed_leaves_the_list_alone(repo, allow, deny):
    before = repo.list.read_text()
    repo.template(allow, deny)
    assert (repo.run("write"), repo.run("check"), repo.list.read_text()) == (2, 2, before)


def test_a_removed_hook_is_retired_until_it_ships_again(repo):
    both = {"events": {**LISTED_COPY, **LISTED}, "copied": [".claude/hooks/c.sh"]}
    assert repo.hooks() == {"shipped": both, "retired": NO_HOOKS}
    repo.template(Stop=[{**HOOK, "matcher": "x"}])  # another matcher is another entry
    assert rs.check(repo.root, "main")[0] == [
        "hooks.Stop 'x' scripts/a.py, scripts/b.sh: stale, not on shipped",
        "hooks.SessionStart '' .claude/hooks/c.sh: stale, not on retired",
        "hooks.Stop '*' scripts/a.py, scripts/b.sh: stale, not on retired",
        "hooks.copied '' .claude/hooks/c.sh: stale, not on retired"]
    repo.commit()
    assert repo.hooks()["retired"] == both and rs.check(repo.root, "main") == ([], "compared")
    repo.template()
    repo.commit()
    assert repo.hooks() == {"shipped": both, "retired": {"events": {"Stop": [{**LISTED["Stop"][0], "matcher": "x"}]}, "copied": []}}


def test_check_refuses_a_hook_that_vanished_or_a_list_without_hooks(repo):
    repo.template(Stop=[HOOK])
    repo.list.unlink()
    assert repo.run("write") == 0
    assert rs.check(repo.root, "main")[0] == [
        f"hooks.{event} '' .claude/hooks/c.sh: vanished from both lists; put it on retired" for event in ("SessionStart", "copied")]
    data = json.loads(repo.list.read_text())
    del data["hooks"]
    repo.list.write_text(json.dumps(data))
    problems = rs.check(repo.root, "main")[0]
    assert problems[0] == "hooks: stale, not on the list" and len(problems) == 4 and repo.run("check") == 1


def test_the_retired_hooks_come_from_the_tags(repo):
    repo.git("tag", "v1.0.0")
    repo.template(Stop=[HOOK])
    repo.list.unlink()
    assert repo.run("seed-retired") == 0
    assert repo.hooks()["retired"] == {"events": LISTED_COPY, "copied": [".claude/hooks/c.sh"]}


@pytest.mark.parametrize("groups", [[], ["x"], [HOOK, HOOK], [{"hooks": [{"type": "command", "command": "echo"}]}],
                                    [{"hooks": [{"type": "command", "command": "{{VNX_HOME}}/../x.sh"}]}]])
def test_a_hook_that_cannot_be_listed_leaves_the_list_alone(repo, groups):
    before = repo.list.read_text()
    repo.template(Stop=groups)
    assert (repo.run("write"), repo.run("check"), repo.list.read_text()) == (2, 2, before)
