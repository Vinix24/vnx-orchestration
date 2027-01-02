"""`vnx start` types one short line; the launch itself stands in a file of the runtime folder.

These tests run the real ``cmd_start`` with a stand-in ``tmux`` that writes down its calls, and then
the typed line in a real shell.
"""
from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
START = """set -euo pipefail
source "$RIG_START"
log() { :; }; err() { printf 'ERROR: %s\\n' "$*" >&2; }; sleep() { :; }
_vnx_codex_t0_gate() { :; }; _vnx_maybe_start_receipt_processor() { :; }
vnx_kill_all_orchestration() { echo '["KILLED"]' >> "$RIG_LOG"; }
_resolve_node_path() { printf '%s\\n' "$RIG_NODE"; }
cmd_start
"""
TMUX = """import json, os, sys
args = sys.argv[1:]
with open(os.environ["RIG_LOG"], "a") as log:
    log.write(json.dumps(args) + "\\n")
if args[0] == "has-session":
    sys.exit(0 if os.environ["RIG_SITE"] == "repair" else 1)
if args[0] == "send-keys" and os.environ.get("RIG_SEND_FAILS"):
    sys.exit(1)
if args[0] == "new-session":
    print("%1")
if args[0] == "list-panes":
    print("999999" if args[-1] == "#{pane_pid}" else "main %1")
"""
HARNESS = """import json, os, sys
with open(os.environ["RIG_OUT"], "w") as out:
    json.dump({"name": os.path.basename(sys.argv[0]), "args": sys.argv[1:], "cwd": os.getcwd(), "env": dict(os.environ)}, out)
"""
WEIRD = "it's a $HOME \"and\" `touch hit` $(touch hit)"
# CI runs Linux without zsh, where a skip is refused; on a Mac both shells run.
SHELLS = [["bash", "--norc", "--noprofile", "-s"]] + ([["zsh", "-f", "-s"]] if shutil.which("zsh") else [])


class Rig:
    def __init__(self, tmp_path: Path, name: str = "project"):
        self.tmp, self.project = tmp_path, tmp_path / name
        self.data, self.t0 = self.project / ".vnx-data", self.project / ".claude" / "terminals" / "T0"
        self.home, self.log, self.out = tmp_path / f"engine {name[:40]}", tmp_path / "tmux.log", tmp_path / "out.json"
        self.node = f"/node {name[:40]}"
        self.project.mkdir()
        self.home.symlink_to(REPO, target_is_directory=True)
        (tmp_path / ".zshrc").write_text(":\n")
        fake = tmp_path / "fake"
        fake.mkdir()
        for command, body in {"tmux": TMUX, "claude": HARNESS, "codex": HARNESS, "gemini": HARNESS}.items():
            (fake / command).write_text(f"#!{sys.executable}\n{body}")
        (fake / "pgrep").write_text("#!/bin/sh\nexit 1\n")
        (fake / "pkill").write_text("#!/bin/sh\necho '[\"KILLED\"]' >> \"$RIG_LOG\"\n")
        subprocess.run(["chmod", "-R", "755", str(fake)], check=True)
        self.env = {"PATH": f"{fake}:{os.environ['PATH']}", "HOME": str(tmp_path), "RIG_LOG": str(self.log),
                    "RIG_OUT": str(self.out)}

    def start(self, site: str = "new", **env) -> subprocess.CompletedProcess:
        self.log.write_text("")
        return subprocess.run(
            ["bash", "-c", START], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60,
            env={**self.env, "RIG_START": str(REPO / "scripts/commands/start.sh"), "RIG_SITE": site,
                 "RIG_NODE": self.node, "PROJECT_ROOT": str(self.project), "VNX_HOME": str(self.home),
                 "VNX_DATA_DIR": str(self.data), "VNX_SKILLS_DIR": str(self.project / "skills"),
                 "VNX_INTELLIGENCE_DIR": str(self.tmp / "intelligence"), **env})

    def sent(self) -> list:
        calls = [json.loads(line) for line in self.log.read_text().splitlines()]
        return [call[1:] for call in calls if call[0] == "send-keys"]

    def typed(self, site: str = "new", **env) -> str:
        proc = self.start(site, **env)
        assert proc.returncode == 0, proc.stderr
        return next(arg for call in self.sent() for arg in call if arg.startswith("source "))

    def launch_files(self) -> list:
        return sorted(self.data.glob("*t0-launch*"))


@pytest.mark.parametrize("site", ["new", "repair"])
def test_a_project_path_of_255_characters_gives_a_short_line(tmp_path, site):
    # One long folder name is the worst case: the session name has that length too.
    rig = Rig(tmp_path, "p" * (255 - len(str(tmp_path)) - 1))
    assert len(str(rig.project)) == 255
    assert len(rig.typed(site)) <= 400  # far below the 1024 of macOS, with room for a longer runtime path


