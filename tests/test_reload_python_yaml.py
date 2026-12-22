"""OI-3074: reloads select one YAML-capable Python before any launchd mutation."""
from __future__ import annotations

import os
import shlex
import sys
from pathlib import Path

import pytest

from launchd_test_support import recording_launchctl
from test_reload_plist_pipefail import LAUNCHD_DIR, PROJECT, _engine, _run, _setup

TEMPLATE = "com.vnx.cleanup-reviewed-worktrees"


def _executable(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/bash\n" + body + "\n", encoding="utf-8")
    path.chmod(0o755)
    return path


def _bad_python(path: Path) -> Path:
    return _executable(path, 'if [ "$1" = --version ]; then echo "Python 3.12.9"; exit 0; fi\n'
                       'echo "No module named yaml" >&2; exit 1')


@pytest.fixture
def host(tmp_path, monkeypatch):
    home, env = _setup(tmp_path)
    engine = _engine(tmp_path, home)
    log = recording_launchctl(tmp_path / "bin", monkeypatch)
    env.update(PATH=os.environ["PATH"], VNX_HOME=str(engine), VNX_PROJECT_ID=PROJECT)
    _bad_python(tmp_path / "bin" / "python3")
    return home, engine, env, log


def test_reload_uses_yaml_venv_for_every_python_call(host, tmp_path):
    home, engine, env, log = host
    calls = tmp_path / "python-calls"
    _executable(engine / ".venv/bin/python",
                f'printf "%s\\n" "$*" >> {shlex.quote(str(calls))}\n'
                f'exec {shlex.quote(sys.executable)} "$@"')

    result = _run(["bash", str(LAUNCHD_DIR / "reload_plist.sh"), TEMPLATE], env)

    assert result.returncode == 0, result.stdout + result.stderr
    recorded = calls.read_text()
    assert recorded.count("-c import yaml") == 1
    assert "launchd_install_guard.py" in recorded
    assert "launchd_project_root.py" in recorded
    assert "import plistlib" in recorded
    assert (home / "Library/LaunchAgents" / f"{TEMPLATE}.{PROJECT}.plist").is_file()
    assert "bootstrap " in log.read_text()


@pytest.mark.parametrize("existing", [False, True])
def test_no_yaml_refuses_before_write_or_launchctl(host, existing):
    home, engine, env, log = host
    venv = _bad_python(engine / ".venv/bin/python")
    dest = home / "Library/LaunchAgents" / f"{TEMPLATE}.{PROJECT}.plist"
    if existing:
        dest.write_text("existing agent must stay intact\n")
    before = {p.name: p.read_bytes() for p in dest.parent.iterdir()}

    result = _run(["bash", str(LAUNCHD_DIR / "reload_plist.sh"), TEMPLATE], env)

    assert result.returncode != 0
    assert len(result.stderr.splitlines()) == 1, result.stderr
    assert f"{venv} (no yaml)" in result.stderr
    assert "vnx_python.sh" in result.stderr
    assert "python3 (no yaml)" in result.stderr
    assert {p.name: p.read_bytes() for p in dest.parent.iterdir()} == before
    assert log.read_text() == ""


@pytest.fixture
def selector(tmp_path):
    """Control the resolver result without depending on Homebrew being installed."""
    launchd = tmp_path / "launchd with spaces"
    launchd.mkdir()
    helper = launchd / "vnx_reload_python.sh"
    helper.write_bytes((LAUNCHD_DIR / helper.name).read_bytes())
    return helper, launchd / "vnx_python.sh"


def test_resolver_candidate_used_when_venv_missing(host, selector):
    _, engine, env, _ = host
    helper, resolver = selector
    candidate = _executable(resolver.parent / "python with yaml",
                            f'exec {shlex.quote(sys.executable)} "$@"')
    _executable(resolver, f'printf "%s\\n" {shlex.quote(str(candidate))}')

    result = _run(["bash", str(helper), str(engine)], env)

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == str(candidate)
    assert result.stderr == ""


@pytest.mark.parametrize("resolver_result", ["no-yaml", "missing", "empty", "failure"])
def test_fallback_needs_positive_yaml_probe(host, selector, tmp_path, resolver_result):
    _, engine, env, _ = host
    helper, resolver = selector
    candidate = tmp_path / "candidate"
    if resolver_result == "no-yaml":
        _bad_python(candidate)
    body = f'printf "%s\\n" {shlex.quote(str(candidate))}'
    if resolver_result == "empty":
        body = "exit 0"
    elif resolver_result == "failure":
        body = 'echo "resolver error" >&2; exit 78'
    _executable(resolver, body)
    good = _executable(tmp_path / "bin/python3", f'exec {shlex.quote(sys.executable)} "$@"')

    result = _run(["bash", str(helper), str(engine)], env)

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == str(good)
    _bad_python(good)
    refused = _run(["bash", str(helper), str(engine)], env)
    assert refused.returncode != 0
    assert refused.stdout == ""
    assert len(refused.stderr.splitlines()) == 1
    assert f"{engine}/.venv/bin/python (missing)" in refused.stderr
    assert "vnx_python.sh" in refused.stderr
    assert "python3 (no yaml)" in refused.stderr
    assert ("no yaml" if resolver_result == "no-yaml" else "missing") in refused.stderr
    if resolver_result == "failure":
        assert "resolver error" in refused.stderr


def test_missing_python3_and_invalid_usage(host, selector, tmp_path):
    _, engine, env, _ = host
    helper, resolver = selector
    _executable(resolver, "exit 78")
    path = tmp_path / "no-python"
    path.mkdir()
    # Only tools the shell helper itself needs; no host Python can leak through PATH.
    for command in ("bash", "dirname"):
        (path / command).symlink_to(f"/bin/{command}" if command == "bash" else "/usr/bin/dirname")
    env["PATH"] = str(path)
    result = _run(["/bin/bash", str(helper), str(engine)], env)
    assert result.returncode != 0
    assert "python3 (missing)" in result.stderr
    assert len(result.stderr.splitlines()) == 1
    for args in ([], [""], [str(engine), "extra"]):
        result = _run(["/bin/bash", str(helper), *args], env)
        assert result.returncode != 0
        assert "usage:" in result.stderr


@pytest.mark.parametrize("yaml_available", [True, False])
def test_classifier_selects_yaml_before_config_and_launchctl(host, tmp_path, yaml_available):
    home, engine, env, log = host
    calls = tmp_path / "python-calls"
    venv = engine / ".venv/bin/python"
    if yaml_available:
        _executable(venv, f'printf "%s\\n" "$*" >> {shlex.quote(str(calls))}\n'
                    f'exec {shlex.quote(sys.executable)} "$@"')
    else:
        _bad_python(venv)

    result = _run(["bash", str(LAUNCHD_DIR / "reload_receipt_classifier.sh")], env)

    if yaml_available:
        assert result.returncode == 0, result.stdout + result.stderr
        assert "config_cli.py get --raw VNX_RECEIPT_CLASSIFIER_ENABLED" in calls.read_text()
        assert "VNX_RECEIPT_CLASSIFIER_ENABLED=0 (effective configuration)" in result.stdout
        assert "load " in log.read_text()
    else:
        assert result.returncode != 0
        assert len(result.stderr.splitlines()) == 1, result.stderr
        assert "no reload interpreter can import yaml" in result.stderr
        assert list((home / "Library/LaunchAgents").iterdir()) == []
        assert log.read_text() == ""
