"""A project declares its harnesses; a skill mirror follows that and not the machine (ADR-125, FC-1a)."""
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts/lib"))
import config_store_db  # noqa: E402
import project_harnesses as ph  # noqa: E402

VNX = f"{ROOT}/bin/vnx"
WRITERS = {"init": [sys.executable, f"{ROOT}/scripts/vnx_init.py", "--step", "skills"],
           "install": ["bash", f"{ROOT}/install.sh"], "bootstrap": [VNX, "bootstrap-skills"],
           "sync": [VNX, "skills", "sync", "--apply"], "for": [VNX, "skills", "sync", "--for", "gemini", "--apply"]}


@pytest.fixture
def run(tmp_path):
    """Run a command in the project ``p-one``, which has an old gemini mirror, with stand-ins on PATH."""
    for name, text in (("project/.gemini/skills/old.md", "old"), ("project/.vnx-project-id", "p-one"),
                       (".vnx-data/p-one/mode.json", '{"mode": "operator"}'), ("bin/unused", "")):
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text(text)

    def call(argv, *stand_ins):
        for name in stand_ins:
            (tmp_path / "bin" / name).symlink_to("/bin/echo")
        project = str(tmp_path / "project")
        env = {"PATH": f"{tmp_path}/bin:{Path(sys.executable).parent}:/usr/bin:/bin", "HOME": str(tmp_path),
               "VNX_PROJECT_ROOT": project, "PROJECT_ROOT": project, "VNX_HOME": str(ROOT)}
        return subprocess.run(argv, cwd=project, env=env, text=True, input="", stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    return call


def store(state, value, project_id="p-one"):
    """``value`` as the row of ``project_id``; None makes a store that is not a database."""
    state.mkdir(exist_ok=True)
    if value is None:
        return (state / "runtime_coordination.db").write_text("not a database, " * 99)
    with sqlite3.connect(state / "runtime_coordination.db") as conn:
        config_store_db.ensure_config_tables(conn)
        conn.execute("INSERT INTO project_config (project_id, config_key, config_value, updated_by) "
                     "VALUES (?, ?, ?, 't')", (project_id, ph.KEY, value))


def files(root):
    return {str(path.relative_to(root)): path.read_bytes() for path in root.rglob("*") if path.is_file()}


def test_parse():
    assert ph.parse(" gemini , claude,claude") == ("claude", "gemini")
    for value in ("claude,zork", "", "codex", "claude,", "Claude", None):
        with pytest.raises(ValueError, match="claude, codex, gemini; claude is mandatory$"):  # and not the value
            ph.parse(value)


def test_declared_reads_the_row_of_this_project_and_an_error_is_never_the_default(tmp_path, monkeypatch):
    store(tmp_path / "a", "claude,gemini", "p-one-b")
    assert ph.declared("p-one", tmp_path / "none") == ph.declared("p-one", tmp_path / "a") == ("claude",)
    for state, value in (("wrong", "claude,zork"), ("broken", None), ("anonymous", "claude")):
        store(tmp_path / state, value)
        with pytest.raises(ph.HarnessesUnreadable):
            ph.declared("p-one" if state != "anonymous" else None, tmp_path / state)
        done = subprocess.run([sys.executable, ph.__file__, tmp_path, tmp_path / state], capture_output=True, text=True)
        assert (done.returncode, done.stdout, done.stderr.count("\n")) == (2, "", 1)
        assert "zork" not in done.stderr and str(tmp_path) not in done.stderr
    monkeypatch.setenv("VNX_OVERRIDE_PROJECT_HARNESSES", "claude,gemini")
    assert ph.declared("p-one", tmp_path / "wrong") == ("claude", "gemini")


def test_config_set_refuses_a_wrong_list_and_keeps_the_stored_value(run, tmp_path):
    store(tmp_path / ".vnx-data/p-one/state", "claude")
    for value, code in (("claude,codex", 0), ("claude,zork", 4), ("codex", 4)):
        done = run([VNX, "config", "set", ph.KEY, value, "--reason", "t"])
        assert done.returncode == code, done.stdout
        assert ph.declared("p-one", tmp_path / ".vnx-data/p-one/state") == ("claude", "codex")


@pytest.mark.parametrize("writer", WRITERS)
@pytest.mark.parametrize("value", ["claude", "claude,codex", None])
def test_a_writer_follows_the_declaration_and_not_path(run, tmp_path, writer, value):
    if value != "claude":  # the default: no store at all
        store(tmp_path / ".vnx-data/p-one/state", value)
    if writer in ("sync", "for"):
        (tmp_path / "project/.claude/skills").mkdir(parents=True)
    before, refused = files(tmp_path / "project"), writer == "for"  # gemini is never declared here
    done = run(WRITERS[writer], "gemini", *["codex"] * (value != "claude,codex"))
    after = files(tmp_path / "project")
    assert done.returncode == int(refused or value is None), done.stdout
    assert (".agents/skills/architect/SKILL.md" in after) is (value == "claude,codex" and not refused)
    assert {name: text for name, text in after.items() if ".gemini/" in name} == {".gemini/skills/old.md": b"old"}
    assert done.stdout.count(f"config set {ph.KEY} {value},gemini") == bool(value)
    assert after == before if refused else writer == "install" or ".claude/skills/architect/SKILL.md" in after
