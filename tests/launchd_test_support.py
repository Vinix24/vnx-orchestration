"""Shared fixtures for launchd install tests (OI-1942).

Every launchd install is judged by ``scripts/lib/launchd_install_guard.py``: the engine
root must be a central install, the packaged engine or a primary checkout registered in
``~/.vnx/projects.json``. A fake engine under ``tmp_path`` is none of these, so a test
that installs from one declares what it is: a registered checkout (``register_engine``)
or a central install (``make_central_engine``). The guard is never weakened for a test.

``recording_launchctl`` puts a stub first on PATH that logs every verb, and asserts that
``shutil.which("launchctl")`` resolves to it before the caller runs anything.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import stat
import subprocess
from pathlib import Path
from typing import Mapping, Optional, Sequence


PYPROJECT_BODY = '[project]\nrequires-python = ">=3.11,<3.14"\n'


def write_pyproject(root: Path) -> None:
    """Give a fake engine tree the ``requires-python`` the interpreter resolver reads."""
    root.mkdir(parents=True, exist_ok=True)
    (root / "pyproject.toml").write_text(PYPROJECT_BODY, encoding="utf-8")


def register_engine(home: Path, engine: Path, project_id: str) -> Path:
    """Make ``engine`` a registered primary checkout of ``project_id`` under ``home``."""
    write_pyproject(engine)
    (engine / ".vnx-project-id").write_text(project_id + "\n", encoding="utf-8")
    registry_path = home / ".vnx" / "projects.json"
    registry_path.parent.mkdir(parents=True, exist_ok=True)
    registry = {"schema_version": 2, "projects": []}
    if registry_path.is_file():
        registry = json.loads(registry_path.read_text(encoding="utf-8"))
    registry["projects"] = [
        p for p in registry["projects"] if p.get("project_id") != project_id
    ] + [{"project_id": project_id, "path": str(engine)}]
    registry_path.write_text(json.dumps(registry), encoding="utf-8")
    return engine


def make_central_engine(engine: Path, real_scripts: Optional[Path] = None) -> Path:
    """A fake engine that passes the guard as a central install."""
    write_pyproject(engine)
    (engine / ".vnx-install-mode").write_text("central\n", encoding="utf-8")
    if real_scripts is not None and not (engine / "scripts").exists():
        os.symlink(real_scripts, engine / "scripts", target_is_directory=True)
    return engine


def modern_verbs(loaded: Path) -> str:
    """``case`` arms for the verbs of ``reload_plist.sh``; ``loaded`` holds the loaded labels.

    ``STUB_*`` variables in the environment select the failures.
    """
    return (
        '  print-disabled) if [ -n "${STUB_DISABLED+x}" ]; then printf "%b" "$STUB_DISABLED"\n'
        '    else printf "disabled services = {\\n}\\n"; fi\n'
        '    exit "${STUB_DISABLED_RC:-0}" ;;\n'
        f'  bootstrap) [ -z "${{STUB_BOOTSTRAP_RC:-}}" ] || {{ echo "Bootstrap failed: stub" >&2; exit "$STUB_BOOTSTRAP_RC"; }}\n'
        f'    basename "$3" .plist >> "{loaded}" ;;\n'
        f'  bootout) [ -z "${{STUB_BOOTOUT_RC:-}}" ] || exit "$STUB_BOOTOUT_RC"\n'
        f'    grep -qxF "${{2##*/}}" "{loaded}" 2>/dev/null || exit 3\n'
        f'    [ -n "${{STUB_STUCK:-}}" ] || {{ grep -vxF "${{2##*/}}" "{loaded}" > "{loaded}.new"; mv "{loaded}.new" "{loaded}"; }} ;;\n'
        f'  print) grep -qxF "${{2##*/}}" "{loaded}" 2>/dev/null || exit 113\n'
        # a running job by default; STUB_PRINT_OUT replaces it, STUB_PID=changing gives a new pid per read
        '    if [ -n "${STUB_PRINT_OUT+x}" ]; then printf "%b" "$STUB_PRINT_OUT"\n'
        '    else pid=4242; [ "${STUB_PID:-}" != changing ] || pid=$$\n'
        '      printf "\\tstate = running\\n\\tpid = %s\\n" "$pid"; fi\n'
        '    exit "${STUB_PRINT_RC:-0}" ;;\n'
    )


def recording_launchctl(bin_dir: Path, monkeypatch, loaded_labels: Optional[list] = None) -> Path:
    """Put a recording launchctl stub first on PATH; return its call log.

    ``launchctl list`` prints ``loaded_labels`` plus every label the stub was asked to
    load. Asserts the stub is what ``shutil.which`` finds, so a test can never fall
    through to the real binary.
    """
    bin_dir.mkdir(parents=True, exist_ok=True)
    log = bin_dir / "launchctl.log"
    loaded = bin_dir / "launchctl.loaded"
    loaded.write_text("".join(f"{label}\n" for label in (loaded_labels or [])), encoding="utf-8")
    log.write_text("", encoding="utf-8")
    stub = bin_dir / "launchctl"
    stub.write_text(
        "#!/bin/bash\n"
        f'echo "$*" >> "{log}"\n'
        'case "$1" in\n'
        f'{modern_verbs(loaded)}'
        f'  load) basename "${{@: -1}}" .plist >> "{loaded}" ;;\n'
        f'  list) while read -r label; do printf -- "-\\t0\\t%s\\n" "$label"; done < "{loaded}" ;;\n'
        "esac\n"
        "exit 0\n",
        encoding="utf-8",
    )
    stub.chmod(stub.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    # the launchctl backstop (vnx_paths.refuse_real_launchctl_under_test_runner) passes
    # exactly the binary named here; the stub only records, it never touches launchd
    monkeypatch.setenv("VNX_TEST_LAUNCHCTL_SHIM", str(stub))
    assert shutil.which("launchctl") == str(stub), "the recording stub must be the launchctl on PATH"
    return log

def pinned_store(
    home: Path,
    releases: Sequence[str],
    script: Optional[str] = None,
    current: Optional[str] = None,
    scripts: Optional[Mapping[str, str]] = None,
) -> Path:
    """A central store at ``<home>/.vnx-system``: one dir per release, ``current`` link.

    ``script`` (when given) is written to ``<release>/scripts/gate_obligation_runner.py``
    of every release, so a test can tell from the output which tree a start picked.
    ``scripts`` maps further relative paths (``scripts/x.sh``, ``scripts/y.py``) to
    bodies written into every release, for jobs that start a different script.
    Returns the ``versions/`` dir.
    """
    versions = home / ".vnx-system" / "versions"
    contents = dict(scripts or {})
    if script is not None:
        contents["scripts/gate_obligation_runner.py"] = script
    for name in releases:
        release = versions / name
        write_pyproject(release)
        for relative, body in contents.items():
            stub = release / relative
            stub.parent.mkdir(parents=True, exist_ok=True)
            stub.write_text(body, encoding="utf-8")
    if current is not None:
        os.symlink(versions / current, home / ".vnx-system" / "current")
    return versions


def interpreter_version(interpreter: str) -> Optional[str]:
    """``major.minor`` the interpreter reports for ``--version``, None when it does not say.

    Reads the interpreter itself, the way ``vnx_python.sh`` does, so a test can compute
    what the range check must conclude on this host instead of assuming one.
    """
    try:
        proc = subprocess.run([interpreter, "--version"], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return None
    match = re.search(r"(\d+)\.(\d+)", proc.stdout + proc.stderr)
    return f"{match.group(1)}.{match.group(2)}" if match else None
