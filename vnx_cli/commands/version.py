#!/usr/bin/env python3
"""vnx version — print VNX version, build info, and resolved paths."""

import os
import platform
import subprocess
import sys
from pathlib import Path

from vnx_cli._reexec import _ROLLING_DIR_RE


def _read_version_file() -> str:
    # Read the version from the RESOLVED engine's VERSION file, not the pip
    # dist-info metadata. The editable finder can map ``vnx_cli`` to a version
    # dir whose name differs from the dist-info (e.g. finder -> versions/edge
    # =1.1.0 while the dist-info is still ...-1.0.0); the metadata then lies.
    # The engine's VERSION file is authoritative for the code that actually
    # loads. Fall back to package metadata only if VERSION is unreadable.
    #
    # OI-892: a ROLLING dir (edge/latest) is reported by its dir NAME instead.
    # Its VERSION file is a git-tracked checkout of main that can lag the
    # released versions, so it would claim a version the rolling code is not
    # pinned to. The dir name is the honest identity.
    try:
        from vnx_cli import _engine
        engine_root = _engine.engine_root()
        if _ROLLING_DIR_RE.match(engine_root.name):
            return engine_root.name
        version_file = engine_root / "VERSION"
        if version_file.is_file():
            v = version_file.read_text(encoding="utf-8").strip()
            if v:
                return v
    except Exception:
        pass
    from vnx_cli import __version__
    return __version__


def _git_commit(repo_dir: Path) -> str:
    try:
        output = subprocess.check_output(
            ["git", "-C", str(repo_dir), "rev-parse", "--short", "HEAD"],
            stderr=subprocess.DEVNULL,
            text=True,
        ).strip()
        return output or "unknown"
    except (subprocess.CalledProcessError, FileNotFoundError):
        return "unknown"


def _engine_commit() -> str:
    """The commit of the running engine: from the build in a package, else from git."""
    from vnx_cli import _engine
    root = _engine.ensure_engine_on_path()
    from engine_commit import packaged_commit  # type: ignore[import]
    from vnx_paths import is_packaged_engine  # type: ignore[import]
    if not is_packaged_engine(root):
        return _git_commit(Path(__file__).resolve().parent.parent.parent)
    try:
        return packaged_commit(root)
    except ValueError:
        return "unknown"


def _resolve_vnx_home() -> str:
    env_val = os.environ.get("VNX_HOME")
    if env_val:
        return env_val

    try:
        # Route through the shared engine bootstrap so the packaged
        # (<site-packages>/vnx_orchestration) and dev-checkout layouts resolve
        # identically (PR-PIP-REPACKAGE). Do not recompute scripts/lib inline.
        from vnx_cli import _engine
        _engine.ensure_engine_on_path()
        from vnx_paths import resolve_paths  # type: ignore[import]
        return resolve_paths().get("VNX_HOME", "unresolved")
    except Exception:
        return "unresolved"


def _read_pin(project_dir: Path) -> str:
    pin_file = project_dir / ".vnx-version"
    if pin_file.is_file():
        pin = pin_file.read_text(encoding="utf-8").strip()
        if pin:
            return f"{pin} (project)"
    return "current"


def vnx_version(args) -> int:
    version = _read_version_file()

    commit = _engine_commit()
    vnx_home = _resolve_vnx_home()

    project_dir = Path(getattr(args, "project_dir", ".")).resolve()
    pin = _read_pin(project_dir)

    py_ver = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
    plat = platform.system().lower()

    print(f"VNX {version}")
    print(f"Commit: {commit}")
    print(f"VNX_HOME: {vnx_home}")
    print(f"Pin: {pin}")
    print(f"Python: {py_ver} {plat}")

    return 0
