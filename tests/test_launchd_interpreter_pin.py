"""tests/test_launchd_interpreter_pin.py — a launchd job starts an interpreter inside requires-python (OI-2564).

Runs the REAL ``vnx_pinned_launcher.sh`` and ``vnx_python.sh``. Interpreters are shims in
``tmp_path``; ``launchctl`` is never called. The PATH of every run puts a ``python3`` shim
first that reports 3.15 and cannot import yaml, the interpreter Homebrew relinked on
2026-11-05.
"""
from __future__ import annotations

import importlib
import json
import os
import re
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from launchd_test_support import interpreter_version, pinned_store, register_engine, write_pyproject

REPO = Path(__file__).resolve().parent.parent
LAUNCHD_DIR = REPO / "scripts" / "launchd"
LAUNCHER = LAUNCHD_DIR / "vnx_pinned_launcher.sh"
RESOLVER = LAUNCHD_DIR / "vnx_python.sh"
PINNED_312 = Path("/opt/homebrew/opt/python@3.12/bin/python3.12")
PROJECT = "interp-pin"
SCRIPT = "scripts/gate_obligation_runner.py"


def _shim(path: Path, version: str, body: str = "") -> Path:
    """An executable that answers ``--version`` and otherwise runs ``body``."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "#!/bin/bash\n"
        f'if [ "${{1:-}}" = "--version" ]; then echo "Python {version}"; exit 0; fi\n'
        f"{body}\n",
        encoding="utf-8",
    )
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


def _path_with_bad_python3(tmp_path: Path) -> str:
    bad = tmp_path / "badbin"
    _shim(bad / "python3", "3.15.0", 'echo "No module named yaml" >&2; exit 1')
    return f"{bad}{os.pathsep}{os.environ.get('PATH', '')}"


def _engine(tmp_path: Path, home: Path) -> Path:
    engine = tmp_path / "engine"
    register_engine(home, engine, PROJECT)
    (engine / "scripts").mkdir()
    (engine / SCRIPT).write_text("print('job ran')\n", encoding="utf-8")
    return engine


def _launch(tmp_path: Path, home: Path, engine: Path) -> subprocess.CompletedProcess:
    env = {
        "HOME": str(home),
        "PATH": _path_with_bad_python3(tmp_path),
        "VNX_HOME": str(engine),
    }
    return subprocess.run(
        ["bash", str(LAUNCHER), PROJECT, SCRIPT],
        capture_output=True, text=True, env=env, timeout=60,
    )


def _setup(tmp_path: Path) -> tuple[Path, Path]:
    home = tmp_path / "home"
    home.mkdir()
    return home, _engine(tmp_path, home)


def test_py_job_starts_with_the_venv_of_the_engine_root(tmp_path: Path) -> None:
    home, engine = _setup(tmp_path)
    _shim(engine / ".venv" / "bin" / "python", "3.12.9", 'echo "venv ran $1"')

    result = _launch(tmp_path, home, engine)

    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.strip() == f"venv ran {engine / SCRIPT}"
    assert "No module named yaml" not in result.stderr


@pytest.mark.skipif(not PINNED_312.exists(), reason="the pinned Homebrew 3.12 is not installed on this runner")
def test_without_a_venv_the_pinned_312_is_taken(tmp_path: Path) -> None:
    home, engine = _setup(tmp_path)

    result = _launch(tmp_path, home, engine)

    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.strip() == "job ran"


def test_interpreter_outside_requires_python_is_refused_with_78(tmp_path: Path) -> None:
    home, engine = _setup(tmp_path)
    _shim(engine / ".venv" / "bin" / "python", "3.15.0", 'echo "must not run"')

    result = _launch(tmp_path, home, engine)

    assert result.returncode == 78, result.stdout + result.stderr
    assert result.stdout == ""
    lines = result.stderr.splitlines()
    assert len(lines) == 1, lines
    assert str(engine / ".venv" / "bin" / "python") in lines[0] and "3.15" in lines[0]


@pytest.mark.parametrize("version", ["3.10.9", "3.14.0", "3.15.1"])
def test_resolver_refuses_below_and_above_the_range(tmp_path: Path, version: str) -> None:
    root = tmp_path / "root"
    write_pyproject(root)
    _shim(root / ".venv" / "bin" / "python", version)

    proc = subprocess.run(["bash", str(RESOLVER), str(root)], capture_output=True, text=True, timeout=30)

    assert proc.returncode == 78
    assert proc.stdout == ""
    assert version.rsplit(".", 1)[0] in proc.stderr


def test_resolver_prints_the_venv_python_when_inside_the_range(tmp_path: Path) -> None:
    root = tmp_path / "root"
    write_pyproject(root)
    venv = _shim(root / ".venv" / "bin" / "python", "3.12.9")

    proc = subprocess.run(["bash", str(RESOLVER), str(root)], capture_output=True, text=True, timeout=30)

    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == str(venv)


@pytest.mark.parametrize("pyproject", [None, "[project]\nname = 'x'\n", '[project]\nrequires-python = "~=3.12"\n'])
def test_resolver_refuses_when_requires_python_is_missing_or_not_understood(tmp_path: Path, pyproject) -> None:
    root = tmp_path / "root"
    root.mkdir()
    if pyproject is not None:
        (root / "pyproject.toml").write_text(pyproject, encoding="utf-8")
    _shim(root / ".venv" / "bin" / "python", "3.12.9")

    proc = subprocess.run(["bash", str(RESOLVER), str(root)], capture_output=True, text=True, timeout=30)

    assert proc.returncode == 78
    assert proc.stdout == ""
    assert len(proc.stderr.splitlines()) == 1


def test_resolver_refuses_an_unreadable_version(tmp_path: Path) -> None:
    root = tmp_path / "root"
    write_pyproject(root)
    _shim(root / ".venv" / "bin" / "python", "garbage")

    proc = subprocess.run(["bash", str(RESOLVER), str(root)], capture_output=True, text=True, timeout=30)

    assert proc.returncode == 78
    assert proc.stdout == ""


def test_launcher_runs_its_resolver_on_the_launchers_own_tree_interpreter(tmp_path: Path) -> None:
    """A launcher tree whose only interpreter is out of range refuses before resolving a pin."""
    tree = tmp_path / "tree"
    write_pyproject(tree)
    (tree / "scripts").mkdir()
    os.symlink(LAUNCHD_DIR, tree / "scripts" / "launchd", target_is_directory=True)
    os.symlink(REPO / "scripts" / "lib", tree / "scripts" / "lib", target_is_directory=True)
    _shim(tree / ".venv" / "bin" / "python", "3.15.0")
    home = tmp_path / "home"
    home.mkdir()

    proc = subprocess.run(
        ["bash", str(tree / "scripts" / "launchd" / "vnx_pinned_launcher.sh"), PROJECT, SCRIPT],
        capture_output=True, text=True, timeout=60,
        env={"HOME": str(home), "PATH": _path_with_bad_python3(tmp_path)},
    )

    assert proc.returncode == 78, proc.stdout + proc.stderr
    assert "3.15" in proc.stderr


def test_pinned_store_release_without_a_venv_uses_the_resolver_pick_or_refuses(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    pinned_store(home, ["v1.7.5"], script="print('pinned job')\n", current="v1.7.5")
    register_engine(home, tmp_path / "checkout", PROJECT)
    (tmp_path / "checkout" / ".vnx-version").write_text("1.7.5\n", encoding="utf-8")
    env = {
        "HOME": str(home),
        "PATH": _path_with_bad_python3(tmp_path),
        "VNX_HOME": str(home / ".vnx-system" / "current"),
    }

    proc = subprocess.run(["bash", str(LAUNCHER), PROJECT, SCRIPT], capture_output=True, text=True, env=env, timeout=60)

    sys.path.insert(0, str(REPO / "scripts" / "lib"))
    path_parity = importlib.import_module("path_parity")
    # the launcher resolves again on the pinned release with its PATH plus ~/.local/bin
    search = f"{env['PATH']}{os.pathsep}{home}/.local/bin"
    pick = path_parity.launchd_engine_interpreter(home / ".vnx-system" / "versions" / "v1.7.5", search_path=search)
    version = interpreter_version(pick) if pick else None
    requires = path_parity.parse_requires_python(home / ".vnx-system" / "versions" / "v1.7.5" / "pyproject.toml")
    if version and path_parity.version_in_range(version, requires) is True:
        assert proc.returncode == 0, (pick, proc.stdout + proc.stderr)
        assert proc.stdout.strip() == "pinned job"
    else:
        assert proc.returncode == 78, (pick, proc.stdout + proc.stderr)
        assert len(proc.stderr.strip().splitlines()) == 1, proc.stderr
        assert (Path(pick).name if pick else "python3") in proc.stderr, (pick, proc.stderr)


def test_no_template_starts_a_bare_python3() -> None:
    offenders = [
        p.name for p in sorted(LAUNCHD_DIR.glob("*.plist")) if "exec python3" in p.read_text(encoding="utf-8")
    ]
    assert offenders == []


@pytest.mark.parametrize(
    "template",
    ["com.vnx.fleet-role-drift", "com.vnx.fleet-pin-audit", "com.vnx.subsystem-probe"],
)
def test_direct_templates_resolve_their_interpreter_through_vnx_python(template: str) -> None:
    text = (LAUNCHD_DIR / f"{template}.plist").read_text(encoding="utf-8")
    assert "scripts/launchd/vnx_python.sh ${VNX_HOME}" in text
    assert 'exec "$PY"' in text


def _probe_job(engine: Path) -> str:
    (engine / "scripts" / "probe.sh").write_text('echo "VNX_PYTHON=$VNX_PYTHON"\n', encoding="utf-8")
    return "scripts/probe.sh"


def _launch_job(tmp_path: Path, home: Path, engine: Path, script: str, **extra: str):
    env = {"HOME": str(home), "PATH": _path_with_bad_python3(tmp_path), "VNX_HOME": str(engine), **extra}
    return subprocess.run(
        ["bash", str(LAUNCHER), PROJECT, script], capture_output=True, text=True, env=env, timeout=120,
    )


def test_sh_job_sees_the_venv_of_the_engine_root_over_an_inherited_value(tmp_path: Path) -> None:
    home, engine = _setup(tmp_path)
    venv = _shim(engine / ".venv" / "bin" / "python", "3.12.9")

    result = _launch_job(tmp_path, home, engine, _probe_job(engine), VNX_PYTHON="/inherited/python")

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == f"VNX_PYTHON={venv}"


def test_sh_job_without_a_venv_sees_the_resolver_pick(tmp_path: Path) -> None:
    home, engine = _setup(tmp_path)
    script = _probe_job(engine)
    # the launcher resolves with its PATH plus ~/.local/bin
    env = {"HOME": str(home), "PATH": f"{_path_with_bad_python3(tmp_path)}{os.pathsep}{home}/.local/bin"}
    pick = subprocess.run(["bash", str(RESOLVER), str(engine)], capture_output=True, text=True, env=env, timeout=30)

    result = _launch_job(tmp_path, home, engine, script, VNX_PYTHON="/inherited/python")

    assert result.returncode == pick.returncode, (pick.stderr, result.stderr)
    assert result.stdout.strip() == (f"VNX_PYTHON={pick.stdout.strip()}" if pick.returncode == 0 else "")


def test_sh_job_is_refused_with_78_when_the_interpreter_is_outside_the_range(tmp_path: Path) -> None:
    home, engine = _setup(tmp_path)
    _shim(engine / ".venv" / "bin" / "python", "3.15.0")

    result = _launch_job(tmp_path, home, engine, _probe_job(engine))

    assert result.returncode == 78, result.stdout + result.stderr
    assert result.stdout == ""
    assert len(result.stderr.splitlines()) == 1, result.stderr


REPORT = """---
dispatch_id: dlv-cycle-0001
model: sonnet
provider: claude
status: done
terminal: T1
---
**Dispatch-ID**: dlv-cycle-0001
**Model**: sonnet
**Provider**: claude

