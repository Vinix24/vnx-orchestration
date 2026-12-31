"""The frozen launchd stub and the side of the launcher that answers it (ADR-111 decision 2).

Every start runs the real stub with ``/bin/bash`` under a stand-in ``HOME``.
"""
from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from launchd_test_support import pinned_store, register_engine

REPO = Path(__file__).resolve().parents[1]
LAUNCHD = REPO / "scripts" / "launchd"
STUB = LAUNCHD / "vnx_pinned_launcher_stub.sh"
PROJECT = "stub-proj"
SCRIPT = "scripts/gate_obligation_runner.py"
LAUNCHER = "scripts/launchd/vnx_pinned_launcher.sh"
BETWEEN = ("VNX_STORE", "VNX_VIA_STUB", "VNX_CANARY_STAGING_ID", "VNX_CANARY_TREE")
SEVEN = BETWEEN + ("VNX_LAUNCHER_EXPLAIN", "VNX_ENGINE_MODE", "VNX_ENGINE_PATH")
# Stands in for the launcher of a release, to show what the stub hands over.
FAKE = (
    'echo "tree=$(cd "$(dirname "$0")/../.." && pwd -P)"\n'
    f"for v in {' '.join(BETWEEN)} VNX_LAUNCHER_EXPLAIN; do echo \"$v=${{!v-unset}}\"; done\n"
    'printf "args="; printf "<%s>" "$@"\n'
)
JOB = (
    "import os, pathlib\n"
    "pathlib.Path('ran').touch()\n"
    "print(pathlib.Path(__file__).resolve().parents[1])\n"
    f"print(sorted(set(os.environ) & {set(SEVEN)!r}))\n"
)
CANARY = {
    "staging_id": "s-1", "tree": "v2", "staged_at": "2026-12-31T00:00:00Z",
    "project_id": PROJECT, "script": SCRIPT, "kind": "release",
}


def _canary(**changes) -> str:
    return "".join(f"{k}={v}\n" for k, v in {**CANARY, **changes}.items() if v is not None)


def _store(tmp_path: Path, tree: str = "v1\n", canary=None, real: bool = False) -> Path:
    """A stand-in home with releases v1 and v2; ``real`` gives them the real launcher."""
    home = tmp_path / "home"
    versions = pinned_store(home, ["v1", "v2"], script=JOB)
    for release in (versions / "v1", versions / "v2"):
        (release / "scripts" / "launchd").mkdir()
        if real:
            os.symlink(REPO / "scripts" / "lib", release / "scripts" / "lib")
            for name in ("vnx_pinned_launcher.sh", "vnx_python.sh"):
                os.symlink(LAUNCHD / name, release / "scripts" / "launchd" / name)
        else:
            (release / LAUNCHER).write_text(FAKE, encoding="utf-8")
    (home / ".vnx-system" / "bin").mkdir()
    if tree is not None:
        (home / ".vnx-system" / "bin" / "launcher-tree").write_bytes(tree.encode())
    if canary is not None:
        (home / ".vnx-system" / "bin" / "launcher-canary").write_bytes(canary.encode())
    return home


def _start(home: Path, *args: str, **job_env: str) -> subprocess.CompletedProcess:
    env = {"HOME": str(home), "PATH": os.environ.get("PATH", ""), **job_env}
    return subprocess.run(
        ["/bin/bash", str(STUB), *(args or (PROJECT, SCRIPT))],
        capture_output=True, text=True, env=env, timeout=60,
    )


def _handed_over(result: subprocess.CompletedProcess) -> dict:
    assert result.returncode == 0, result.stderr
    return dict(line.split("=", 1) for line in result.stdout.splitlines())


def _release(home: Path, name: str) -> str:
    return str((home / ".vnx-system" / "versions" / name).resolve())


def _refused(result: subprocess.CompletedProcess) -> str:
    assert (result.returncode, result.stdout) == (78, ""), result.stdout + result.stderr
    assert len(result.stderr.splitlines()) == 1, result.stderr
    return result.stderr


def test_the_stub_has_at_most_sixty_lines_and_sources_nothing() -> None:
    lines = STUB.read_text(encoding="utf-8").splitlines()
    assert len(lines) <= 60  # the limit of ADR-111 decision 2
    assert not [l for l in lines if l.strip().startswith(("source ", ". ", "eval ", "python"))]


@pytest.mark.parametrize("tree", ["v1\n", "v1"])
def test_the_stub_starts_the_launcher_of_launcher_tree(tree, tmp_path: Path) -> None:
    home = _store(tmp_path, tree)
    got = _handed_over(_start(home, PROJECT, SCRIPT, "--flag", "a b"))
    assert got["tree"] == _release(home, "v1")
    assert got["args"] == f"<{PROJECT}><{SCRIPT}><--flag><a b>"
    assert (got["VNX_STORE"], got["VNX_VIA_STUB"]) == (str(home / ".vnx-system"), "1")


