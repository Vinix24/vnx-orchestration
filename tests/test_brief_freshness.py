"""brief_freshness against a small real git repository (ADR-130, decision 11)."""
from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT / "scripts" / "lib"))

import brief_freshness as bf  # noqa: E402
from dispatch_cli import load_spec  # noqa: E402
from machine_limits import Refusal  # noqa: E402

PID, DID, PRED = "test-proj", "20260101-000000-brief", "20250101-000000-pred"
_AS_TEST = ("-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false")
TREE = {
    "scripts/lib/a.py": "import helper\n\n\ndef f():\n    from sibling import x\n    return x\n",
    "scripts/lib/helper.py": "import deeper\n", "scripts/lib/deeper.py": "", "scripts/lib/sibling.py": "x = 1\n",
    "scripts/lib/other.py": "", "scripts/lib/broken.py": "def (\n", "docs/guide.md": "g\n", "docs/README.md": "r\n", "tests/README.md": "r\n", "changelog.d/x.md": "- x\n",
}


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *_AS_TEST, *args], check=True, capture_output=True, text=True).stdout.strip()


def _commit(repo: Path, files: dict) -> str:
    for name, text in files.items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text(text, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "--allow-empty", "-m", "c")
    return _git(repo, "rev-parse", "HEAD")


class World:
    def __init__(self, tmp: Path):
        self.tmp, self.repo, self.state = tmp, tmp / "repo", tmp / "state"
        self.repo.mkdir(), self.state.mkdir()
        _git(self.repo, "init", "-q", "-b", "main")
        self.base = _commit(self.repo, TREE)
        with sqlite3.connect(self.state / "runtime_coordination.db") as conn:
            conn.execute("CREATE TABLE dispatches (dispatch_id, project_id, state, output_kind, pr_ref)")
            conn.execute("CREATE TABLE deliverable_dependencies "
                         "(project_id, deliverable_id, depends_on_id, kind, removed_at)")
        (self.state / "t0_receipts.ndjson").write_text("", encoding="utf-8")

    def spec(self, text: str = "Do it.", paths: tuple = (), **over) -> Path:
        (self.tmp / "instruction.md").write_text(text, encoding="utf-8")
        payload = {"schema_version": 1, "project_id": PID, "dispatch_id": DID, "staging_id": DID,
                   "instruction_file": str(self.tmp / "instruction.md"), "role": "r", "target_slot": "T1",
                   "dispatch_paths": [{"path": p, "access": "read_write"} for p in paths],
                   "brief_base_sha": self.base, **over}
        (self.tmp / "dispatch-spec.json").write_text(json.dumps(payload), encoding="utf-8")
        return self.tmp / "dispatch-spec.json"

    def assess(self, main: str, **spec) -> "str | None":
        return bf.assess(self.spec(**spec), self.repo, self.state, PID, main)

    def predecessor(self, kind: str = "hard", **receipt) -> None:
        with sqlite3.connect(self.state / "runtime_coordination.db") as conn:
            conn.execute("INSERT INTO deliverable_dependencies VALUES (?, ?, ?, ?, NULL)", (PID, DID, PRED, kind))
        line = {"event_type": "pr_merged", "conclusion": "merged", "project_id": PID, "dispatch_id": PRED,
                "branch": f"dispatch/{PRED}", **receipt}
        (self.state / "t0_receipts.ndjson").write_text(json.dumps(line) + "\n", encoding="utf-8")


@pytest.fixture(name="world")
def _world(tmp_path):
    return World(tmp_path)


@pytest.mark.parametrize("value", [None, "", "abc", "g" * 40, 7])
def test_missing_or_malformed_field_is_base_missing_even_on_the_same_commit(world, value):
    assert world.assess(world.base, brief_base_sha=value) == "brief_base_missing"


def test_the_same_commit_is_fresh_without_reading_anything_else(world):
    assert world.assess(world.base, instruction_file="/nowhere") is None


