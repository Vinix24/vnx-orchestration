"""init and setup say why a step failed, and the package command works (OI-3644, OI-3645)."""

from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))
sys.path.insert(0, str(REPO_ROOT / "scripts" / "lib"))

import vnx_init
import vnx_install
import vnx_setup

ALL_MODULES = [module for module, _, _ in vnx_install.PACKAGES]
ALL_DISTS = [dist for _, dist, _ in vnx_install.PACKAGES]


def _script(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"#!/bin/sh\n{body}\n")
    path.chmod(0o755)
    return path


def _clean_env(home: Path, *path_dirs: Path) -> dict:
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("VNX_", "CLAUDE")) and k not in ("PROJECT_ROOT", "PYTHONPATH")}
    env.update(HOME=str(home), PATH=os.pathsep.join([*map(str, path_dirs), env["PATH"]]))
    return env


# -- agent files -------------------------------------------------------------

def _patch_step(tmp_path, monkeypatch, capsys):
    """`vnx_init.py --step agent-files --json`, the script `vnx init` runs."""
    paths = {"PROJECT_ROOT": str(tmp_path), "VNX_HOME": str(tmp_path / "home")}
    monkeypatch.setattr(vnx_init, "ensure_env", lambda: paths)
    monkeypatch.setattr(sys, "argv", ["vnx_init.py", "--step", "agent-files", "--json"])
    code = vnx_init.main()
    return code, json.loads(capsys.readouterr().out)[0]


@pytest.mark.parametrize("body, reason", [
    ("echo first >&2; echo 'disk is full' >&2; exit 1", "patch-agent-files exit 1: disk is full"),
    ("exec sleep 30", "patch-agent-files timed out after 0.5s"),
    (None, "patch-agent-files could not start: "),
])
def test_a_patch_that_fails_is_a_fail_with_the_reason(tmp_path, monkeypatch, capsys, body, reason):
    vnx = _script(tmp_path / "home" / "bin" / "vnx", body or "exit 0")
    if body is None:
        vnx.chmod(0o644)
    monkeypatch.setattr(vnx_init, "PATCH_TIMEOUT_SECONDS", 0.5)
    code, step = _patch_step(tmp_path, monkeypatch, capsys)
    assert (code, step["status"]) == (1, "fail")
    assert step["message"].startswith(reason)
    assert step["message"].endswith("; repair with: vnx patch-agent-files")


def test_no_vnx_binary_stays_a_skip(tmp_path, monkeypatch, capsys):
    code, step = _patch_step(tmp_path, monkeypatch, capsys)
    assert (code, step["status"]) == (0, "skip")


@pytest.fixture(scope="module")
def installed(tmp_path_factory):
    """A real installed tree whose Pythons are this one, with its packages."""
    root = tmp_path_factory.mktemp("installed")
    project, home, bin_dir = root / "my project", root / "home", root / "bin"
    project.mkdir()
    home.mkdir()
    wrapper = f'exec {shlex.quote(sys.executable)} "$@"'
    _script(bin_dir / "python3", wrapper)
    _script(bin_dir / "launchctl", "exit 0")
    env = _clean_env(home, bin_dir)

    def run(*argv):
        return subprocess.run(argv, cwd=project, env=env, capture_output=True, text=True,
                              timeout=300, stdin=subprocess.DEVNULL)

    install = run("bash", str(REPO_ROOT / "install.sh"), str(project))
    assert install.returncode == 0, install.stdout + install.stderr
    _script(project / ".vnx" / ".venv" / "bin" / "python", wrapper)
    (project / "CLAUDE.md").mkdir()
    return project, run


def test_one_unwritable_agent_file_is_named_and_the_others_are_written(installed):
    project, run = installed
    init = run(str(project / ".vnx" / "bin" / "vnx"), "init")
    assert init.returncode == 1, init.stdout + init.stderr
    line = next(line for line in init.stdout.splitlines() if "] agent-files:" in line)
    assert "FAIL" in line and "Failed for: CLAUDE.md;" in line
    assert "repair with: vnx patch-agent-files" in line
    for name in ("AGENTS.md", "GEMINI.md"):
        assert "VNX:BEGIN BOOTSTRAP" in (project / name).read_text(), name


def test_setup_shows_the_failed_step_of_a_real_init(installed):
    project, run = installed
    setup = run(str(project / ".vnx" / "bin" / "vnx"), "setup", "--skip-register")
    assert setup.returncode == 1, setup.stdout + setup.stderr
    assert "Init completed with 2 failure(s)" in setup.stdout
    assert "tri-files: Cannot read CLAUDE.md" in setup.stdout
    assert "agent-files: patch-agent-files exit 1" in setup.stdout
    assert "CLAUDE.md" in setup.stdout


