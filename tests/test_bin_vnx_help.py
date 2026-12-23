"""`bin/vnx <command> --help` prints usage and never runs the command (OI-3448, OI-3494, OI-3498).

No test runs a real command. ``bin/vnx`` is copied to ``tmp_path``; each function behind a case, each command
file, python, git and tmux are stubs that leave a marker file. The cases are read from ``bin/vnx``.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest

from test_bin_vnx_command_loader import BIN_VNX, COMMANDS_DIR, _called_cmd_functions, _extract_case_branches

SOURCE = BIN_VNX.read_text(encoding="utf-8")
# These run as shipped, because the test is about their own argument handling; git and python stay stubs.
KEPT = {"cmd_update", "cmd_costs"}
MARK = 'touch "$STUB_MARKERS/{}"'


def _cases(text: str) -> dict[str, str]:
    return {name: branch.body for branch in _extract_case_branches(text)
            for name in branch.patterns if name not in {"*", "help", "-h", "--help"}}


def _dropping(text: str) -> list[str]:
    return sorted(name for name, body in _cases(text).items() if '"$@"' not in body)


def _function_body(name: str) -> str:
    for text in [SOURCE, *(path.read_text(encoding="utf-8") for path in sorted(COMMANDS_DIR.glob("*.sh")))]:
        found = re.search(rf"^{name}\(\) \{{\n(.*?)^\}}", text, re.MULTILINE | re.DOTALL)
        if found:
            return found.group(1)
    raise AssertionError(f"{name} is defined nowhere")


def _parse_their_own_arguments() -> list[str]:
    names = []
    for name, body in _cases(SOURCE).items():
        functions = _called_cmd_functions(body) if '"$@"' in body else set()
        if any(not re.search(r'--help[")|]', code) and '"$@"' not in code for code in map(_function_body, functions)):
            names.append(name)
    return sorted(names)


def _script(path: Path, body: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"#!/bin/bash\n{body}\n", encoding="utf-8")
    path.chmod(0o755)


class Cli:
    def __init__(self, root: Path, text: str = SOURCE):
        self.root, self.markers, self.engine = root, root / "markers", root / "engine"
        for folder in ("markers", "home", "data", "project", "tmp"):
            (root / folder).mkdir(parents=True)
        (root / "data" / "mode.json").write_text('{"mode": "starter"}\n', encoding="utf-8")
        cases = _cases(text)
        functions = set().union(*map(_called_cmd_functions, cases.values())) - KEPT
        stubs = "".join(f"{name}() {{ {MARK.format(name)}; }}\n" for name in sorted(functions))
        assert text.count("\nmain() {\n") == 1
        _script(self.engine / "bin" / "vnx", text.replace("\nmain() {\n", f"\n{stubs}main() {{\n"))
        for name in cases:
            _script(self.engine / "scripts" / "commands" / f"{name}.sh", MARK.format(f"loaded-{name}"))
        python = ('case "$*" in *cli_invocations.py*) exit 0 ;; '
                  f'*check_command_allowed*) {MARK.format("gate")}; exit "$STUB_GATE_RC" ;; esac\n{MARK.format("python")}')
        _script(self.engine / ".venv" / "bin" / "python", python)
        _script(root / "path" / "python3", python)
        _script(root / "path" / "git", f'[ "$1" != clone ] || {MARK.format("git-clone")}\nexit 1')
        _script(root / "path" / "tmux", MARK.format("tmux"))

    def run(self, *args: str, gate_rc: int = 0, stdout: str = "") -> subprocess.CompletedProcess:
        env = {"HOME": str(self.root / "home"), "PATH": f"{self.root / 'path'}:/usr/bin:/bin",
               "TMPDIR": str(self.root / "tmp"), "VNX_DATA_DIR": str(self.root / "data"),
               "VNX_DATA_DIR_EXPLICIT": "1", "VNX_PROJECT_ROOT": str(self.root / "project"),
               "STUB_MARKERS": str(self.markers), "STUB_GATE_RC": str(gate_rc)}
        command = ["/bin/bash", "-c", f'"$0" "$@" {stdout}', str(self.engine / "bin" / "vnx"), *args]
        return subprocess.run(command, cwd=self.root / "project", env=env, stdin=subprocess.DEVNULL,
                              capture_output=True, text=True, timeout=60)

    def ran(self) -> set[str]:
        return {path.name for path in self.markers.iterdir()}

    def _files(self) -> dict[str, bytes | None]:
        return {str(path): path.read_bytes() if path.is_file() else None for path in self.root.rglob("*")}

    def problems(self, name: str, *args: str, code: int, says: str) -> list[str]:
        """What is wrong with a call that may only print: in a mode that refuses it, touching no file."""
        before = self._files()
        done = self.run(name, *args, gate_rc=1)
        found = [] if done.returncode == code else [f"exit {done.returncode}, expected {code}: {done.stderr}"]
        if says not in (done.stdout if code == 0 else done.stderr):
            found.append(f"does not say {says!r}: {done.stdout}{done.stderr}")
        return found + [f"wrote {path}" for path in sorted(set(self._files().items()) ^ set(before.items()))]


@pytest.fixture
def cli(tmp_path):
    return Cli(tmp_path / "cli")


def test_the_stub_is_what_runs(cli):
    assert cli.run("list-projects").returncode == 0
    assert cli.ran() == {"gate", "loaded-list-projects", "cmd_list_projects"}


def test_the_cases_are_read_from_the_file():
    assert {"bootstrap-skills", "bootstrap-hooks", "stop"} <= set(_dropping(SOURCE))
    assert {"update", "start", "pause", "register"} <= set(_parse_their_own_arguments())


@pytest.mark.parametrize("name", _dropping(SOURCE))
def test_a_command_without_arguments(cli, name):
    for args in (["--help"], ["-h"], ["extra", "--help"]):
        assert cli.problems(name, *args, code=0, says=f"Usage: vnx {name}") == []
    for args in (["--no-such-flag"], ["--no-such-flag", "extra"]):
        assert cli.problems(name, *args, code=2, says="--no-such-flag") == []

    assert cli.run(name).returncode == 0
    assert _called_cmd_functions(_cases(SOURCE)[name]) <= cli.ran()


def test_a_new_case_that_drops_its_arguments_is_found(tmp_path):
    text = SOURCE.replace("    help|-h|--help)\n", "    new-thing)\n      cmd_new_thing\n      ;;\n    help|-h|--help)\n")
    copy = Cli(tmp_path / "copy", text)
    assert set(_dropping(text)) - set(_dropping(SOURCE)) == {"new-thing"}
    assert copy.problems("new-thing", "--no-such-flag", code=2, says="--no-such-flag")
    assert copy.problems("new-thing", "--help", code=0, says="Usage: vnx new-thing")
    assert "cmd_new_thing" in copy.ran()


def test_a_function_that_gets_arguments_reads_them():
    deaf = [name for name, body in _cases(SOURCE).items() if '"$@"' in body
            for function in _called_cmd_functions(body) if not re.search(r"\$[@#1]|\$\{[@1]", _function_body(function))]
    assert deaf == []


@pytest.mark.parametrize("name", _parse_their_own_arguments())
def test_help_of_a_function_that_parses_its_own_arguments(cli, name):
    for args in (["--help"], ["-h"], ["value", "--help"]):
        assert cli.problems(name, *args, code=0, says=f"Usage: vnx {name}") == []


def test_costs_help_exits_0(cli):
    done = cli.run("costs", "--help", gate_rc=1)
    assert (done.returncode, cli.ran()) == (0, {"loaded-costs"}) and "vnx costs report" in done.stdout


@pytest.mark.parametrize("name", sorted(set(_cases(SOURCE)) - {"dispatch"}))
def test_help_is_never_refused_by_the_mode_gate(cli, name):
    cli.run(name, "--help", gate_rc=1)
    assert "gate" not in cli.ran()


def test_the_mode_gate_still_refuses_the_command_itself_and_the_door(cli):
    for args in (["smoke"], ["smoke", "--keep", "--help"], ["dispatch", "--help"]):
        assert cli.run(*args, gate_rc=1).returncode == 1
    assert not cli.ran() & {"cmd_smoke", "cmd_dispatch"}


@pytest.mark.parametrize("name", ["stop", "pause"])
def test_a_help_that_cannot_be_printed_does_not_run_the_command(cli, name):
    assert cli.run(name, "--help", stdout=">&-").returncode != 0
    assert cli.ran() == set()


def test_update_help_names_every_option_it_parses(cli):
    options = set(re.findall(r"^\s+(--[a-z]+)[|)]", _function_body("cmd_update"), re.MULTILINE))
    assert {"--pin", "--check", "--latest"} <= options
    assert all(option in cli.run("update", "--help").stdout for option in options)


@pytest.mark.parametrize("args", [
    ["--no-such-flag"], ["-x"], ["/some/path", "--no-such-flag"], ["--pin"], ["--pin="],
    ["--pin", "--no-such-flag"]])
def test_update_refuses_an_unknown_option(cli, args):
    done = cli.run("update", *args)
    assert done.returncode == 2, done.stderr
    assert args[-1].rstrip("=") in done.stderr
    assert "git-clone" not in cli.ran()
    assert not (cli.engine / "version.lock").exists()


@pytest.mark.parametrize("args", [["/some/path"], ["https://example.invalid/repo.git", "main"], ["--latest"], []])
def test_update_with_a_source_still_reaches_the_clone(cli, args):
    cli.run("update", *args)
    assert "git-clone" in cli.ran()


@pytest.mark.parametrize("args", [["--pin", "v1.2.3"], ["--pin=v1.2.3"]])
def test_update_pin_still_writes_the_lock(cli, args):
    assert cli.run("update", *args).returncode == 0
    assert (cli.engine / "version.lock").read_text(encoding="utf-8") == "v1.2.3\n"
