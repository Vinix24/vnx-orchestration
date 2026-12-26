"""A missing Python package is named with its install command, not a traceback (OI-3643)."""

from __future__ import annotations

import importlib.util
import json
import os
import re
import shlex
import shutil
import subprocess
import sysconfig
import sys
import tomllib
import venv
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))


def _bare_venv(root: Path) -> Path:
    venv.create(root / "venv", with_pip=False, symlinks=True)
    return root / "venv" / "bin"


@pytest.fixture(scope="module")
def bare_install(tmp_path_factory):
    """One real install, init and doctor on a python3 without packages."""
    root = tmp_path_factory.mktemp("bare")
    project, home = root / "project", root / "home"
    project.mkdir()
    home.mkdir()
    bin_dir = _bare_venv(root)
    launchctl = bin_dir / "launchctl"
    launchctl.write_text("#!/bin/sh\nexit 0\n")
    launchctl.chmod(0o755)
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("VNX_", "CLAUDE")) and k not in ("PROJECT_ROOT", "PYTHONPATH")}
    env.update(HOME=str(home), PATH=f"{bin_dir}{os.pathsep}{env['PATH']}")

    def run(*argv):
        return subprocess.run(argv, cwd=project, env=env, capture_output=True, text=True,
                              timeout=300, stdin=subprocess.DEVNULL)

    vnx = str(project / ".vnx" / "bin" / "vnx")
    command = f"{bin_dir / 'python3'} -m pip install pyyaml"
    return {
        "command": command,
        "install": run("bash", str(REPO_ROOT / "install.sh"), str(project)),
        "init": run(vnx, "init"),
        "doctor": run(vnx, "doctor"),
        "json": run(vnx, "doctor", "--json"),
        "python": bin_dir / "python3",
    }


def test_install_goes_on_and_repeats_the_command_last(bare_install):
    install = bare_install["install"]
    assert install.returncode == 0, install.stdout + install.stderr
    assert "press Enter" not in install.stdout
    assert bare_install["command"] in install.stdout.split("Next steps:")[1]


def test_init_fails_the_hooks_step_and_names_the_command(bare_install):
    init = bare_install["init"]
    assert init.returncode == 1, init.stdout + init.stderr
    hooks = next(line for line in init.stdout.splitlines() if "] hooks:" in line)
    assert "FAIL" in hooks and bare_install["command"] in hooks


def test_doctor_names_the_command_and_runs_the_other_checks(bare_install):
    doctor = bare_install["doctor"]
    assert doctor.returncode == 1
    assert "Traceback" not in doctor.stdout + doctor.stderr
    assert bare_install["command"] in doctor.stdout
    assert "Required: bash" in doctor.stdout
    assert "branch" in doctor.stdout, "the last check must still run"


def test_doctor_json_stays_json(bare_install):
    result = bare_install["json"]
    assert result.returncode == 1
    assert "Traceback" not in result.stdout + result.stderr
    checks = json.loads(result.stdout)
    assert any(bare_install["command"] in c["message"] for c in checks)
    assert any(c["name"] == "tool" for c in checks)


@pytest.fixture
def pythons(monkeypatch, tmp_path):
    """Choose the two Pythons: the pinned one and the python3 on PATH."""
    import vnx_install

    monkeypatch.delenv("PYTHONPATH", raising=False)

    def choose(pinned, on_path):
        monkeypatch.setattr(vnx_install, "HOMEBREW_PYTHON", str(pinned))
        monkeypatch.setattr(vnx_install.shutil, "which", lambda _tool: str(on_path))
        return vnx_install.check_packages(tmp_path)

    return choose


def test_only_the_python_without_packages_is_named(pythons, bare_install, tmp_path):
    full = tmp_path / "full-python"
    full.write_text("#!/bin/sh\necho '[[\"full\", [3, 12]], [], [false, \"/x/python3\"]]'\n")
    full.chmod(0o755)
    bare = bare_install["python"]
    results = pythons(full, bare)
    assert len(results) == 5
    assert all(f"missing for {bare};" in r.message for r in results)