# -- the reason in setup -----------------------------------------------------

def _setup_step(tmp_path, stdout, code, stderr=""):
    script = tmp_path / "scripts" / "vnx_init.py"
    script.parent.mkdir(parents=True)
    script.write_text(f"import sys\nsys.stdout.write({stdout!r})\n"
                      f"sys.stderr.write({stderr!r})\nsys.exit({code})\n")
    return vnx_setup.step_init({"VNX_HOME": str(tmp_path)}, "starter")


def _steps(status):
    return json.dumps([{"name": "hooks", "status": status, "message": "no settings", "details": []}])


@pytest.mark.parametrize("code", [0, 1])
def test_failed_steps_are_shown_at_every_exit_code(tmp_path, code):
    step = _setup_step(tmp_path, _steps("fail"), code)
    assert (step.status, step.details) == ("fail", ["  hooks: no settings"])


def test_a_readable_result_without_failures_passes(tmp_path):
    assert _setup_step(tmp_path, _steps("pass"), 0).status == "pass"


@pytest.mark.parametrize("stdout", [
    "", "not json", "{}", "[]", "[1]", '[{"name": "hooks", "message": "m"}]',
    '[{"name": "hooks", "status": null, "message": "m"}]',
    '[{"name": "hooks", "status": "ok", "message": "m"}]',
    '[{"status": "pass", "message": "m"}]',
])
def test_stdout_that_is_not_a_result_is_a_fail(tmp_path, stdout):
    step = _setup_step(tmp_path, stdout, 0, "one\nTraceback end\n")
    assert step.status == "fail"
    assert step.message == "Init printed no readable result (exit 0)"
    assert step.details == ["one", "Traceback end"]


@pytest.mark.parametrize("stdout", ["", _steps("pass")])
def test_a_non_zero_exit_without_failed_steps_shows_stderr(tmp_path, stdout):
    step = _setup_step(tmp_path, stdout, 1, "boom\n")
    assert (step.status, step.message, step.details) == ("fail", "Init failed (exit 1)", ["boom"])


# -- a command that works ----------------------------------------------------

@pytest.fixture(scope="module")
def bare_python(tmp_path_factory):
    """A venv without packages, the interpreter behind each stand-in."""
    root = tmp_path_factory.mktemp("bare-python")
    subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(root)], check=True)
    return root / "bin" / "python"


def _stand_in(tmp_path, bare_python, *, marker, in_venv, resolved) -> Path:
    """A Python that runs the real probe on a chosen marker, prefix and location."""
    site, stdlib = tmp_path / "site", tmp_path / "stdlib"
    site.mkdir()
    stdlib.mkdir()
    if marker:
        (stdlib / "EXTERNALLY-MANAGED").write_text("")
    (site / "sitecustomize.py").write_text(
        "import sys, sysconfig\n"
        f"sys.base_prefix = '/elsewhere' if {in_venv} else sys.prefix\n"
        f"sys.executable = {str(resolved)!r}\n"
        "_real = sysconfig.get_path\n"
        f"sysconfig.get_path = lambda n, *a: {str(stdlib)!r} if n == 'stdlib' else _real(n, *a)\n")
    return _script(tmp_path / "path dir" / "python3",
                   f'PYTHONPATH={shlex.quote(str(site))} exec {shlex.quote(str(bare_python))} "$@"')


def _check(monkeypatch, tmp_path, path_dir, vnx_home):
    monkeypatch.setattr(vnx_install, "HOMEBREW_PYTHON", str(tmp_path / "none"))
    monkeypatch.setenv("PATH", str(path_dir))
    monkeypatch.delenv("PYTHONPATH", raising=False)
    return vnx_install.check_packages(vnx_home)


@pytest.mark.parametrize("marker, in_venv, resolved, apt, kind", [
    (False, False, "/usr/bin/python3", True, "pip"),
    (True, True, "/usr/bin/python3", True, "pip"),
    (True, False, "/usr/bin/python3", True, "apt"),
    (True, False, "/usr/bin/python3", False, "venv"),
    (True, False, "/opt/x/python3", True, "venv"),
    (True, False, "/opt/x/python3", False, "venv"),
])
def test_the_command_fits_the_python(monkeypatch, tmp_path, bare_python,
                                     marker, in_venv, resolved, apt, kind):
    python = _stand_in(tmp_path, bare_python, marker=marker, in_venv=in_venv, resolved=resolved)
    if apt:
        _script(python.parent / "apt-get", "exit 0")
    home = tmp_path / "vnx home"
    results = _check(monkeypatch, tmp_path, python.parent, home)
    assert [r.status for r in results] == ["warn", "warn", "fail", "warn", "warn"]
    advice = [r.message.split("; ", 1)[1] for r in results]
    quoted = shlex.quote(str(python))
    if kind == "pip":
        assert advice == [f"install: {quoted} -m pip install {d}" for d in ALL_DISTS]
    elif kind == "apt":
        assert advice == [f"install: sudo apt install python3-{d}" for d in
                          ("watchdog", "jinja2", "yaml", "jsonschema", "psutil")]
    else:
        venv_dir = home / ".venv"
        assert advice[2] == (
            "run these two lines (this Python refuses pip):\n"
            f"{quoted} -m venv '{venv_dir}' && '{venv_dir}/bin/python' -m pip install "
            f"{' '.join(ALL_DISTS)}\nexport PATH='{venv_dir}/bin':\"$PATH\"")
        assert {a for i, a in enumerate(advice) if i != 2} == {"install: with the venv lines given for pyyaml"}