def test_a_commit_that_is_absent_or_beside_main_is_unknown(world):
    main = _commit(world.repo, {"docs/guide.md": "2\n"})
    assert world.assess(main, brief_base_sha="0" * 40) == "brief_base_unknown"
    _git(world.repo, "checkout", "-q", "-b", "side", world.base)
    assert world.assess(main, brief_base_sha=_commit(world.repo, {"side": "s"})) == "brief_base_unknown"


def test_a_change_the_brief_does_not_name_is_fresh(world):
    main = _commit(world.repo, {"scripts/lib/other.py": "1\n", "changelog.d/x.md": "- y\n"})
    assert world.assess(main, text="See changelog.d/x.md and docs/guide.md", paths=("scripts/lib/a.py",)) is None


@pytest.mark.parametrize("text", ["Read docs/guide.md.", "Read `docs/guide.md:12`:", "(see 'docs/guide.md', then)",
                                  "Open guide.md", "[the guide](docs/guide.md)"])
def test_a_named_path_that_changed(world, text):
    main = _commit(world.repo, {"docs/guide.md": "2\n"})
    assert world.assess(main, text=text) == "brief_path_changed: docs/guide.md"
    assert world.assess(_commit(world.repo, {"docs/README.md": "2\n"}), text="Update README.md") is None  # two such files


@pytest.mark.parametrize("text", ["Write docs/new.md", "Write new.md"])
def test_a_named_file_that_main_added_after_the_brief(world, text):
    main = _commit(world.repo, {"docs/new.md": "n"})
    assert world.assess(main, text=text) == "brief_path_changed: docs/new.md"


def test_a_second_file_of_that_name_on_main_does_not_hide_the_first(world):
    main = _commit(world.repo, {"docs/guide.md": "2\n", "tests/guide.md": "n"})
    assert world.assess(main, text="Open guide.md") == "brief_path_changed: docs/guide.md"


@pytest.mark.parametrize("text", ["scripts/lib/a.py::some_function", "`scripts/lib/a.py::f`.",
                                  "scripts/lib/a.py:23,111", "v1.2:scripts/lib/a.py", "(HEAD~1:scripts/lib/a.py)"])
def test_a_named_path_with_something_attached_by_a_colon(world, text):
    main = _commit(world.repo, {"scripts/lib/a.py": "z = 1\n"})
    assert world.assess(main, text=text) == "brief_path_changed: scripts/lib/a.py"


@pytest.mark.parametrize("line, module", [
    ("import pkg.helper", "pkg/helper.py"), ("from pkg import helper", "pkg/helper.py"),
    ("import gate", "scripts/gate.py"), ("import deep", "packages/x/lib/deep.py"),
    ("from fix.tool import run", "tests/fixtures/fix/tool.py"), ("import box", "vendor/box/__init__.py")])
def test_an_import_from_the_root_from_scripts_and_from_another_folder(world, line, module):
    world.base = _commit(world.repo, {"w/m.py": f"{line}\n", module: ""})
    main = _commit(world.repo, {module: "y = 2\n"})
    assert world.assess(main, paths=("w/m.py",)) == f"brief_import_changed: {module}"


@pytest.mark.parametrize("line, changed", [
    ("import helper", "vendor/helper.py"), ("from helper import thing", "vendor/helper/thing.py"),
    ("import json", "other/json.py"), ("from . import helper", "scripts/lib/helper.py"),
    ("from .helper import x", "scripts/helper.py"), ("from . import deep", "vendor/deep.py")])
def test_an_import_that_does_not_reach_the_changed_file_is_fresh(world, line, changed):
    world.base = _commit(world.repo, {"w/m.py": f"{line}\n", changed: ""})
    assert world.assess(_commit(world.repo, {changed: "y = 2\n"}), paths=("w/m.py",)) is None


