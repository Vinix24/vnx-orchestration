#!/usr/bin/env python3
"""pinned_engine.py: run a project on its pinned engine (fleet PR-3, PR-5).

A launchd job bakes its engine root (``VNX_HOME``) in at install time, so before this
module a job kept running whatever tree ``reload_plist.sh`` was run from, whatever the
project's ``.vnx-version`` said. :func:`resolve_engine` answers what a start needs: which
tree may this job use for ``project_id``? The checkout comes from the operator registry
through :func:`launchd_project_root.resolve_project_root`, and the pin is read by
``vnx_cli._reexec``, so neither the registry nor the pin rules get a second copy.

``vnx regen-settings`` holds a checkout (``PROJECT_ROOT``), not a registered project id,
and must still render from the project's pin. :func:`resolve_engine_for_checkout` answers
that: the same pin rules, read from the given checkout. :func:`resolve_engine` resolves
the checkout and delegates to it, so the rules exist once.

No pin -> the declared home (unchanged dev-checkout behaviour). A pin that resolves under
the declared store's ``versions/`` -> that tree. A pin that does not resolve (not
installed, unreadable, malformed, escaping) raises :class:`PinnedEngineRefused`; the CLI
exits 78 (EX_CONFIG) with ONE stderr line naming project (or checkout), pin and the
directory searched. Never a silent fallback.

``--require-pin`` (``require_pin=`` on :func:`resolve_engine`) drops "no pin -> the
declared home": such a project starts only when its job says so itself, with
``VNX_ENGINE_MODE`` exactly ``declared`` and ``VNX_ENGINE_PATH`` an absolute path to a
directory (holding ``relative_script`` when one is asked for). Anything else exits 78. A pin
always wins: with one present, dead or malformed included, the two variables are not read.
Without the flag they are never read. Only ``vnx_pinned_launcher.sh`` passes the flag, and
only behind the frozen launchd stub (``VNX_VIA_STUB=1``), which no job calls yet. It is a usage error with ``--checkout``: ``vnx
regen-settings`` renders checkouts without a pin on purpose.

``--allow-checkout`` (``allow_checkout=`` on :func:`resolve_engine_for_checkout`) is for the
render of the settings only: ``vnx init`` in a clone pins the version of that clone. When no
entry of the versions root has the name of the pin, and the running engine is a git checkout
whose own ``VERSION`` is that version, it is the pinned engine. Any other dead pin is refused
with the two ways on. Never a default, and a usage error in project mode: a background job
must not follow a checkout that changes under it.

Every start and every render resolves again: a run in progress is never switched -- it
finishes on the tree it started from -- and only the NEXT start picks up a changed pin.
Resolving at run time is the point: a forgotten reload would otherwise run an old tree
silently.

CLI::

    python3 pinned_engine.py [--source] [--with-checkout] [--require-pin] <project_id> <declared_home> [relative_script]
    python3 pinned_engine.py [--source] [--allow-checkout] --checkout <checkout> <declared_home> [relative_script]

prints the engine root, or exits 78 with one line. ``--with-checkout`` adds a
``checkout=<path>`` line (project mode only), so a launcher learns the project checkout
from the same resolution that picked the engine. ``--source`` adds a ``pin=`` stdout line
``pin=<pin>`` when a pin decided the tree (and nothing when it did not), so a caller can
say WHY it renders from there without re-reading the pin itself. An ``engine=checkout`` line
follows when the running checkout answered the pin. ``relative_script`` is
the caller's check on the chosen tree: a pin older than the script is refused naming pin
and missing path, never patched from another tree.
"""

from __future__ import annotations

import os
import sys
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Iterator, Optional

_LIB_DIR = Path(__file__).resolve().parent
if str(_LIB_DIR) not in sys.path:
    sys.path.insert(0, str(_LIB_DIR))

