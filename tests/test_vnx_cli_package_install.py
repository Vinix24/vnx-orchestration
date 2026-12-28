#!/usr/bin/env python3
"""The shape of a pip install, run as a user runs it (OI-3591, OI-3592).

The tree is ``<tmp>/lib/python3.12/site-packages`` with ``vnx_cli`` and the engine
under ``vnx_orchestration``, as ``pyproject.toml`` maps them. No ``.git``, no
``VERSION``, an own home, a stubbed ``launchctl`` and no ``VNX_*`` variable.
"""

import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
ENGINE_TREES = ("scripts", "schemas", "skills", "templates", "configs", "hooks", "examples", "agents")
INSTALLED = "1.13.0"


@pytest.fixture(scope="module")
def install(tmp_path_factory) -> Path:
    base = tmp_path_factory.mktemp("install")
    site = base / "lib" / "python3.12" / "site-packages"
    skip = shutil.ignore_patterns("__pycache__", "*.pyc", ".git", "tests", "docs")
    shutil.copytree(REPO_ROOT / "vnx_cli", site / "vnx_cli", ignore=skip)
    for tree in ENGINE_TREES:
        shutil.copytree(REPO_ROOT / tree, site / "vnx_orchestration" / tree, ignore=skip, symlinks=True)
    info = site / f"vnx_orchestration-{INSTALLED}.dist-info"
    info.mkdir()
    (info / "METADATA").write_text(
        f"Metadata-Version: 2.1\nName: vnx-orchestration\nVersion: {INSTALLED}\n", encoding="utf-8")
    return site


def _run(site: Path, tmp_path: Path, *args: str, cwd: Path | None = None) -> subprocess.CompletedProcess:
    stubs = tmp_path / "stubs"
    stubs.mkdir(exist_ok=True)
    launchctl = stubs / "launchctl"
    launchctl.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    launchctl.chmod(0o755)
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    env = {"HOME": str(home), "PATH": f"{stubs}:/usr/bin:/bin", "PYTHONPATH": str(site)}
    return subprocess.run(
        [sys.executable, "-m", "vnx_cli.main", *args],
        cwd=cwd or tmp_path, env=env, capture_output=True, text=True, timeout=300,
    )


def _project(tmp_path: Path, pin: str = "", name: str = "proj") -> Path:
    project = tmp_path / name
    project.mkdir()
    (project / ".vnx-project-id").write_text("proj-a\n", encoding="utf-8")
    if pin:
        (project / ".vnx-version").write_text(f"{pin}\n", encoding="utf-8")
    return project


def _pin_lines(stderr: str) -> list:
    return [line for line in stderr.splitlines() if "pin" in line]


def test_other_pin_gives_one_true_line_with_the_command(install, tmp_path):
    bare = _run(install, tmp_path, "--version")
    project = _project(tmp_path, pin="1.11.0")
    # The pin is found from --project-dir, which --version accepts before it.
    pinned = _run(install, tmp_path, "--version", "--project-dir", str(project))
    in_project = subprocess.run(
        [sys.executable, "-m", "vnx_cli.main", "--version"], cwd=project,
        env={"HOME": str(tmp_path / "home"), "PATH": "/usr/bin:/bin", "PYTHONPATH": str(install)},
        capture_output=True, text=True, timeout=300,
    )
    pin_file = project.resolve() / ".vnx-version"
    expected = (f"[vnx] this project pins VNX 1.11.0 ({pin_file}) and the installed package is "
                f"{INSTALLED}. To follow the package: echo {INSTALLED} > {pin_file}")
    assert _pin_lines(in_project.stderr) == [expected]
    assert _pin_lines(pinned.stderr) == [expected]
    assert "unknown" not in in_project.stderr and "dev checkout" not in in_project.stderr
    assert in_project.returncode == bare.returncode == 0
    assert in_project.stdout == bare.stdout == f"vnx {INSTALLED}\n"


def test_printed_command_works_for_a_path_with_a_space(install, tmp_path):
    project = _project(tmp_path, pin="1.11.0", name="my project")
    first = _run(install, tmp_path, "--version", "--project-dir", str(project))
    command = _pin_lines(first.stderr)[0].split("To follow the package: ", 1)[1]
    subprocess.run(["sh", "-c", command], check=True, cwd=tmp_path)
    again = _run(install, tmp_path, "--version", "--project-dir", str(project))
    assert _pin_lines(again.stderr) == []


def test_same_pin_gives_no_line(install, tmp_path):
    project = _project(tmp_path, pin=INSTALLED)
    result = _run(install, tmp_path, "--version", "--project-dir", str(project))
    assert result.returncode == 0 and result.stderr == ""