def _fake_answer(missing, resolved="/opt/x/python3"):
    answer = json.dumps([["p", [3, 12]], missing, [True, resolved]])
    return f"echo {shlex.quote(answer)}"


def test_the_venv_lines_name_every_package_and_end_the_problem(monkeypatch, tmp_path):
    system = _script(tmp_path / "system" / "python3", _fake_answer(["yaml"]))
    home = tmp_path / "home"
    (home / ".vnx-install-mode").parent.mkdir()
    (home / ".vnx-install-mode").write_text("central\n")
    (result,) = _check(monkeypatch, tmp_path, system.parent, home)
    assert "do this again after an upgrade" in result.message
    assert "Python package pyyaml is missing for " in result.message
    installed = result.message.split("-m pip install ")[1].splitlines()[0].split()
    assert installed == ALL_DISTS

    venv_bin = home / ".venv" / "bin"
    absent = [module for module, dist, _ in vnx_install.PACKAGES if dist not in installed]
    answer = json.dumps([["v", [3, 12]], absent, [False, str(venv_bin / "python")]])
    _script(venv_bin / "python", f"echo {shlex.quote(answer)}")
    _script(venv_bin / "python3", f"echo {shlex.quote(answer)}")
    assert _check(monkeypatch, tmp_path, f"{venv_bin}{os.pathsep}{system.parent}", home) == []


def test_the_commands_stay_on_their_own_lines_in_the_hooks_step(monkeypatch, tmp_path):
    system = _script(tmp_path / "system" / "python3", _fake_answer(["yaml"]))
    monkeypatch.setattr(vnx_install, "HOMEBREW_PYTHON", str(tmp_path / "none"))
    monkeypatch.setenv("PATH", str(system.parent))
    missing = vnx_init._missing_required(tmp_path)
    message = vnx_init._with_repair(missing, "vnx regen-settings --merge")
    assert message.splitlines()[-2].endswith(':"$PATH"')
    assert message.splitlines()[-1] == "repair with: vnx regen-settings --merge"


@pytest.mark.parametrize("answer", [
    '[["p", [3, 12]], []]',
    '[["p", [3, 12]], [], [null, "/x"]]',
    '[["p", [3, 12]], [], ["no", "/x"]]',
    '[["p", [3, 12]], [], [false, null]]',
    '[["p", [3, 12]], null, [false, "/x"]]',
])
def test_a_probe_in_another_form_is_a_fail(monkeypatch, tmp_path, answer):
    python = _script(tmp_path / "old" / "python3", f"echo {shlex.quote(answer)}")
    results = _check(monkeypatch, tmp_path, python.parent, tmp_path)
    assert [r.status for r in results] == ["fail"]
    assert results[0].message.startswith("Could not check the Python packages of ")


def _marked_python():
    """A system Python of this machine that carries the PEP 668 marker."""
    code = ("import os, sys, sysconfig; sys.exit(not (sys.prefix == sys.base_prefix and "
            "os.path.isfile(os.path.join(sysconfig.get_path('stdlib'), 'EXTERNALLY-MANAGED'))))")
    candidates = ["/usr/bin/python3", vnx_install.HOMEBREW_PYTHON, shutil.which("python3"),
                  os.path.join(sys.base_prefix, "bin", "python3")]
    for python in candidates:
        if python and os.access(python, os.X_OK) and subprocess.run([python, "-c", code]).returncode == 0:
            return python
    return None


def test_a_venv_from_a_marked_python_accepts_pip(tmp_path):
    base = _marked_python()
    if base is None:
        pytest.skip("no Python with an EXTERNALLY-MANAGED marker on this machine")
    subprocess.run([base, "-m", "venv", "--without-pip", str(tmp_path / "v")], check=True)
    assert vnx_install._probe_python(os.path.abspath(base))[2] is True
    assert vnx_install._probe_python(str(tmp_path / "v" / "bin" / "python"))[2] is False
