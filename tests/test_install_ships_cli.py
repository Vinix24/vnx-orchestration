"""A fresh install carries vnx_cli, and init reports a failed settings merge (OI-3641)."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import venv
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import vnx_cli  # noqa: E402
import vnx_init  # noqa: E402


@pytest.fixture(scope="module")
def fresh_init(tmp_path_factory):
    """One real install, then ``vnx init`` from an empty folder without an installed vnx."""
    root = tmp_path_factory.mktemp("fresh")
    project, home, empty = root / "project", root / "home", root / "empty"
    for folder in (project, home, empty):
        folder.mkdir()
    # A venv without packages: its python3 cannot see a vnx installed on this machine.
    venv.create(root / "venv", with_pip=False, symlinks=True)
    bin_dir = root / "venv" / "bin"
    launchctl = bin_dir / "launchctl"
    launchctl.write_text("#!/bin/sh\nexit 0\n")
    launchctl.chmod(0o755)
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("VNX_", "CLAUDE")) and k not in ("PROJECT_ROOT", "PYTHONPATH")}
    env.update(HOME=str(home), PATH=f"{bin_dir}{os.pathsep}{env['PATH']}")

    def run(*argv):
        return subprocess.run(argv, cwd=empty, env=env, capture_output=True, text=True,
                              timeout=300, stdin=subprocess.DEVNULL)

    probe = run("python3", "-c", "import vnx_cli")
    assert "ModuleNotFoundError" in probe.stderr, "the test python must not find vnx_cli"
    install = run("bash", str(REPO_ROOT / "install.sh"), str(project))
    assert install.returncode == 0, install.stdout + install.stderr
    init = run(str(project / ".vnx" / "bin" / "vnx"), "init")
    return project, init


def test_fresh_init_writes_settings_with_hooks(fresh_init):
    project, init = fresh_init
    settings = project / ".claude" / "settings.json"
    assert settings.is_file(), init.stdout + init.stderr
    assert json.loads(settings.read_text())["hooks"]
    assert (project / ".vnx" / "vnx_cli" / "_reexec.py").is_file()


def _bootstrap(tmp_path: Path, script: str) -> vnx_init.StepResult:
    vnx_home, project = tmp_path / "vnx", tmp_path / "project"
    (vnx_home / "hooks").mkdir(parents=True)
    (vnx_home / "bin").mkdir()
    project.mkdir(exist_ok=True)
    (vnx_home / "hooks" / "sessionstart.sh").write_text("#!/bin/sh\n")
    stand_in = vnx_home / "bin" / "vnx"
    stand_in.write_text(f"#!/bin/sh\n{script}\n")
    stand_in.chmod(0o755)
    return vnx_init.bootstrap_hooks({"PROJECT_ROOT": str(project), "VNX_HOME": str(vnx_home)})


@pytest.mark.parametrize("script, reason", [
    ("echo first >&2; echo boom-reason >&2; exit 1", "exit 1: boom-reason"),
    ("exit 0", "wrote no .claude/settings.json"),
])
def test_failed_merge_is_a_fail_with_reason_and_repair(tmp_path, script, reason):
    result = _bootstrap(tmp_path, script)
    assert result.status == vnx_init.FAIL
    assert reason in result.message
    assert "vnx regen-settings --merge" in result.message
    assert "first" not in result.message


def test_long_stderr_line_is_cut(tmp_path):
    limit = vnx_init.STDERR_LINE_LIMIT
    result = _bootstrap(tmp_path, f"echo {'x' * (limit + 300)} >&2; exit 1")
    assert "x" * limit in result.message
    assert "x" * (limit + 1) not in result.message


def test_hanging_merge_is_a_fail(tmp_path, monkeypatch):
    monkeypatch.setattr(vnx_init, "REGEN_TIMEOUT_SECONDS", 0.5, raising=False)
    result = _bootstrap(tmp_path, f"exec {shutil.which('sleep')} 30")
    assert result.status == vnx_init.FAIL
    assert "timed out" in result.message
    assert "vnx regen-settings --merge" in result.message


def test_missing_vnx_binary_is_a_fail(tmp_path):
    (tmp_path / "vnx" / "hooks").mkdir(parents=True)
    (tmp_path / "vnx" / "hooks" / "sessionstart.sh").write_text("#!/bin/sh\n")
    result = vnx_init.bootstrap_hooks(
        {"PROJECT_ROOT": str(tmp_path / "project"), "VNX_HOME": str(tmp_path / "vnx")})
    assert result.status == vnx_init.FAIL
    assert "could not start" in result.message


@pytest.mark.parametrize("existing", [False, True])
def test_successful_merge_passes(tmp_path, existing):
    script = 'mkdir -p "$PROJECT_ROOT/.claude"; echo "{}" > "$PROJECT_ROOT/.claude/settings.json"'
    if existing:
        (tmp_path / "project" / ".claude").mkdir(parents=True)
        (tmp_path / "project" / ".claude" / "settings.json").write_text("{}")
        script = "exit 0"
    result = _bootstrap(tmp_path, script)
    assert result.status == vnx_init.PASS, result.message


MERGES = "vnx_settings_merge.py", "vnx_worker_permissions_merge.py"


@pytest.mark.parametrize("pin, bad, says", [
    (vnx_cli.__version__, None, None), (f"v{vnx_cli.__version__}", None, None), (None, None, None),
    ("0.0.1", None, f"is {vnx_cli.__version__}; run `pip install vnx-orchestration==0.0.1`"),
    ("", None, "no version can be read"), ("../x", None, "no version can be read"),
    *((None, name, f"{name} exit 1: boom-reason; ") for name in MERGES)])
def test_the_package_merges_by_itself_and_only_for_its_own_version(tmp_path, monkeypatch, pin, bad, says):
    """The layout of the wheel: the engine folders, and no `bin/`."""
    home, project = tmp_path / "vnx", tmp_path / "project"
    (home / "scripts").mkdir(parents=True), project.mkdir(), monkeypatch.setenv("HOME", str(tmp_path))  # no account there
    for name in "hooks", "templates", "scripts/lib", *(f"scripts/{one}" for one in MERGES if one != bad):
        (home / name).symlink_to(REPO_ROOT / name)
    if bad:
        (home / "scripts" / bad).write_text("raise SystemExit('boom-reason')")
    if pin is not None:
        (project / ".vnx-version").write_text(pin + "\n")
    result, settings = vnx_init.bootstrap_hooks({"PROJECT_ROOT": str(project), "VNX_HOME": str(home)}), project / ".claude/settings.json"
    if says:
        assert result.status == vnx_init.FAIL and says in result.message and result.message.endswith("repair with: vnx setup"), result
        assert bad or not settings.parent.exists()  # a file of the wrong version would read as one of the project
    else:
        assert result.status == vnx_init.PASS, result
        assert f"{project}/.claude/hooks/sessionstart.sh" in json.dumps(json.loads(settings.read_text())["hooks"]["SessionStart"])
