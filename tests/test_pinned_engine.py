"""tests/test_pinned_engine.py — a start resolves the project's pin, or refuses (fleet PR-3).

The contract of ``scripts/lib/pinned_engine.py``: no pin -> the declared home; a pin that
resolves (with or without the decorative ``v``) -> that tree; a dead, malformed or
escaping pin -> exit 78 with ONE stderr line naming project, pin and the directory
searched; an unregistered project id -> exit 78; a chosen tree without the launcher's
relative script -> exit 78 naming pin and missing path, never a fallback.
Registry, store and checkout all live under a tmp ``HOME``.
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
LIB_DIR = REPO / "scripts" / "lib"
sys.path.insert(0, str(LIB_DIR))

import pinned_engine
from launchd_test_support import pinned_store, register_engine

PROJECT = "pinned-proj"
RELATIVE_SCRIPT = "scripts/gate_obligation_runner.py"


@pytest.fixture
def home(tmp_path: Path, monkeypatch) -> Path:
    """A tmp HOME: the registry, the store and the checkout all live under it."""
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.delenv("VNX_HOME_ROOT", raising=False)
    return fake_home


def _checkout(tmp_path: Path, home: Path, pin=None) -> Path:
    checkout = tmp_path / "checkout"
    register_engine(home, checkout, PROJECT)
    if pin is not None:
        (checkout / ".vnx-version").write_text(pin + "\n", encoding="utf-8")
    return checkout


def _cli(home: Path, *args: str, **job_env: str) -> subprocess.CompletedProcess:
    env = {"HOME": str(home), "PATH": os.environ.get("PATH", ""), **job_env}
    return subprocess.run(
        [sys.executable, str(LIB_DIR / "pinned_engine.py"), *args],
        capture_output=True, text=True, env=env, timeout=60,
    )


def _one_stderr_line(result: subprocess.CompletedProcess) -> str:
    lines = result.stderr.splitlines()
    assert len(lines) == 1, f"expected one stderr line, got {lines!r}"
    return lines[0]


def test_no_pin_uses_the_declared_home(tmp_path: Path, home: Path) -> None:
    versions = pinned_store(home, ["v1.7.5", "v1.7.6"], current="v1.7.6")
    _checkout(tmp_path, home)

    choice = pinned_engine.resolve_engine(PROJECT, home / ".vnx-system" / "current")

    assert (choice.source, choice.pin) == (pinned_engine.SOURCE_DECLARED, None)
    assert choice.engine_root == (versions / "v1.7.6").resolve()


@pytest.mark.parametrize("pin", ["1.7.5", "v1.7.5"])
def test_installed_pin_wins_over_the_declared_home(pin: str, tmp_path: Path, home: Path) -> None:
    versions = pinned_store(home, ["v1.7.5", "v1.7.6"], current="v1.7.6")
    _checkout(tmp_path, home, pin=pin)

    choice = pinned_engine.resolve_engine(PROJECT, home / ".vnx-system" / "current")

    assert (choice.source, choice.pin) == (pinned_engine.SOURCE_PIN, pin)
    assert choice.engine_root == (versions / "v1.7.5").resolve()


def test_no_pin_cli_prints_the_declared_engine_root(tmp_path: Path, home: Path) -> None:
    versions = pinned_store(home, ["v1.7.6"], current="v1.7.6")
    _checkout(tmp_path, home)

    result = _cli(home, PROJECT, str(home / ".vnx-system" / "current"))

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == str((versions / "v1.7.6").resolve())


def test_dead_pin_exits_78_naming_project_pin_and_directory(tmp_path: Path, home: Path) -> None:
    versions = pinned_store(home, ["v1.7.6"], current="v1.7.6")
    _checkout(tmp_path, home, pin="9.9.9")

    result = _cli(home, PROJECT, str(home / ".vnx-system" / "current"))

    assert result.returncode == pinned_engine.EX_CONFIG
    assert result.stdout == ""
    line = _one_stderr_line(result)
    assert PROJECT in line and "9.9.9" in line and str(versions) in line


def test_unregistered_project_exits_78(home: Path) -> None:
    pinned_store(home, ["v1.7.6"], current="v1.7.6")

    result = _cli(home, "never-registered", str(home / ".vnx-system" / "current"))

    assert result.returncode == pinned_engine.EX_CONFIG
    assert result.stdout == ""
    line = _one_stderr_line(result)
    assert "never-registered" in line and "projects.json" in line


def test_pin_with_a_parent_reference_exits_78(tmp_path: Path, home: Path) -> None:
    versions = pinned_store(home, ["v1.7.5"], current="v1.7.5")
    _checkout(tmp_path, home, pin="../v1.7.5")

    result = _cli(home, PROJECT, str(home / ".vnx-system" / "current"))

    assert result.returncode == pinned_engine.EX_CONFIG
    line = _one_stderr_line(result)
    assert PROJECT in line and ".vnx-version" in line and str(versions) in line


def test_pin_escaping_the_versions_root_exits_78(tmp_path: Path, home: Path) -> None:
    versions = pinned_store(home, ["v1.7.6"], current="v1.7.6")
    outside = tmp_path / "outside-release"
    outside.mkdir()
    os.symlink(outside, versions / "v9.9.9")
    _checkout(tmp_path, home, pin="9.9.9")

    result = _cli(home, PROJECT, str(home / ".vnx-system" / "current"))

    assert result.returncode == pinned_engine.EX_CONFIG
    line = _one_stderr_line(result)
    assert PROJECT in line and "9.9.9" in line and str(versions) in line


def test_missing_relative_script_in_the_pinned_tree_exits_78(tmp_path: Path, home: Path) -> None:
    versions = pinned_store(home, ["v1.7.5"], current="v1.7.5")
    _checkout(tmp_path, home, pin="1.7.5")

    result = _cli(home, PROJECT, str(home / ".vnx-system" / "current"), RELATIVE_SCRIPT)

    assert result.returncode == pinned_engine.EX_CONFIG
    assert result.stdout == ""
    line = _one_stderr_line(result)
    assert PROJECT in line and "1.7.5" in line
    assert str(versions / "v1.7.5" / RELATIVE_SCRIPT) in line


def test_present_relative_script_is_accepted(tmp_path: Path, home: Path) -> None:
    versions = pinned_store(home, ["v1.7.5"], script="print('stub')\n", current="v1.7.5")
    _checkout(tmp_path, home, pin="1.7.5")

    result = _cli(home, PROJECT, str(home / ".vnx-system" / "current"), RELATIVE_SCRIPT)

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == str((versions / "v1.7.5").resolve())


# --require-pin: a project without a pin starts only on a tree its job names itself.


def _unpinned(tmp_path: Path, home: Path) -> tuple[Path, str]:
    """A project without a pin: (a tree with the script outside the store, the declared home)."""
    pinned_store(home, ["v1.7.6"], script="print('stub')\n", current="v1.7.6")
    _checkout(tmp_path, home)
    tree = tmp_path / "engine"
    (tree / RELATIVE_SCRIPT).parent.mkdir(parents=True)
    (tree / RELATIVE_SCRIPT).write_text("print('stub')\n", encoding="utf-8")
    return tree, str(home / ".vnx-system" / "current")


def _refusal(result: subprocess.CompletedProcess) -> str:
    assert result.returncode == pinned_engine.EX_CONFIG, result.stderr
    assert result.stdout == ""
    line = _one_stderr_line(result)
    assert PROJECT in line
    return line


def test_require_pin_refuses_a_project_without_a_pin(tmp_path: Path, home: Path) -> None:
    _, declared = _unpinned(tmp_path, home)

    line = _refusal(_cli(home, "--require-pin", PROJECT, declared, RELATIVE_SCRIPT))

    assert ".vnx-version" in line and "VNX_ENGINE_MODE is not 'declared'" in line


@pytest.mark.parametrize("script", [[], [RELATIVE_SCRIPT]])
def test_require_pin_takes_the_declared_tree_and_resolves_a_link(script, tmp_path: Path, home: Path) -> None:
    tree, declared = _unpinned(tmp_path, home)
    link = tmp_path / "engine-link"
    link.symlink_to(tree, target_is_directory=True)

    for named in (tree, link):
        result = _cli(home, "--require-pin", "--source", PROJECT, declared, *script,
                      VNX_ENGINE_MODE="declared", VNX_ENGINE_PATH=str(named))
        assert (result.returncode, result.stderr) == (0, "")
        assert result.stdout == f"{tree.resolve()}\n"  # one line: no pin= for a declared tree


@pytest.mark.parametrize("mode, path, reason", [
    (None, "{tree}", "MODE"),
    ("", "{tree}", "MODE"),
    ("Declared", "{tree}", "MODE"),
    (" declared", "{tree}", "MODE"),
    ("pin", "{tree}", "MODE"),
    ("declared", None, "not an absolute path"),
    ("declared", "", "not an absolute path"),
    ("declared", "~/x", "not an absolute path"),
    ("declared", "engine", "not an absolute path"),
    ("declared", "{tree}/" + RELATIVE_SCRIPT, "not a directory"),
    ("declared", "{tree}/absent", "not a directory"),
    ("declared", "{tmp}/loop", "VNX_ENGINE_PATH"),
    ("declared", "{tmp}", "without"),
    ("declared", "{tmp}/absent\nsecond", "not a directory"),
    ("declared", "{tmp}/real\nsecond", "holds a newline"),
])
def test_require_pin_refuses_an_unclear_declared_tree(mode, path, reason, tmp_path: Path, home: Path) -> None:
    tree, declared = _unpinned(tmp_path, home)
    (home / "x").symlink_to(tree)  # what ~/x would reach if anything were expanded
    (tmp_path / "loop").symlink_to(tmp_path / "loop")
    (tmp_path / "real\nsecond" / "scripts").mkdir(parents=True)
    (tmp_path / "real\nsecond" / RELATIVE_SCRIPT).write_text("", encoding="utf-8")
    job_env = {} if mode is None else {"VNX_ENGINE_MODE": mode}
    if path is not None:
        job_env["VNX_ENGINE_PATH"] = path.format(tree=tree, tmp=tmp_path)

    line = _refusal(_cli(home, "--require-pin", PROJECT, declared, RELATIVE_SCRIPT, **job_env))

    assert reason in line


def test_require_pin_refuses_a_tree_it_cannot_check_and_a_newline_in_the_script(tmp_path: Path, home: Path) -> None:
    """A name over the file system's limit makes the check itself fail on some Pythons."""
    tree, declared = _unpinned(tmp_path, home)

    for script in ("x" * 300, "scripts/a\nb.py"):
        _refusal(_cli(home, "--require-pin", PROJECT, declared, script,
                      VNX_ENGINE_MODE="declared", VNX_ENGINE_PATH=str(tree)))