@pytest.mark.parametrize("line, writer, init", [
    ("from . import VALUE", "w/m.py", "w/__init__.py"), ("from .. import VALUE", "w/sub/m.py", "w/__init__.py"),
    ("from .mod import x", "w/m.py", "w/__init__.py"), ("from .pkg.mod import x", "w/m.py", "w/pkg/__init__.py")])
def test_a_relative_import_reaches_the_package_initializer(world, line, writer, init):
    world.base = _commit(world.repo, {writer: f"{line}\n", init: ""})
    main = _commit(world.repo, {init: "VALUE = 2\n"})
    assert world.assess(main, paths=(writer,)) == f"brief_import_changed: {init}"


@pytest.mark.parametrize("line", ["import pkg.sub.mod", "from pkg.sub.mod import x"])
@pytest.mark.parametrize("folder", ["", "vendor/"])
@pytest.mark.parametrize("package", ["pkg", "pkg/sub"])
def test_an_import_reaches_every_package_initializer_on_the_way(world, line, folder, package):
    init = f"{folder}{package}/__init__.py"
    world.base = _commit(world.repo, {"w/m.py": f"{line}\n", f"{folder}pkg/sub/mod.py": "", init: ""})
    main = _commit(world.repo, {init: "y = 2\n"})
    assert world.assess(main, paths=("w/m.py",)) == f"brief_import_changed: {init}"


@pytest.mark.parametrize("line, module, init", [
    ("import pkg.mod", "vendor/pkg/mod.py", "vendor/__init__.py"),
    ("import pkg.mod", "vendor/pkg/mod.py", "vendor/other/__init__.py"),
    ("from . import VALUE", "w/sub/mod.py", "w/__init__.py")])
def test_an_initializer_above_or_beside_the_package_is_fresh(world, line, module, init):
    world.base = _commit(world.repo, {"w/sub/m.py": f"{line}\n", module: "", init: ""})
    assert world.assess(_commit(world.repo, {init: "y = 2\n"}), paths=("w/sub/m.py",)) is None


def test_a_written_initializer_is_no_import_of_itself(world):
    base = _commit(world.repo, {"w/__init__.py": "from . import VALUE\n"})
    spec = {"dispatch_paths": [{"path": "w/__init__.py"}]}
    # asked directly: in assess the changed path would answer first
    assert bf._changed_import(spec, world.repo, base, ["w/__init__.py"], ["w/__init__.py"]) is None


@pytest.mark.parametrize("text", ["Read {repo}/docs/guide.md.", "Read ./docs/guide.md.", 'Call f("docs/guide.md") now',
                                  "Keep `docs/guide.md`'s title"])
def test_a_named_path_in_another_spelling(world, text):
    main = _commit(world.repo, {"docs/guide.md": "2\n"})
    assert world.assess(main, text=text.format(repo=world.repo)) == "brief_path_changed: docs/guide.md"


def test_a_path_of_another_checkout_is_fresh(world):
    main = _commit(world.repo, {"docs/guide.md": "2\n"})
    assert world.assess(main, text="Read /other/place/docs/guide.md") is None


def test_a_rename_counts_for_the_old_name(world):
    _git(world.repo, "mv", "docs/guide.md", "docs/manual.md")
    assert world.assess(_commit(world.repo, {}), text="docs/guide.md") == "brief_path_changed: docs/guide.md"


def test_a_directory_covers_a_new_file_under_it_and_not_its_namesake(world):
    main = _commit(world.repo, {"docs-old/n.md": "n", "docs/new.md": "n"})
    assert world.assess(main, paths=("docs/",)) == "brief_path_changed: docs/new.md"


@pytest.mark.parametrize("module, stale", [("helper", True), ("sibling", True), ("deeper", False)])
def test_direct_imports_count_also_inside_a_function_and_one_step_only(world, module, stale):
    main = _commit(world.repo, {f"scripts/lib/{module}.py": "y = 2\n"})
    reason = f"brief_import_changed: scripts/lib/{module}.py" if stale else None
    assert world.assess(main, paths=("scripts/lib/a.py",)) == reason