@pytest.mark.parametrize("tree", [
    None, "", "\n", "v1\nv2\n", "v1\n\n", "..\n", ".\n", "/\n", "v1/../v2\n", "v1\r\n",
    "absent\n", "out\n", "./v2\n", "v1..2\n", "bare\n",
])
def test_an_invalid_launcher_tree_is_refused(tree, tmp_path: Path) -> None:
    home = _store(tmp_path, tree, canary=_canary())
    outside = tmp_path / "outside" / "scripts" / "launchd"
    outside.mkdir(parents=True)
    (outside / "vnx_pinned_launcher.sh").write_text(FAKE, encoding="utf-8")
    versions = home / ".vnx-system" / "versions"
    os.symlink(tmp_path / "outside", versions / "out")
    shutil.copytree(versions / "v1", versions / "v1..2")  # a good release, but not a good name
    (versions / "bare").mkdir()
    assert "launcher-tree" in _refused(_start(home))


@pytest.mark.parametrize("folder", ["", "home"])
def test_a_home_that_is_no_absolute_path_is_refused(folder, tmp_path: Path) -> None:
    assert "HOME is not an absolute path" in _refused(_start(_store(tmp_path), HOME=folder))


@pytest.mark.parametrize("kind", ["release", "migration"])
def test_the_canary_pair_takes_the_candidate_and_a_job_beside_it_does_not(kind, tmp_path: Path) -> None:
    home = _store(tmp_path, canary=_canary(kind=kind).rstrip("\n"))
    pair = _handed_over(_start(home))
    assert pair["tree"] == _release(home, "v2")
    assert (pair["VNX_CANARY_STAGING_ID"], pair["VNX_CANARY_TREE"]) == ("s-1", "v2")
    for args in ((PROJECT, "scripts/other.py"), (PROJECT + "-2", SCRIPT), (PROJECT[:-1], SCRIPT)):
        beside = _handed_over(_start(home, *args))
        assert beside["tree"] == _release(home, "v1")
        assert beside["VNX_CANARY_TREE"] == beside["VNX_CANARY_STAGING_ID"] == "unset"


@pytest.mark.parametrize("canary", [
    "", *[_canary(**{key: None}) for key in CANARY], *[_canary(**{key: ""}) for key in CANARY],
    _canary(extra="1"), _canary() + "tree=v2\n", _canary() + "\n", _canary() + "junk\n",
    _canary(kind="other"), _canary(tree=" v2"), _canary().replace("tree=", "tree ="),
    _canary().replace("\n", "\r\n"), _canary(staging_id="s\r1"), _canary(project_id=None) + "tree=v2\n", "directory", "dead link",
])
def test_a_malformed_canary_never_stops_a_job(canary, tmp_path: Path) -> None:
    special = canary in ("directory", "dead link")
    home = _store(tmp_path, canary=None if special else canary)
    path = home / ".vnx-system" / "bin" / "launcher-canary"
    if canary == "directory":
        path.mkdir()
    elif canary == "dead link":
        path.symlink_to(tmp_path / "gone")
    result = _start(home)
    assert _handed_over(result)["tree"] == _release(home, "v1")
    assert len(result.stderr.splitlines()) == 1 and "canary ignored" in result.stderr


@pytest.mark.parametrize("candidate", ["..", "v1/../v2", "absent"])
def test_an_invalid_candidate_refuses_the_canary_pair_only(candidate, tmp_path: Path) -> None:
    home = _store(tmp_path, canary=_canary(tree=candidate))
    assert "canary tree" in _refused(_start(home))
    assert _handed_over(_start(home, PROJECT, "scripts/other.py"))["tree"] == _release(home, "v1")


@pytest.mark.parametrize("name", BETWEEN + ("VNX_LAUNCHER_EXPLAIN",))
def test_only_explain_is_taken_from_the_environment(name, tmp_path: Path) -> None:
    home = _store(tmp_path)
    expected = {
        "VNX_STORE": str(home / ".vnx-system"), "VNX_VIA_STUB": "1",
        "VNX_CANARY_STAGING_ID": "unset", "VNX_CANARY_TREE": "unset", "VNX_LAUNCHER_EXPLAIN": "inherited",
    }
    assert _handed_over(_start(home, **{name: "inherited"}))[name] == expected[name]


