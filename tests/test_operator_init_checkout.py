"""A clone without a central install renders its settings; nothing else follows a checkout (OI-3883).

The real commands, from a copy of this tree: ``git clone`` would miss what is not committed."""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "scripts" / "lib"))

import pinned_engine
from launchd_test_support import register_engine

VERSION = (REPO / "VERSION").read_text(encoding="utf-8").strip()
OLD_SETTINGS = b'{"env": {"MINE": "1"}}\n'
WAYS_ON = f"install it with `install-central.sh --version v{VERSION}`, or change the pin in "


@pytest.fixture(scope="module")
def tree(tmp_path_factory) -> Path:
    """This tree as a checkout of its own, without the tests and the docs."""
    root = tmp_path_factory.mktemp("clone").resolve() / "vnx"
    listed = subprocess.run(["git", "-C", str(REPO), "ls-files", "-z"], check=True, capture_output=True, text=True)
    for name in filter(None, listed.stdout.split("\0")):
        if not name.startswith(("tests/", "docs/", "packages/")) and os.path.lexists(REPO / name):
            (root / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(REPO / name, root / name, follow_symlinks=False)
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    return root


class _User:
    def __init__(self, base: Path, engine: Path):
        self.engine, self.home, self.project = engine, base / "home", base / "project"
        self.versions = self.home / ".vnx-system" / "versions"
        self.settings = self.project / ".claude" / "settings.json"
        self.settings.parent.mkdir(parents=True)
        self.settings.write_bytes(OLD_SETTINGS)
        self.pin(VERSION)
        stub = base / "bin" / "launchctl"  # no job of this machine is ever touched
        stub.parent.mkdir()
        stub.write_text("#!/bin/sh\nexit 1\n")
        stub.chmod(0o755)
        self.home.mkdir()
        self.env = {k: v for k, v in os.environ.items()
                    if not k.startswith(("VNX_", "GIT_", "PYTEST_", "CLAUDE")) and k not in ("PROJECT_ROOT", "PYTHONPATH")}
        self.env.update(HOME=str(self.home), PATH=f"{stub.parent}{os.pathsep}{self.env['PATH']}")

    def pin(self, text: str) -> None:
        (self.project / ".vnx-version").write_text(text + "\n", encoding="utf-8")

    def run(self, *argv, cwd=None, **extra: str) -> subprocess.CompletedProcess:
        return subprocess.run([str(a) for a in argv], cwd=cwd or self.project, env={**self.env, **extra},
                              capture_output=True, text=True, timeout=300)

    def render(self) -> subprocess.CompletedProcess:
        return self.run(self.engine / "bin" / "vnx", "regen-settings", "--merge", "--no-backup",
                        VNX_PROJECT_ROOT=str(self.project))


@pytest.fixture
def user(tree, tmp_path):
    made = _User(tmp_path.resolve(), tree)
    yield made
    (tree / "VERSION").write_text(VERSION + "\n", encoding="utf-8")
    (tree / ".vnx-install-mode").unlink(missing_ok=True)


def test_init_then_operator_init_then_config_set_in_a_clone(tree, user, tmp_path):
    clone = tmp_path.resolve() / "clone"  # the project is the clone itself, so it gets its own copy
    shutil.copytree(tree, clone, symlinks=True)
    vnx = clone / "bin" / "vnx"

    first = user.run(sys.executable, "-m", "vnx_cli.main", "init", cwd=clone)
    assert first.returncode == 0, first.stdout + first.stderr
    assert (clone / ".vnx-version").read_text(encoding="utf-8").strip() == VERSION
    operator = user.run(vnx, "init", "--operator", cwd=clone)
    assert operator.returncode == 0, operator.stdout + operator.stderr
    change = user.run(vnx, "config", "set", "VNX_STATE_REBUILD_NICE", "12", "--reason", "try it", cwd=clone)
    assert change.returncode == 0, change.stdout + change.stderr

    hooks = json.loads((clone / ".claude" / "settings.json").read_text(encoding="utf-8"))["hooks"]
    commands = [hook["command"] for groups in hooks.values() for group in groups for hook in group["hooks"]]
    named = {path for command in commands for path in re.findall(re.escape(str(clone)) + r"/[\w./-]+", command)}
    assert any(path.startswith(str(clone / "scripts" / "hooks")) for path in named), commands
    assert [path for path in sorted(named) if not Path(path).exists()] == []


@pytest.mark.parametrize("pin", [VERSION, f"v{VERSION}"])
def test_render_takes_the_checkout_and_says_so_in_one_line(user, pin):
    user.pin(pin)
    result = user.render()
    assert result.returncode == 0, result.stdout + result.stderr
    line = f"[regen-settings] {pin} is not installed, and this checkout is that version: rendering from {user.engine}"
    assert result.stdout.splitlines().count(line) == 1
    assert str(user.engine) in user.settings.read_text(encoding="utf-8")


def _entry(user) -> Path:
    user.versions.mkdir(parents=True)
    return user.versions / f"v{VERSION}"


REFUSED = {
    "another version": lambda u: (u.engine / "VERSION").write_text("0.0.1\n"),
    "no VERSION": lambda u: (u.engine / "VERSION").unlink(),
    "empty VERSION": lambda u: (u.engine / "VERSION").write_text(""),
    "VERSION is not text": lambda u: (u.engine / "VERSION").write_bytes(b"\xff\xfe"),
    "installed release": lambda u: (u.engine / ".vnx-install-mode").write_text("central\n"),
    "unknown install marker": lambda u: (u.engine / ".vnx-install-mode").write_text("?\n"),
    "pin leaves the root": lambda u: _entry(u).symlink_to(u.engine),
    "pin is a dead link": lambda u: _entry(u).symlink_to(u.home / "gone"),
    "pin is a file": lambda u: _entry(u).write_text(""),
    "versions root is a file": lambda u: (u.home / ".vnx-system").mkdir() or u.versions.write_text(""),
    **{f"unreadable pin {text!r}": lambda u, text=text: u.pin(text) for text in ("", f"../{VERSION}", "..")},
}


@pytest.mark.parametrize("case", REFUSED)
def test_every_other_dead_pin_is_refused_with_the_two_ways_on(user, case):
    REFUSED[case](user)
    result = user.render()
    assert result.returncode == 1, result.stdout + result.stderr
    if case.startswith("unreadable pin"):  # no version to install, so one way on
        assert "invalid pin" in result.stderr and "change the pin in that file" in result.stderr
    else:
        assert WAYS_ON + str(user.project / ".vnx-version") in result.stderr
    assert user.settings.read_bytes() == OLD_SETTINGS


@pytest.mark.parametrize("made", ["versions/edge/.git", "engine/no-git"])
def test_a_tree_in_a_versions_root_or_without_git_is_no_checkout(tmp_path, monkeypatch, made):
    engine = (tmp_path.resolve() / made).parent
    (tmp_path / made).mkdir(parents=True)
    (engine / "VERSION").write_text("1.0.0\n", encoding="utf-8")
    (tmp_path / ".vnx-version").write_text("1.0.0\n", encoding="utf-8")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setattr(pinned_engine, "_ENGINE_ROOT", engine)
    with pytest.raises(pinned_engine.PinnedEngineRefused, match="--version v1.0.0"):
        pinned_engine.resolve_engine_for_checkout(tmp_path, engine, allow_checkout=True)


def test_every_other_caller_refuses_the_same_checkout(user):
    assert user.render().returncode == 0  # the same pin and checkout do render
    register_engine(user.home, user.project, "p-alpha")
    lib = user.engine / "scripts" / "lib" / "pinned_engine.py"
    launcher = user.engine / "scripts" / "launchd" / "vnx_pinned_launcher.sh"
    refused = f"pins {VERSION!r}, but nothing under {user.versions} answers it (not installed, or it escapes the versions root)\n"
    for argv in (["bash", launcher, "p-alpha", "scripts/gate_obligation_runner.py"],
                 [sys.executable, lib, "p-alpha", user.engine],
                 [sys.executable, lib, "--checkout", user.project, user.engine]):
        result = user.run(*argv)
        assert (result.returncode, result.stdout) == (pinned_engine.EX_CONFIG, ""), result.stderr
        assert result.stderr.endswith(refused), result.stderr
    asked = user.run(sys.executable, lib, "--allow-checkout", "p-alpha", user.engine)
    assert (asked.returncode, asked.stdout) == (pinned_engine.EX_USAGE, "")
    align = user.run(user.engine / "bin" / "vnx", "align", "check", "--json", "--project-dir", user.project)
    assert align.returncode == 2 and "PinnedEngineRefused" in align.stdout, align.stdout + align.stderr


def test_an_installed_release_wins_over_a_checkout_of_the_same_version(user):
    release = user.versions / f"v{VERSION}"
    (release / "scripts").mkdir(parents=True)
    (release / "scripts" / "vnx_settings_merge.py").write_text("import sys\nprint('ARGV', *sys.argv[1:])\n")
    result = user.render()
    assert result.returncode == 0, result.stdout + result.stderr
    assert f"--vnx-home {release}" in result.stdout
    assert "this checkout is that version" not in result.stdout


def test_operator_init_shows_the_whole_refusal(user):
    (user.engine / "VERSION").write_text("0.0.1\n", encoding="utf-8")
    result = user.run(user.engine / "bin" / "vnx", "init", "--operator", VNX_PROJECT_ROOT=str(user.project))
    assert result.returncode == 1, result.stdout + result.stderr
    assert WAYS_ON + str(user.project / ".vnx-version") in result.stdout
    assert user.settings.read_bytes() == OLD_SETTINGS