@pytest.mark.parametrize("over, what", [
    ({"paths": ("scripts/lib/broken.py",)}, "scripts/lib/broken.py"), ({"instruction_file": "/nowhere"}, "FileNotFoundError"),
    ({"dispatch_paths": "x"}, "dispatch_paths"), ({"project_id": "test-proj-2"}, "dispatch-spec.json")])
def test_what_cannot_be_read_is_unmeasured(world, over, what):
    main = _commit(world.repo, {"scripts/lib/other.py": "1\n"})
    assert world.assess(main, **over) == f"brief_unmeasured: {what}"


def test_an_unreadable_spec_git_or_store_is_unmeasured(world):
    main = _commit(world.repo, {"scripts/lib/other.py": "1\n"})
    bad = world.tmp / "bad.json"
    bad.write_text("{", encoding="utf-8")
    assert bf.assess(bad, world.repo, world.state, PID, main).startswith("brief_unmeasured: ")
    assert bf.assess(world.spec(), world.tmp / "no-repo", world.state, PID, main) == "brief_unmeasured: git cat-file"
    (world.state / "runtime_coordination.db").unlink()
    assert world.assess(main) == "brief_unmeasured: runtime_coordination.db"


@pytest.mark.parametrize("field", ["merge_sha", "merged_at"])
def test_a_hard_predecessor_merged_after_the_brief_comes_before_a_changed_path(world, field):
    main = _commit(world.repo, {"docs/guide.md": "2\n"})
    world.predecessor(**{field: main if field == "merge_sha" else "2999-01-01T00:00:00Z"})
    assert world.assess(main, text="docs/guide.md") == f"brief_predecessor_merged: {PRED}"


@pytest.mark.parametrize("kind, after", [("hard", False), ("soft", True)])
def test_a_predecessor_merged_before_or_a_soft_one_is_no_reason(world, kind, after):
    main = _commit(world.repo, {"scripts/lib/other.py": "1\n"})
    world.predecessor(kind, merge_sha=main if after else world.base)
    assert world.assess(main) is None


@pytest.mark.parametrize("merged_at", [None, "", "yesterday", "2999-01-01"])
def test_a_merge_that_cannot_be_dated_is_unmeasured(world, merged_at):
    main = _commit(world.repo, {"scripts/lib/other.py": "1\n"})
    world.predecessor(merged_at=merged_at)
    assert world.assess(main) == f"brief_unmeasured: {PRED}"


def test_fetch_main_gives_the_new_commit_and_refuses_a_removed_remote(world):
    clone = world.tmp / "clone"
    _git(world.tmp, "clone", "-q", str(world.repo), str(clone))
    main = _commit(world.repo, {"docs/guide.md": "2\n"})
    assert bf.fetch_main(clone) == main
    world.repo.rename(world.tmp / "gone")
    refused = bf.fetch_main(clone)
    assert isinstance(refused, Refusal) and refused.reason == "fetch_not_recent"


def test_the_parser_reads_the_field_ignores_an_unknown_key_and_accepts_an_old_spec(world):
    assert load_spec(world.spec(later_field=1)).brief_base_sha == world.base
    payload = json.loads((spec := world.spec()).read_text(encoding="utf-8"))
    del payload["brief_base_sha"]
    spec.write_text(json.dumps(payload), encoding="utf-8")
    assert load_spec(spec).brief_base_sha is None


def test_no_tracked_file_calls_the_check_yet():
    found = subprocess.run(["git", "-C", str(_ROOT), "grep", "-l", "brief_freshness", "--", ".", ":!tests", ":!docs"],
                           capture_output=True, text=True)
    assert found.returncode in (0, 1) and set(found.stdout.split()) <= {"scripts/lib/brief_freshness.py"}