def test_require_pin_lets_a_good_pin_win_over_the_declared_tree(tmp_path: Path, home: Path) -> None:
    tree, declared = _unpinned(tmp_path, home)
    _checkout(tmp_path, home, pin="1.7.6")

    result = _cli(home, "--require-pin", PROJECT, declared, RELATIVE_SCRIPT,
                  VNX_ENGINE_MODE="declared", VNX_ENGINE_PATH=str(tree))

    assert result.returncode == 0, result.stderr
    assert result.stdout == f"{(home / '.vnx-system/versions/v1.7.6').resolve()}\n"


@pytest.mark.parametrize("pin, named", [("9.9.9", "pins '9.9.9'"), ("../x", "invalid pin"), (None, "not a readable file")])
def test_require_pin_keeps_the_refusal_of_a_broken_pin(pin, named, tmp_path: Path, home: Path) -> None:
    """``None`` is a ``.vnx-version`` that is a dead link: a broken pin, not a missing one."""
    tree, declared = _unpinned(tmp_path, home)
    checkout = _checkout(tmp_path, home, pin=pin)
    if pin is None:
        (checkout / ".vnx-version").symlink_to(tmp_path / "gone")

    line = _refusal(_cli(home, "--require-pin", PROJECT, declared, RELATIVE_SCRIPT,
                         VNX_ENGINE_MODE="declared", VNX_ENGINE_PATH=str(tree)))

    assert named in line


