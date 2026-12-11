#!/usr/bin/env python3
"""VNX data-dir / project_id consistency guard (ADR-028 Phase-0).

Two phases, "paths first, then policy" (ADR-093; config-een-oppervlak V3.2, V6.2).
Phase 1 (:func:`check_data_dir_project_id_guard`) runs inside path resolution: it
warns when the resolved VNX_DATA_DIR does not belong to the project identified by
``.vnx-project-id`` / ``VNX_PROJECT_ID`` and records the finding, but never aborts,
because the project row of ``VNX_ENFORCEMENT_PROFILE`` has not been read yet.
Phase 2 (:func:`enforce_recorded`) runs once the profile is known
(``config_runtime.autowire``) and aborts on a recorded finding when it is
``enforced``. This module never imports ``config_runtime``: the profile comes in
as an argument, so path resolution cannot loop back into config.
"""
from __future__ import annotations

import os
import warnings
from pathlib import Path
from typing import NamedTuple, Optional

from project_root import resolve_central_data_dir, resolve_project_id
from project_root import resolve_data_dir as _resolve_repo_local_data_dir
from vnx_ids import PROJECT_ID_RE


class VNXDataDirMismatchWarning(UserWarning):
    """Emitted when the resolved data-dir does not match the resolved project_id."""


class Finding(NamedTuple):
    """A recorded mismatch: the resolved data dir, the central dir it should be under, the id."""
    data_dir: Path
    expected: Path
    project_id: str
    message: str


_recorded: Optional[Finding] = None


def recorded() -> Optional[Finding]:
    """The last mismatch phase 1 recorded in this process, or None."""
    return _recorded


def clear_recorded() -> None:
    """Forget the recorded finding (a test resets the process state with this)."""
    global _recorded
    _recorded = None


def enforce_recorded(profile_enforced: bool) -> None:
    """Phase 2: raise ``RuntimeError`` when the profile is enforced and a finding is recorded."""
    if profile_enforced and _recorded is not None:
        raise RuntimeError(_recorded.message)


def _storeless_profile() -> str:
    """``VNX_ENFORCEMENT_PROFILE`` without a store, as ``value from source``, for the warning only."""
    try:
        import enforcement_profile
        value, source = enforcement_profile.enforced_storeless()
    except Exception as exc:  # vnx-silent-except: phase 1 must never abort; the cause is named in the warning
        return f"unreadable ({type(exc).__name__}: {exc})"
    return f"{value!r} from {source}"


def _expected_central_dir(project_id: str) -> Path:
    return resolve_central_data_dir(project_id).resolve()


def _is_under_central_dir(resolved: Path, expected: Path) -> bool:
    if resolved == expected:
        return True
    expected_prefix = str(expected) + os.sep
    return str(resolved).startswith(expected_prefix)


def check_data_dir_project_id_guard(
    data_dir: str | Path,
    project_id: Optional[str] = None,
) -> None:
    """Phase 1: check that ``data_dir`` belongs to ``project_id``'s central data directory.

    On mismatch it records the finding (see :func:`recorded`) and emits a
    ``VNXDataDirMismatchWarning``. It never raises: whether the process aborts is
    decided by :func:`enforce_recorded` once ``VNX_ENFORCEMENT_PROFILE`` is read
    with the project row (``shadow`` warns only, ``enforced`` aborts).

    If ``project_id`` is not supplied it is resolved from the environment / marker
    file via ``project_root.resolve_project_id()``.  A missing or invalid
    project_id is treated as "cannot verify" and the guard skips silently rather
    than fabricating a false mismatch.

    Args:
        data_dir: The resolved VNX_DATA_DIR to check.
        project_id: Optional explicit project_id.  When omitted the ambient
                    project_id is resolved.
    """
    global _recorded
    resolved = Path(data_dir).expanduser().resolve()

    pid = project_id
    if pid is None:
        try:
            pid = resolve_project_id()
        except RuntimeError:
            return
    pid = pid.strip()
    if not pid or not PROJECT_ID_RE.match(pid):
        return

    expected = _expected_central_dir(pid)
    if _is_under_central_dir(resolved, expected):
        return

    msg = (
        f"VNX data-dir mismatch: resolved data-dir {resolved} does not belong to "
        f"project {pid!r} (expected central dir {expected}). "
        "Running with the wrong data directory can write receipts/state into "
        "another project's store or a stray repo-local tree. "
        "Fix: ensure VNX_PROJECT_ID matches the intended project, add a "
        ".vnx-project-id marker in the project root, or stop pinning a "
        "repo-local VNX_DATA_DIR / VNX_STATE_DIR. "
        "VNX_ENFORCEMENT_PROFILE=enforced aborts on this condition once the "
        "config store is read; shadow only warns."
    )
    _recorded = Finding(resolved, expected, pid, msg)
    warnings.warn(VNXDataDirMismatchWarning(
        f"{msg} Storeless VNX_ENFORCEMENT_PROFILE: {_storeless_profile()}."), stacklevel=2)


def _candidate_report_stores(data_dir: "str | Path") -> "list[Path]":
    """Return the OTHER known VNX data-dir candidates besides *data_dir* itself.

    Two resolvers exist fleet-wide for "the" data dir and can legitimately
    disagree (OI-1635): ``project_root.resolve_data_dir()`` (repo-local
    ``<project_root>/.vnx-data`` by default) and the central
    ``~/.vnx-data/<project_id>`` store (``resolve_central_data_dir`` /
    ``vnx_paths.resolve_paths()``). This returns whichever of those two do NOT
    match the resolved *data_dir*, so a caller can check both for a stray report.

    Best-effort and never raises: an unresolvable project_id/project_root drops
    that candidate silently — this is an advisory signal, not a path resolver
    that anything depends on for correctness.
    """
    resolved = Path(data_dir).expanduser().resolve()
    candidates: "list[Path]" = []

    try:
        local = _resolve_repo_local_data_dir().resolve()
        if local != resolved:
            candidates.append(local)
    except Exception:  # vnx-silent-except: advisory-only, never raise past this
        pass

    try:
        central = resolve_central_data_dir(resolve_project_id()).resolve()
        if central != resolved and central not in candidates:
            candidates.append(central)
    except Exception:  # vnx-silent-except: advisory-only, never raise past this
        pass

    return candidates


def check_report_store_split_brain(
    dispatch_id: str, data_dir: "str | Path"
) -> "Optional[Path]":
    """Detect a unified report for *dispatch_id* sitting in a DIFFERENT known
    store than *data_dir* (OI-1635).

    Returns the path of the orphaned report when one is found in another known
    store's ``unified_reports/`` directory, else ``None``. Callers should treat
    a hit as advisory-but-loud: it means the worker's real output likely landed
    somewhere the governance layer never reads from, and whatever is about to
    be written to *data_dir* is at risk of being a narrative stand-in for real
    work sitting elsewhere, unlinked from the audit trail.

    Best-effort — resolution errors are swallowed (never raises); this must
    never block or fail a report-emit call site.
    """
    resolved = Path(data_dir).expanduser().resolve()
    for candidate in _candidate_report_stores(resolved):
        try:
            alt_report = candidate / "unified_reports" / f"{dispatch_id}.md"
            if alt_report.is_file():
                return alt_report
        except OSError:  # vnx-silent-except: advisory-only, never raise past this
            continue
    return None