# The engine root carries ``scripts/`` and, in a dev checkout, ``vnx_cli/``; a packaged
# install ships the engine trees under ``vnx_orchestration/`` next to ``vnx_cli/``, one
# level higher. Same bootstrap as scripts/lib/pin_drift.py; the file check keeps an
# unrelated ``vnx_cli`` off ``sys.path``.
_ENGINE_ROOT = Path(__file__).resolve().parent.parents[1]
for _root in (_ENGINE_ROOT, _ENGINE_ROOT.parent):
    if (_root / "vnx_cli" / "_reexec.py").is_file():
        if str(_root) not in sys.path:
            sys.path.insert(0, str(_root))
        break

import vnx_cli._reexec as _reexec

from launchd_project_root import ProjectRootRefused, resolve_project_root

EX_CONFIG = 78
EX_USAGE = 64

SOURCE_PIN = "pin"
SOURCE_DECLARED = "declared"
SOURCE_CHECKOUT = "checkout"  # the running checkout is the pinned version; only on request


class PinnedEngineRefused(Exception):
    """This start must be refused; ``str(exc)`` is the single stderr line."""


@dataclass(frozen=True)
class EngineChoice:
    """The tree a start may use, and where that choice came from."""

    engine_root: Path
    source: str  # SOURCE_PIN | SOURCE_DECLARED | SOURCE_CHECKOUT
    pin: Optional[str] = None
    checkout: Optional[Path] = None  # the project checkout; set by resolve_engine only


@contextmanager
def _quiet_pin_reader() -> Iterator[None]:
    """Silence ``vnx_cli._reexec``'s warnings while a pin is read.

    ``_read_pin``/``_resolve_pinned_dir`` are written for the CLI's FAIL-OPEN startup
    path: they warn ("running current version") and carry on. Here the same condition is
    fail-CLOSED, so their warning would contradict the refusal and break the one-line
    stderr contract. Only the warning hook is swapped; the pin rules stay in ``_reexec``.
    """
    original = _reexec._warn
    _reexec._warn = lambda message: None
    try:
        yield
    finally:
        _reexec._warn = original


def _checkout_label(checkout) -> str:
    """How a refusal names a checkout: its real path, quoted."""
    return f"checkout {str(Path(checkout).expanduser().resolve())!r}"


def _checkout_answers(declared: Path, versions_dir: Path, pin: str) -> bool:
    """True when the running engine is a git checkout of the pinned version, not a release.

    What cannot be read answers False: the caller refuses. So does an entry with the name of
    the pin that is no usable release: that is a broken install, and no checkout replaces it.
    """
    try:
        if declared != _ENGINE_ROOT or declared.parent.name == "versions":
            return False
        if os.path.lexists(declared / _reexec.INSTALL_MODE_MARKER) or not (declared / ".git").exists():
            return False
        for name in _reexec._pin_dir_names(pin):
            try:
                os.lstat(versions_dir / name)
            except FileNotFoundError:
                continue
            return False
        version = (declared / "VERSION").read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        return False
    return _reexec._normalize_version(version) == _reexec._normalize_version(pin)


def _ways_on(pin: str, pin_file: Path) -> str:
    """What a user can do about a dead pin. A release tag carries the ``v``, a pin may not."""
    norm = _reexec._normalize_version(pin)
    tag = f"v{norm}" if norm[0].isdigit() else pin
    return f"; install it with `install-central.sh --version {tag}`, or change the pin in {pin_file}"


