"""`vnx init` in a repository inside another project, for both entries (OI-3844, OI-3845)."""

import json
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

from test_vnx_init import REPO, _Machine

# The real pip CLI; only the launchd install is cut off, so no job reaches the machine.
_PIP = ("import sys; from vnx_cli.commands import init_cmd as c; c._install_launchd_agent = lambda *a, **k: False; "
        "from vnx_cli.main import main; main()")


class _Entry:
    def __init__(self, base: Path, kind: str):
        self.kind, self.machine = kind, _Machine(base)
        self.data = self.machine.home / ".vnx-data"
        self.outer = self.machine.project("p-outer")
        (self.outer / ".vnx-project-id").write_text("p-outer\n")

    def register(self, *rows: tuple, text: str = "") -> None:
        path = self.machine.home / ".vnx" / "projects.json"
        path.parent.mkdir()
        listed = [{"path": str(root), "project_id": pid} for root, pid in rows]
        path.write_text(text or json.dumps({"schema_version": 2, "projects": listed}))

    def git(self, root: Path, *argv: str) -> None:
        subprocess.run(["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                        "-c", "protocol.file.allow=always", *argv],
                       check=True, capture_output=True, env=self.machine.env)

    def init(self, root: Path, *argv: str, **extra: str):
        if self.kind == "script":
            return self.machine.vnx(root, "init", **extra)
        return subprocess.run([sys.executable, "-c", _PIP, "init", *argv], cwd=root, capture_output=True,
                              text=True, timeout=300, env={**self.machine.env, "PYTHONPATH": str(REPO), **extra})

    def lines(self, pid: str) -> list:
        """Read back with the reader of the ledger, in the store of ``pid``."""
        read = ("import json, governance_audit as g; "
                "print(json.dumps([e for e in g.get_recent() if e['event_type'] == 'init_identity']))")
        out = subprocess.run(
            [sys.executable, "-c", read], capture_output=True, text=True, check=True,
            env={**self.machine.env, "PYTHONPATH": str(REPO / "scripts" / "lib"),
                 "VNX_DATA_DIR": str(self.data / pid)})
        return json.loads(out.stdout)

    def chose(self, root: Path, pid: str, source: str, result) -> dict:
        assert result.returncode == 0, result.stdout + result.stderr
        assert (root / ".vnx-project-id").read_text() == f"{pid}\n"
        [line] = [e for e in self.lines(pid) if e["root"] == str(root)]
        assert (line["project_id"], line["source"], line["store"]) == (pid, source, str(self.data / pid))
        assert line["timestamp"]
        return line


@pytest.fixture(params=["script", "pip"])
def entry(request, tmp_path):
    return _Entry(Path(tempfile.mkdtemp(dir=tmp_path)), request.param)  # a late ledger write remakes a removed home


def test_nested_repository_gets_its_own_id_and_store(entry):
    inner = entry.machine.project("p-outer", "p-inner")
    result = entry.init(inner)
    assert result.returncode == 0, result.stdout + result.stderr
    assert (inner / ".vnx-project-id").read_text() == "p-inner\n"
    (entry.machine.base / "task.md").write_text("# Task\n\nSay what this project holds.\n")
    stage = entry.machine.vnx(inner, "dispatch", "stage", "--instruction", str(entry.machine.base / "task.md"),
                              "--dispatch-id", "first-one", "--role", "backend-developer", "--slot", "T1")
    assert stage.returncode == 0, stage.stdout + stage.stderr
    assert (entry.data / "p-inner/dispatches/pending/first-one/dispatch-spec.json").is_file()
    assert not (entry.data / "p-outer" / "dispatches").exists()  # bin/vnx logs its own call there
    assert entry.chose(inner, "p-inner", "folder_name", result)["ignored_marker"] == str(entry.outer)
    assert f"left the marker in {entry.outer} aside" in result.stdout
    assert "VNX_PROJECT_ID=p-outer vnx init" in result.stdout
    # The printed way to join works.
    (inner / ".vnx-project-id").unlink()
    joined = entry.init(inner, *(["--force"] if entry.kind == "pip" else []), VNX_PROJECT_ID="p-outer")
    assert joined.returncode == 0, joined.stdout + joined.stderr
    assert (inner / ".vnx-project-id").read_text() == "p-outer\n"


def test_git_remote_of_the_nested_repository_wins_over_the_outer_marker(entry):
    inner = entry.machine.project("p-outer", "folder")
    entry.git(inner, "remote", "add", "origin", "https://example.invalid/acme/p-remote.git")
    entry.chose(inner, "p-remote", "git_remote", entry.init(inner))


def test_registry_row_for_exactly_this_root(entry):
    inner = entry.machine.project("p-outer", "p-inner")
    entry.register((entry.outer, "p-outer"), (f"{inner}-other", "p-other"), (inner, "p-listed"))
    entry.chose(inner, "p-listed", "registry", entry.init(inner))


@pytest.mark.parametrize("pid, said", [(None, "cannot be read"), ("Bad Id", "invalid project id")])
def test_unusable_registry_is_refused(entry, pid, said):
    inner = entry.machine.project("p-outer", "p-inner")
    entry.register((inner, pid), text="" if pid else "{not json")
    result = entry.init(inner)
    assert result.returncode == 1 and said in result.stderr, result.stdout + result.stderr
    assert not (inner / ".vnx-project-id").exists()


def test_environment_id_joins_the_outer_project(entry):
    inner = entry.machine.project("p-outer", "p-inner")
    line = entry.chose(inner, "p-outer", "explicit", entry.init(inner, VNX_PROJECT_ID="p-outer"))
    assert line["ignored_marker"] is None


def test_folder_without_its_own_repository_joins_the_project(entry):
    folder = entry.outer / "sub"
    folder.mkdir()
    assert entry.chose(folder, "p-outer", "marker", entry.init(folder))["ignored_marker"] is None


def test_submodule_is_a_repository_of_its_own(entry):
    source = entry.machine.project("library")
    entry.git(source, "commit", "-q", "--allow-empty", "-m", "start")
    entry.git(entry.outer, "submodule", "add", "-q", str(source), "p-module")
    module = entry.outer / "p-module"
    entry.git(module, "remote", "remove", "origin")
    assert (module / ".git").is_file()
    entry.chose(module, "p-module", "folder_name", entry.init(module))


@pytest.mark.parametrize("where, listed", [("p-outer/trees/work", None), ("work", None), ("work", "p-listed")])
def test_linked_worktree_takes_the_id_of_its_main_checkout(entry, where, listed):
    entry.git(entry.outer, "commit", "-q", "--allow-empty", "-m", "start")
    tree = entry.machine.base.resolve() / where
    entry.git(entry.outer, "worktree", "add", "-q", str(tree))
    assert (tree / ".git").is_file()
    if listed:  # a main checkout without a marker: its registry row counts
        (entry.outer / ".vnx-project-id").unlink()
        entry.register((entry.outer, listed))
    entry.chose(tree, listed or "p-outer", "registry" if listed else "marker", entry.init(tree))


def test_unwritable_ledger_is_said_and_init_goes_on(entry):
    inner = entry.machine.project("p-outer", "p-inner")
    (entry.data / "p-inner" / "state" / "governance_audit.ndjson").mkdir(parents=True)
    result = entry.init(inner, VNX_PROJECT_ID="p-inner")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "is not on record" in result.stdout
    assert (inner / ".vnx-project-id").read_text() == "p-inner\n"


def test_second_init_writes_no_line(entry):
    inner = entry.machine.project("p-outer", "p-inner")
    entry.chose(inner, "p-inner", "folder_name", entry.init(inner))
    again = entry.init(inner, *(["--force"] if entry.kind == "pip" else []))
    assert again.returncode == 0, again.stdout + again.stderr
    assert len(entry.lines("p-inner")) == 1
    if entry.kind == "pip":  # another id replaces the marker
        entry.chose(inner, "p-outer", "explicit", entry.init(inner, "--force", VNX_PROJECT_ID="p-outer"))


@pytest.mark.parametrize("entry", ["pip"], indirect=True)
def test_pip_entry_claims_a_store_only_without_an_own_data_dir(entry):
    taken = entry.machine.project("p-taken")
    (entry.data / "p-taken").mkdir(parents=True)
    refused = entry.init(taken)
    assert refused.returncode == 1 and "is in use" in refused.stderr, refused.stdout + refused.stderr
    own = entry.machine.project("p-own")
    result = entry.init(own, VNX_DATA_DIR=str(own / ".vnx-data"), VNX_DATA_DIR_EXPLICIT="1")
    assert result.returncode == 0, result.stdout + result.stderr
    assert not (entry.data / "p-own").exists()