def test_the_same_python_twice_gives_one_set_of_lines(pythons, bare_install):
    bare = bare_install["python"]
    assert len(pythons(bare, bare.parent / "python")) == 5


def _expected_messages(vnx_home, python, absent):
    """The whole lines for this interpreter, from the facts the advice leans on."""
    marker = os.path.join(sysconfig.get_path("stdlib"), "EXTERNALLY-MANAGED")
    refused = os.path.isfile(marker) and sys.prefix == sys.base_prefix
    apt = os.path.realpath(python).startswith("/usr/bin/") and shutil.which("apt-get")
    dists = ["pyyaml" if m == "yaml" else m for m in absent]
    lines = []
    for dist in dists:
        head = f"Python package {dist} is missing for {python}; "
        carrier = "pyyaml" if "pyyaml" in dists else dists[0]
        if not refused:
            lines.append(f"{head}install: {shlex.quote(python)} -m pip install {dist}")
        elif apt:
            lines.append(f"{head}install: sudo apt install python3-{'yaml' if dist == 'pyyaml' else dist}")
        elif dist != carrier:
            lines.append(f"{head}install: with the venv lines given for {carrier}")
        else:
            venv_dir = vnx_home / ".venv"
            lines.append(
                f"{head}run these two lines (this Python refuses pip):\n"
                f"{shlex.quote(python)} -m venv {shlex.quote(str(venv_dir))} && "
                f"{shlex.quote(str(venv_dir / 'bin' / 'python'))} -m pip install watchdog jinja2 pyyaml jsonschema psutil\n"
                f'export PATH={shlex.quote(str(venv_dir / "bin"))}:"$PATH"')
    return lines


@pytest.mark.parametrize("absent", [[], ["yaml"], ["watchdog", "jinja2", "yaml", "jsonschema", "psutil"]])
def test_nothing_one_and_all_missing(pythons, monkeypatch, tmp_path, absent):
    real = importlib.util.find_spec
    wanted = {"watchdog", "jinja2", "yaml", "jsonschema", "psutil"}
    monkeypatch.setattr(importlib.util, "find_spec",
                        lambda name, *a: None if name in absent else True if name in wanted else real(name, *a))
    results = pythons(sys.executable, sys.executable)
    assert [r.status for r in results] == [
        "fail" if m == "yaml" else "warn" for m in absent]
    assert [r.message for r in results] == _expected_messages(tmp_path, sys.executable, absent)


@pytest.mark.parametrize("script", ["exit 1", "exit 0", "echo not-json", "echo '{}'"])
def test_a_python_that_cannot_be_asked_is_a_fail(pythons, tmp_path, script):
    broken = tmp_path / "broken-python"
    broken.write_text(f"#!/bin/sh\n{script}\n")
    broken.chmod(0o755)
    results = pythons(broken, broken)
    assert [r.status for r in results] == ["fail"]
    assert f"Could not check the Python packages of {broken}" in results[0].message


def test_exit_code_tells_packages_from_tools():
    import vnx_install as vi

    package = vi.CheckResult(vi.PACKAGE_CHECK, "prereq", vi.FAIL, "x")
    tool = vi.CheckResult("git", "prereq", vi.FAIL, "x")
    assert vi._exit_code([package]) == vi.PACKAGES_ONLY_EXIT
    assert vi._exit_code([package, tool]) == 1
    assert vi._exit_code([]) == 0


def test_doctor_does_not_hide_an_unknown_missing_module():
    import vnx_doctor

    def check_other(_paths):
        raise ModuleNotFoundError("no", name="something_else")

    with pytest.raises(ModuleNotFoundError):
        vnx_doctor._run_check(check_other, {})


def test_package_list_equals_the_pyproject_dependencies():
    import vnx_install

    project = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text())["project"]
    declared = [re.split(r"[<>=!~\[; ]", dep)[0] for dep in project["dependencies"]]
    assert [dist for _, dist, _ in vnx_install.PACKAGES] == declared