def test_a_git_file_makes_it_a_checkout_with_the_old_text(install, tmp_path):
    site = tmp_path / "site-packages"
    shutil.copytree(install, site, symlinks=True)
    (site / "vnx_orchestration" / ".git").write_text("gitdir: elsewhere\n", encoding="utf-8")
    project = _project(tmp_path, pin="1.11.0")
    result = _run(site, tmp_path, "--version", "--project-dir", str(project))
    assert f"names a different version than the one running ({INSTALLED})" in result.stderr
    assert "this is a dev checkout" in result.stderr and "To follow" not in result.stderr


def _snapshot(site: Path) -> dict:
    return {
        str(path.relative_to(site)): (path.lstat().st_size, path.lstat().st_mtime_ns)
        for path in site.parent.rglob("*")
        if "__pycache__" not in path.parts and not path.is_dir()
    } | {
        str(path.relative_to(site)): None
        for path in site.parent.rglob("*")
        if "__pycache__" not in path.parts and path.is_dir()
    }


def test_doctor_reads_the_project_and_leaves_the_package_alone(install, tmp_path):
    project = _project(tmp_path)
    state = tmp_path / "home" / ".vnx-data" / "proj-a" / "state"
    state.mkdir(parents=True)
    worktrees = tmp_path / "configured-worktrees"
    worktrees.mkdir()
    with sqlite3.connect(state / "runtime_coordination.db") as conn:
        conn.execute("CREATE TABLE project_config (project_id TEXT, config_key TEXT, "
                     "config_value TEXT, PRIMARY KEY (project_id, config_key))")
        conn.execute("INSERT INTO project_config VALUES (?, ?, ?)",
                     ("proj-a", "VNX_WORKTREE_ROOT", str(worktrees)))
    before = _snapshot(install)

    result = _run(install, tmp_path, "doctor", "--project-dir", str(project))

    output = result.stdout + result.stderr
    assert "VNXDataDirMismatchWarning" not in output
    assert "could not resolve a project_id" not in output
    assert f"create root {worktrees.resolve()}" in result.stdout
    assert _snapshot(install) == before


def test_doctor_login_check_wires_no_store_beside_the_package(install, tmp_path):
    claude = tmp_path / "stubs" / "claude"
    claude.parent.mkdir()
    claude.write_text('#!/bin/sh\necho \'{"loggedIn": true}\'\n', encoding="utf-8")
    claude.chmod(0o755)

    result = _run(install, tmp_path, "doctor", "--project-dir", str(_project(tmp_path)))

    output = result.stdout + result.stderr
    assert "claude:login" in output and "logins: not measured" not in output
    assert "VNXDataDirMismatchWarning" not in output
    assert "could not resolve a project_id" not in output


def test_first_init_names_no_data_dir_in_the_package(install, tmp_path):
    project = tmp_path / "fresh"
    project.mkdir()
    subprocess.run(["git", "init", "-q", str(project)], check=True)
    before = _snapshot(install)

    result = _run(install, tmp_path, "init", "--non-interactive",
                  "--project-dir", str(project), "--project-id", "smoke", cwd=project)

    assert result.returncode == 0, result.stderr
    assert "VNXDataDirMismatchWarning" not in result.stdout + result.stderr
    assert _snapshot(install) == before
    state = tmp_path / "home" / ".vnx-data" / "smoke" / "state"
    assert (state / "runtime_coordination.db").is_file()
    assert (state / "quality_intelligence.db").is_file()


def test_importing_the_database_bootstrap_changes_no_environment(install, tmp_path):
    code = ("import os, sys; sys.path.insert(0, sys.argv[1]); before = dict(os.environ); "
            "import quality_db_init; assert dict(os.environ) == before, "
            "sorted(set(os.environ) - set(before))")
    result = subprocess.run(
        [sys.executable, "-c", code, str(install / "vnx_orchestration" / "scripts")],
        cwd=tmp_path, env={"HOME": str(tmp_path), "PATH": "/usr/bin:/bin"},
        capture_output=True, text=True, timeout=300,
    )
    assert result.returncode == 0, result.stderr


def test_the_bootstrap_script_makes_the_database_in_the_given_state_dir(install, tmp_path):
    engine = install / "vnx_orchestration"
    data = tmp_path / "data"
    (tmp_path / ".vnx-project-id").write_text("smoke\n", encoding="utf-8")
    env = {"HOME": str(tmp_path), "PATH": "/usr/bin:/bin", "VNX_HOME": str(engine),
           "VNX_DATA_DIR": str(data), "VNX_STATE_DIR": str(data / "state")}
    result = subprocess.run(
        [sys.executable, str(engine / "scripts" / "quality_db_init.py")],
        cwd=tmp_path, env=env, capture_output=True, text=True, timeout=300,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert (data / "state" / "quality_intelligence.db").is_file()