def test_without_the_flag_the_two_variables_are_not_read(tmp_path: Path, home: Path) -> None:
    tree, declared = _unpinned(tmp_path, home)

    result = _cli(home, PROJECT, declared, RELATIVE_SCRIPT,
                  VNX_ENGINE_MODE="declared", VNX_ENGINE_PATH=str(tree))

    assert (result.returncode, result.stderr) == (0, "")
    assert result.stdout == f"{Path(declared).resolve()}\n"


def test_require_pin_with_a_checkout_is_a_usage_error(tmp_path: Path, home: Path) -> None:
    _, declared = _unpinned(tmp_path, home)

    result = _cli(home, "--require-pin", "--checkout", str(tmp_path / "checkout"), declared)

    assert (result.returncode, result.stdout) == (pinned_engine.EX_USAGE, "")
    assert "[--require-pin] <project_id>" in result.stderr


def test_only_the_launcher_passes_the_flag_and_only_behind_the_stub() -> None:
    """A plist that calls the version launcher directly can never meet the refusal."""
    found = subprocess.run(
        ["git", "grep", "-lF", "-e", "--require-pin", "-e", "require_pin=True", "--", ".", ":!tests", ":!docs",
         ":!changelog.d"],
        cwd=REPO, capture_output=True, text=True, timeout=60,
    )
    launcher = "scripts/launchd/vnx_pinned_launcher.sh"
    assert found.stdout.splitlines() == [launcher, "scripts/lib/pinned_engine.py"], found.stderr
    passing = [line for line in (REPO / launcher).read_text().splitlines() if "--require-pin" in line]
    assert passing == ['[ "$VIA_STUB" != 1 ] || REQUIRE_PIN=--require-pin']