def _resolve_pinned(checkout: Path, declared: Path, subject: str, *, allow_checkout: bool = False) -> EngineChoice:
    """The pin rules, applied to an already-resolved ``checkout`` and declared home."""
    versions_dir = _reexec._versions_dir(declared)
    with _quiet_pin_reader():
        pin_dir = _reexec._find_pin_dir(checkout)
        if pin_dir is None:
            return EngineChoice(declared, SOURCE_DECLARED, None)
        pin, _ = _reexec._read_pin(checkout)
        if pin is None:
            raise PinnedEngineRefused(
                f"{subject} has an unreadable or invalid pin in "
                f"{pin_dir / _reexec.PIN_FILE_NAME}; looked for it under {versions_dir}"
                + ("; change the pin in that file" if allow_checkout else "")
            )
        pinned_root = _reexec._resolve_pinned_dir(versions_dir, pin)
    if pinned_root is None:
        if allow_checkout and _checkout_answers(declared, versions_dir, pin):
            return EngineChoice(declared, SOURCE_CHECKOUT, pin)
        raise PinnedEngineRefused(
            f"{subject} pins {pin!r}, but nothing under {versions_dir} "
            "answers it (not installed, or it escapes the versions root)"
            + (_ways_on(pin, pin_dir / _reexec.PIN_FILE_NAME) if allow_checkout else "")
        )
    return EngineChoice(pinned_root, SOURCE_PIN, pin)


def _engine_named_by_the_job(checkout: Path, subject: str) -> EngineChoice:
    """The tree a job without a pin names in its own environment; refuses anything unclear."""
    pin_file = checkout / _reexec.PIN_FILE_NAME
    if os.path.lexists(pin_file):  # a directory or a dead link is a broken pin, not "no pin"
        raise PinnedEngineRefused(f"{subject} has a {str(pin_file)!r} that is not a readable file")
    no_pin = f"{subject} has no {_reexec.PIN_FILE_NAME} in {str(checkout)!r}"
    if os.environ.get("VNX_ENGINE_MODE") != SOURCE_DECLARED:
        raise PinnedEngineRefused(f"{no_pin}, and VNX_ENGINE_MODE is not {SOURCE_DECLARED!r}")
    named = os.environ.get("VNX_ENGINE_PATH")
    if not named or not named.startswith("/"):
        raise PinnedEngineRefused(f"{no_pin}, and VNX_ENGINE_PATH is not an absolute path: {named!r}")
    try:
        root = Path(named).resolve()
    except (OSError, RuntimeError) as exc:  # RuntimeError: a symlink loop, before Python 3.13
        raise PinnedEngineRefused(
            f"{no_pin}, and VNX_ENGINE_PATH {named!r} cannot be resolved ({type(exc).__name__})"
        ) from exc
    if not os.path.isdir(root):
        raise PinnedEngineRefused(f"{no_pin}, and VNX_ENGINE_PATH is not a directory: {named!r}")
    if "\n" in str(root):  # callers read stdout line by line, so this root would arrive cut off
        raise PinnedEngineRefused(f"{no_pin}, and VNX_ENGINE_PATH holds a newline: {str(root)!r}")
    return EngineChoice(root, SOURCE_DECLARED, None)


def resolve_engine(project_id: str, declared_home, *, require_pin: bool = False) -> EngineChoice:
    """The engine root a start of ``project_id`` must use; raises rather than falls back.

    With ``require_pin`` a project without a pin gets the tree its job names in
    ``VNX_ENGINE_MODE``/``VNX_ENGINE_PATH``, or a refusal; never ``declared_home``.
    """
    declared = Path(declared_home).expanduser().resolve()
    try:
        checkout = resolve_project_root(project_id)
    except ProjectRootRefused as exc:
        raise PinnedEngineRefused(f"project {project_id!r}: {exc}") from exc
    resolved = Path(checkout).expanduser().resolve()
    subject = f"project {project_id!r}"
    choice = _resolve_pinned(resolved, declared, subject)
    if require_pin and choice.source != SOURCE_PIN:
        choice = _engine_named_by_the_job(resolved, subject)
    return replace(choice, checkout=resolved)


def resolve_engine_for_checkout(checkout, declared_home, *, allow_checkout: bool = False) -> EngineChoice:
    """The engine root a render of ``checkout`` must use; raises rather than falls back.

    Same rules as :func:`resolve_engine`, read straight from ``checkout`` so a caller
    that holds one (``vnx regen-settings`` has ``PROJECT_ROOT``) needs no registry entry.
    ``allow_checkout`` lets a running checkout of the pinned version answer a dead pin.
    """
    declared = Path(declared_home).expanduser().resolve()
    resolved_checkout = Path(checkout).expanduser().resolve()
    subject = _checkout_label(resolved_checkout)
    return _resolve_pinned(resolved_checkout, declared, subject, allow_checkout=allow_checkout)