def _project(tmp_path: Path, home: Path, pin=None) -> Path:
    checkout = tmp_path / "checkout"
    register_engine(home, checkout, PROJECT)
    if pin is not None:
        (checkout / ".vnx-version").write_text(pin + "\n", encoding="utf-8")
    return checkout


def test_a_pin_resolves_in_the_store_and_the_plist_home_does_not_count(tmp_path: Path) -> None:
    home = _store(tmp_path, real=True)
    _project(tmp_path, home, pin="2")
    other = pinned_store(tmp_path / "other", ["v2"], script=JOB)
    result = _start(home, VNX_HOME=str(other / "v2"), VNX_ENGINE_MODE="declared", VNX_ENGINE_PATH="/x")
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == [_release(home, "v2"), "[]"]


@pytest.mark.parametrize("via_stub", [True, False])
def test_which_store_answers_a_pin(via_stub, tmp_path: Path) -> None:
    """Behind the stub its own store, also through a linked ``versions``; without it ``VNX_HOME_ROOT``, as before."""
    home = _store(tmp_path, real=True)
    _project(tmp_path, home, pin="2")
    other = pinned_store(tmp_path / "other", ["v2"], script=JOB)
    versions = home / ".vnx-system" / "versions"
    versions.rename(tmp_path / "releases")
    versions.symlink_to(tmp_path / "releases")
    env = {"VNX_HOME_ROOT": str(other.parent)}
    if via_stub:
        result = _start(home, **env)
    else:
        env.update(HOME=str(home), PATH=os.environ.get("PATH", ""), VNX_HOME=str(tmp_path / "releases" / "v1"))
        result = subprocess.run(["/bin/bash", str(LAUNCHD / "vnx_pinned_launcher.sh"), PROJECT, SCRIPT],
                                capture_output=True, text=True, env=env, timeout=60)
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines()[0] == str(((tmp_path / "releases" if via_stub else other) / "v2").resolve())


@pytest.mark.parametrize("via_stub", [True, False])
def test_the_job_sees_none_of_the_seven_variables(via_stub, tmp_path: Path) -> None:
    home = _store(tmp_path, canary=_canary(), real=True)
    checkout = _project(tmp_path, home)
    declared = _release(home, "v1")
    env = {name: "inherited" for name in SEVEN}
    env.update(VNX_ENGINE_MODE="declared", VNX_ENGINE_PATH=declared,
               VNX_LAUNCHER_EXPLAIN="0", VNX_HOME=declared)
    if via_stub:
        result = _start(home, **env)
    else:
        env.update(HOME=str(home), PATH=os.environ.get("PATH", ""), VNX_VIA_STUB="true",
                   VNX_LAUNCHER_EXPLAIN="1")  # only exactly "1" counts as the stub
        result = subprocess.run(["/bin/bash", str(LAUNCHD / "vnx_pinned_launcher.sh"), PROJECT, SCRIPT],
                                capture_output=True, text=True, env=env, timeout=60)
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == [declared, "[]"]
    assert (checkout / "ran").exists()


def test_behind_the_stub_a_project_without_a_pin_is_refused(tmp_path: Path) -> None:
    home = _store(tmp_path, real=True)
    checkout = _project(tmp_path, home)
    assert "VNX_ENGINE_MODE" in _refused(_start(home))
    assert not (checkout / "ran").exists()


def test_the_stub_flag_without_a_store_is_refused(tmp_path: Path) -> None:
    home = _store(tmp_path, real=True)
    _project(tmp_path, home, pin="1")
    result = subprocess.run(
        ["/bin/bash", str(home / ".vnx-system" / "versions" / "v1" / LAUNCHER), PROJECT, SCRIPT],
        capture_output=True, text=True, timeout=60,
        env={"HOME": str(home), "PATH": os.environ.get("PATH", ""), "VNX_VIA_STUB": "1"},
    )
    assert "VNX_STORE" in _refused(result)


def test_explain_prints_the_choice_or_the_refusal_and_starts_nothing(tmp_path: Path) -> None:
    home = _store(tmp_path, real=True)
    checkout = _project(tmp_path, home, pin="2")
    result = _start(home, VNX_LAUNCHER_EXPLAIN="1")
    assert result.returncode == 0, result.stderr
    got = dict(line.split("=", 1) for line in result.stdout.splitlines())
    assert Path(got["tree"]).resolve() == Path(_release(home, "v1"))
    assert got["engine"] == _release(home, "v2")
    assert Path(got["interpreter"]).name.startswith("python")

    (checkout / ".vnx-version").write_text("9\n", encoding="utf-8")
    assert "'9'" in _refused(_start(home, VNX_LAUNCHER_EXPLAIN="1"))
    assert not (checkout / "ran").exists()
