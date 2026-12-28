"""templates/release_surface.json names what this tree ships and what it dropped (ADR-125, decision 3)."""
import json
import subprocess
import sys
from pathlib import Path

import pytest

SHIPPED = {"one": ["SKILL.md", "scripts/run.sh"], "two": ["SKILL.md"]}  # no opted-out skill, nothing untracked
DROP = ("rm", "-q", "-r", "skills/two", "skills/one/scripts")
GONE = {"skills": ["two"], "files": {"one": ["scripts/run.sh"], "two": ["SKILL.md"]}}
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts/release"))
import release_surface as rs  # noqa: E402


class Repo:  # the skills one and two with their list, on a branch from main
    def __init__(self, root):
        self.root, self.list = root, root / rs.SURFACE_PATH
        self.git("init", "-q", "-b", "main")
        self.commit("one/SKILL.md", "one/scripts/run.sh", "two/SKILL.md", "local/SKILL.md", "local/.vnx-skip-sync")
        self.git("checkout", "-q", "-b", "work")
        (root / "skills/one/untracked.pyc").write_text("")

    def git(self, *args):
        subprocess.run(["git", "-C", self.root, "-c", "user.name=t", "-c", "user.email=t@t.invalid", *args], check=True)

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
    repo.list.write_text(json.dumps({**before, "hooks": ["a key of FC-2"]}))
    repo.git(*DROP)
    assert rs.check(repo.root, "main")[0] == [
        f"{name}: stale, not on retired" for name in ("one/scripts/run.sh", "two", "two/SKILL.md")]
    repo.commit()
    text = repo.list.read_text()
    assert json.loads(text) == {**before, "skills": {"shipped": {"one": ["SKILL.md"]}, "retired": GONE},
                                "hooks": ["a key of FC-2"]}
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