## Summary
Delivered.

## Changes
- scripts/x.py

## Verification
pytest: 1 passed.

## Open Items
None
"""


def _cycle_world(tmp_path: Path, venv_version: str, launcher: bool = True):
    """An engine whose *.sh job runs one cycle of the real processor on a test store."""
    home, engine = _setup(tmp_path)
    data = tmp_path / "data"
    reports = data / "unified_reports"
    for path in (data / "state", reports):
        path.mkdir(parents=True, exist_ok=True)
    report = reports / "20261231-000000-T1-cycle.md"
    report.write_text(REPORT, encoding="utf-8")
    venv_log = tmp_path / "venv.log"
    _shim(engine / ".venv" / "bin" / "python", venv_version, f'echo "$1" >> "{venv_log}"\nexec "{sys.executable}" "$@"')
    (engine / "scripts" / "cycle.sh").write_text(
        f'export _RP_LIB_MODE=1\nsource "{REPO}/scripts/receipt_processor.sh"\n'
        'process_pending_reports\nrc=$?\nwait\nexit $rc\n',  # the brief runs in the background
        encoding="utf-8",
    )
    bare_log = tmp_path / "bare.log"
    bare = _shim(tmp_path / "recbin" / "python3", "3.12.9", f'echo "$*" >> "{bare_log}"; exit 1')
    env = {
        "HOME": str(home),
        "PATH": f"{bare.parent}{os.pathsep}{os.environ.get('PATH', '')}",
        "VNX_HOME": str(engine),
        "VNX_DATA_DIR": str(data),
        "VNX_DATA_DIR_EXPLICIT": "1",
        "VNX_STATE_DIR": str(data / "state"),
    }
    if not launcher:  # the processor picks for itself; a bare Linux has no pinned 3.12
        env["VNX_HOOK_PINNED_PYTHON"] = sys.executable
    command = ["bash", str(LAUNCHER), PROJECT, "scripts/cycle.sh"] if launcher else ["bash", "scripts/cycle.sh"]
    result = subprocess.run(command, capture_output=True, text=True, env=env, cwd=engine, timeout=150)
    return result, report, data / "state" / "t0_receipts.ndjson", bare_log, venv_log


def test_a_processor_cycle_delivers_the_receipt_without_bare_python3(tmp_path: Path) -> None:
    result, report, ledger, bare_log, venv_log = _cycle_world(tmp_path, "3.12.9")

    assert result.returncode == 0, result.stdout + result.stderr
    assert ledger.is_file(), result.stdout + result.stderr
    lines = [json.loads(line) for line in ledger.read_text(encoding="utf-8").splitlines() if line]
    assert any(line.get("dispatch_id") == "dlv-cycle-0001" for line in lines), result.stderr
    assert not bare_log.exists(), bare_log.read_text()
    picked = venv_log.read_text(encoding="utf-8")
    assert "append_receipt.py" in picked
    assert "canonical_state_views.py" in picked  # a call of the background brief


def test_without_the_launcher_the_brief_runs_on_the_processors_pick(tmp_path: Path) -> None:
    result, _report, ledger, bare_log, _venv_log = _cycle_world(tmp_path, "3.12.9", launcher=False)

    assert result.returncode == 0, result.stdout + result.stderr
    assert ledger.is_file(), result.stdout + result.stderr
    assert not bare_log.exists(), bare_log.read_text()
    assert (ledger.parent / "t0_brief.json").is_file()  # the background brief ran


def test_a_refused_interpreter_leaves_the_report_and_the_ledger_untouched(tmp_path: Path) -> None:
    result, report, ledger, bare_log, venv_log = _cycle_world(tmp_path, "3.15.0")

    assert result.returncode == 78, result.stdout + result.stderr
    assert report.read_text(encoding="utf-8") == REPORT
    assert not ledger.exists()
    assert not venv_log.exists()


def test_the_supervisor_passes_vnx_python_to_the_processor(tmp_path: Path) -> None:
    scripts = tmp_path / "scripts"
    (scripts / "lib").mkdir(parents=True)
    for entry in (REPO / "scripts" / "lib").iterdir():
        (scripts / "lib" / entry.name).symlink_to(entry)
    for name in ("singleton_enforcer.sh", "receipt_processor_supervisor.sh"):
        (scripts / name).write_text((REPO / "scripts" / name).read_text(encoding="utf-8"), encoding="utf-8")
    seen = tmp_path / "seen"
    for folder in (scripts, scripts / "lib"):
        (folder / "receipt_processor.sh").write_text(f'echo "$VNX_PYTHON" > "{seen}"\n', encoding="utf-8")
    env = {"HOME": str(tmp_path), "PATH": os.environ.get("PATH", ""), "VNX_PYTHON": "/picked/python"}
    for key in ("DATA", "STATE", "DISPATCH", "LOGS", "PIDS", "LOCKS", "REPORTS", "DB"):
        env[f"VNX_{key}_DIR"] = str(tmp_path / key.lower())

    proc = subprocess.run(
        ["bash", str(scripts / "receipt_processor_supervisor.sh"), "--once"],
        capture_output=True, text=True, env=env, cwd=tmp_path, timeout=60,
    )

    assert proc.returncode == 0, proc.stderr
    assert seen.read_text(encoding="utf-8").strip() == "/picked/python"


# python3 in command position, handed on with something to run, or looked up with `command -v`
_BARE_PYTHON3 = re.compile(
    r"(?:^|[;&|({]|\b(?:if|then|do|else|exec|command)\s|!\s)\s*(?:[A-Z_]+=\S*\s+)*python3(?=\s|$)"
    r"|\bcommand\s+-v\s+python3(?![\w./-])"
    r"|(?:^|[\s;&|({])(?:/usr/bin/)?python3\s+(?=[-\"'$/]|\S+\.py\b)"
)


def bare_python3_calls(text: str) -> list[str]:
    return [
        line.strip() for line in text.splitlines()
        if not line.lstrip().startswith("#") and _BARE_PYTHON3.search(line)
    ]


def test_the_search_finds_a_bare_call_and_leaves_the_rest() -> None:
    calls = [
        'python3 x.py', 'out=$(python3 -c "1")', 'echo y | python3 -', 'if ! python3 x.py; then',
        'command -v python3 >/dev/null', 'p="$(command -v python3)"', 'run_phase "a" python3 "$X"',
        'nohup python3 x.py', '/usr/bin/env python3 "$X"', '/usr/bin/python3 -m x',
    ]
    left = ['# python3 x.py', 'command -v python3.12', 'log "helper python3 exited"', '"${VNX_PYTHON:-python3}" x.py', '"$VNX_PYTHON" x.py', 'log "needs python3 on PATH"', '[ "$PY" = python3 ]; then']

    assert bare_python3_calls("\n".join(calls + left)) == calls


def test_the_receipt_processor_files_hold_no_bare_python3() -> None:
    scripts = REPO / "scripts"
    files = [scripts / "receipt_processor.sh", scripts / "receipt_processor_supervisor.sh"]
    files += sorted((scripts / "lib" / "receipt_processor").glob("*.sh"))
    files += [scripts / "generate_t0_brief.sh", scripts / "lib" / "process_lifecycle.sh"]

    found = {f.name: bare_python3_calls(f.read_text(encoding="utf-8")) for f in files}

    assert {name: calls for name, calls in found.items() if calls} == {}