def test_both_sites_type_the_same_line_and_enter_on_its_own(tmp_path):
    rig = Rig(tmp_path)
    line = rig.typed("new")
    for site in ("new", "repair"):
        assert rig.typed(site) == line
        assert rig.sent() == [["-t", "%1", "-l", "--", line], ["-t", "%1", "Enter"]]


@pytest.mark.parametrize("shell", SHELLS, ids=lambda argv: argv[0])
@pytest.mark.parametrize("provider,skip,args", [
    ("claude_code", "1", ["--model", "default", "--settings", None, "--dangerously-skip-permissions"]),
    ("codex_cli", "1", ["-m", "mo'del $HOME", "--full-auto"]),
    ("gemini_cli", "0", ["--yolo", "-m", "gemini-2.5-pro", "--include-directories", "PROJECT"])])
def test_a_path_with_shell_characters_is_text_in_a_real_shell(tmp_path, shell, provider, skip, args):
    rig = Rig(tmp_path, WEIRD)
    line = rig.typed(VNX_T0_PROVIDER=provider, VNX_T0_SKIP_PERMISSIONS=skip, VNX_CODEX_MODEL="mo'del $HOME")
    proc = subprocess.run(shell, input=f"{line}\necho still open\n", cwd=tmp_path, capture_output=True, text=True,
                          timeout=60, env={**rig.env, "VNX_STATE_DIR": "/stale", "VNX_HOME": "/stale"})
    assert proc.stdout.endswith("still open\n"), proc.stderr  # the shell outlives the T0
    got = json.loads(rig.out.read_text())
    if None in args:  # the answer of t0_settings.sh, one argument
        assert json.loads(got["args"].pop(3))["autoCompactWindow"] > 0
        args = [arg for arg in args if arg]
    assert got["name"] == provider.split("_")[0]
    assert got["args"] == [str(rig.project) if arg == "PROJECT" else arg for arg in args]
    assert os.path.realpath(got["cwd"]) == os.path.realpath(rig.t0)
    want = {"PROJECT_ROOT": rig.project, "CLAUDE_PROJECT_DIR": rig.project, "VNX_HOME": rig.home,
            "VNX_DATA_DIR": rig.data, "VNX_SKILLS_DIR": rig.project / "skills", "CLAUDE_ROLE": "orchestrator"}
    assert {key: got["env"].get(key) for key in want} == {key: str(value) for key, value in want.items()}
    assert got["env"]["PATH"].startswith(f"{rig.home}/bin:{rig.node}:") and "VNX_STATE_DIR" not in got["env"]
    assert not list(tmp_path.rglob("hit"))


def test_the_launch_file_is_private_one_per_session_and_replaced_whole(tmp_path):
    rig = Rig(tmp_path)
    rig.typed()
    (launch,) = rig.launch_files()  # and no temporary file next to it
    assert stat.S_IMODE(launch.stat().st_mode) == 0o600
    before, _ = launch.stat().st_ino, rig.typed("repair")
    assert rig.launch_files() == [launch] and launch.stat().st_ino != before  # a rename, not a rewrite
    other = tmp_path / "other"  # a second worktree on the same runtime folder is another session
    other.mkdir()
    rig.typed(PROJECT_ROOT=str(other))
    assert len(rig.launch_files()) == 2


@pytest.mark.parametrize("damage", ["data is a file", "read-only", "read-only, used before", "folder at the file",
                                    "newline in the path", "path too long to type"])
def test_a_launch_that_cannot_be_written_refuses_before_anything_is_killed(tmp_path, damage):
    rig = Rig(tmp_path)
    env = {}
    if damage == "data is a file":
        rig.data.write_text("")
    elif damage == "folder at the file":
        rig.typed()
        (launch,) = rig.launch_files()
        launch.unlink()
        launch.mkdir()
    elif damage.startswith("read-only"):
        (rig.data / "startup_presets" if "used" in damage else rig.data).mkdir(parents=True)
        rig.data.chmod(0o500)
    else:  # 1000 bytes is the limit of the script, below the 1024 of the terminal
        env["VNX_DATA_DIR"] = str(tmp_path / "a\nb") if "newline" in damage else f"{tmp_path}{'/d' * 490}"
    try:
        proc = rig.start("repair", **env)
    finally:
        if rig.data.is_dir():
            rig.data.chmod(0o700)
    assert proc.returncode == 1
    assert proc.stderr.startswith("ERROR: vnx start refused: ") and proc.stderr.count("\n") == 1
    assert rig.log.read_text() == ""  # no kill, and not even a question to tmux


@pytest.mark.parametrize("site", ["new", "repair"])
def test_a_line_that_cannot_be_typed_is_a_failed_start_without_enter(tmp_path, site):
    rig = Rig(tmp_path)
    proc = rig.start(site, RIG_SEND_FAILS="1")
    assert proc.returncode == 1 and "no T0 started" in proc.stderr
    assert len(rig.sent()) == 1 and "Enter" not in rig.sent()[0]
