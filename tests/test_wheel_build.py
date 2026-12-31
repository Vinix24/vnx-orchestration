import subprocess
import sys
import tempfile
import tomllib
import zipfile
from pathlib import Path

import pytest

from wheel_source_copy import copy_checkout

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts" / "lib"))
SHIPPED_CONFIG = {f".vnx/{name}.yaml" for name in ("governance_enforcement", "governance_profiles", "worker_permissions")}


def _commit_all(folder: Path) -> str:
    git = ["git", "-C", str(folder), "-c", "user.name=t", "-c", "user.email=t@example.com"]
    for args in (["init", "-q"], ["add", "-A"], ["commit", "-q", "--no-verify", "-m", "source"]):
        subprocess.run([*git, *args], check=True, capture_output=True)
    return subprocess.check_output([*git, "rev-parse", "HEAD"], text=True).strip()


@pytest.mark.integration
def test_wheel_builds():
    """Verify wheel can be built with python -m build."""
    with tempfile.TemporaryDirectory() as tmpdir:
        source = copy_checkout(Path(tmpdir) / "source", with_unadded_files=True)
        commit = _commit_all(source)
        (source / ".vnx" / "private.yaml").write_text("mine: 1\n", encoding="utf-8")
        stale = source / "build" / "lib" / "vnx_orchestration" / "BUILD_COMMIT"
        stale.parent.mkdir(parents=True)
        stale.write_text("c" * 40, encoding="utf-8")
        result = subprocess.run(
            [sys.executable, "-m", "build", "--wheel", "--outdir", tmpdir, str(source)],
            capture_output=True, text=True, timeout=120
        )
        assert result.returncode == 0, f"Build failed: {result.stderr}"
        wheels = list(Path(tmpdir).glob("vnx_orchestration-*.whl"))
        assert len(wheels) == 1, f"Expected 1 wheel, got {len(wheels)}"
        with zipfile.ZipFile(wheels[0]) as wheel:
            names = {n.removeprefix("vnx_orchestration/") for n in wheel.namelist()}
            built_from = wheel.read("vnx_orchestration/BUILD_COMMIT").decode() if "BUILD_COMMIT" in names else None
        tool = tomllib.loads((source / "pyproject.toml").read_text(encoding="utf-8"))["tool"]
        excluded = set(tool["setuptools"]["exclude-package-data"]["vnx_orchestration"])
        engine = {p.relative_to(source).as_posix() for p in (source / "scripts/lib").rglob("*.py")}
        assert "scripts/lib/envelope_prepare.py" in engine and not engine - names - excluded
        assert {n for n in names if n.startswith(".vnx/")} == SHIPPED_CONFIG
        assert built_from == commit + "\n"


def test_only_a_clean_checkout_names_its_commit(tmp_path, monkeypatch):
    from engine_commit import source_commit

    source = tmp_path / "source"
    (source / "inner").mkdir(parents=True)
    (source / "file").touch()
    assert source_commit(source)[0] is None  # no git at all
    commit = _commit_all(source)
    (source / "untracked").touch()
    assert source_commit(source) == (commit, "")
    assert source_commit(source / "inner")[0] is None  # an unpacked source inside another project
    monkeypatch.setenv("GIT_DIR", str(source / ".git"))  # of a caller, such as a hook
    assert source_commit(source / "inner")[0] is None
    (source / "file").write_text("two", encoding="utf-8")
    assert source_commit(source) == (None, "tracked files are changed")
    monkeypatch.setenv("PATH", str(tmp_path))
    assert "git does not run" in source_commit(source)[1]


def test_a_changed_checkout_leaves_no_commit_of_an_earlier_build(tmp_path, monkeypatch):
    from setuptools.dist import Distribution

    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parent.parent))
    from scripts.release.build_with_commit import BuildWithCommit

    source = tmp_path / "source"
    source.mkdir()
    (source / "file").write_text("one", encoding="utf-8")
    _commit_all(source)
    (source / "file").write_text("two", encoding="utf-8")
    stale = tmp_path / "lib" / "vnx_orchestration" / "BUILD_COMMIT"
    stale.parent.mkdir(parents=True)
    stale.write_text("c" * 40, encoding="utf-8")
    command = BuildWithCommit(Distribution())
    command.build_lib = str(tmp_path / "lib")
    command.ensure_finalized()
    monkeypatch.chdir(source)
    command.run()
    assert not stale.exists()