def _require_script(choice: EngineChoice, subject: str, relative_script: str) -> None:
    """Refuse when the chosen tree lacks ``relative_script`` (a pin older than the script)."""
    missing = choice.engine_root / relative_script
    if missing.is_file():
        return
    named = "no pin, declared engine" if choice.pin is None else f"pin {choice.pin!r}"
    raise PinnedEngineRefused(
        f"{subject} ({named}) resolves to a tree without {missing}; "
        "refusing to fall back to another tree"
    )


USAGE = (
    "usage: pinned_engine.py [--source] [--with-checkout] [--require-pin] <project_id> <declared_home> [relative_script]\n"
    "       pinned_engine.py [--source] [--allow-checkout] --checkout <checkout> <declared_home> [relative_script]"
)


def _parse_args(args: list) -> Optional[tuple]:
    """(checkout, project_id, declared_home, relative_script, with_source); None on usage error."""
    checkout = None
    with_source = False
    positional: list = []
    index = 0
    while index < len(args):
        arg = args[index]
        if arg == "--checkout" and index + 1 < len(args):
            checkout = args[index + 1]
            index += 2
            continue
        if arg.startswith("--checkout="):
            checkout = arg.split("=", 1)[1]
            index += 1
            continue
        if arg == "--source":
            with_source = True
            index += 1
            continue
        if arg.startswith("--"):
            return None
        positional.append(arg)
        index += 1
    if checkout is None:
        if len(positional) not in (2, 3):
            return None
        project_id, declared_home = positional[0], positional[1]
        relative_script = positional[2] if len(positional) == 3 else None
        return checkout, project_id, declared_home, relative_script, with_source
    if not checkout or len(positional) not in (1, 2):
        return None
    relative_script = positional[1] if len(positional) == 2 else None
    return checkout, None, positional[0], relative_script, with_source


def main(argv: Optional[list] = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    with_checkout = "--with-checkout" in args
    require_pin = "--require-pin" in args
    allow_checkout = "--allow-checkout" in args
    switches = ("--with-checkout", "--require-pin", "--allow-checkout")
    parsed = _parse_args([arg for arg in args if arg not in switches])
    if parsed is None or (require_pin and parsed[0] is not None) or (allow_checkout and parsed[0] is None):
        print(USAGE, file=sys.stderr)
        return EX_USAGE
    checkout, project_id, declared_home, relative_script, with_source = parsed
    try:
        if checkout is None:
            choice = resolve_engine(project_id, declared_home, require_pin=require_pin)
            subject = f"project {project_id!r}"
        else:
            choice = resolve_engine_for_checkout(checkout, declared_home, allow_checkout=allow_checkout)
            subject = _checkout_label(checkout)
        if relative_script:
            _require_script(choice, subject, relative_script)
    except PinnedEngineRefused as exc:
        # The older refusals print some paths raw; with the flag a newline in one is escaped.
        reason = "\\n".join(str(exc).splitlines()) if require_pin else str(exc)
        print(f"pinned_engine: {reason}", file=sys.stderr)
        return EX_CONFIG
    except OSError as exc:  # a tree that cannot be read: a refusal with the flag, as before without
        if not require_pin:
            raise
        print(f"pinned_engine: project {project_id!r} cannot be checked: {str(exc)!r}", file=sys.stderr)
        return EX_CONFIG
    print(choice.engine_root)
    if with_source and choice.pin is not None:
        print(f"pin={choice.pin}")
        if choice.source == SOURCE_CHECKOUT:
            print("engine=checkout")
    if with_checkout and choice.checkout is not None:
        print(f"checkout={choice.checkout}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
