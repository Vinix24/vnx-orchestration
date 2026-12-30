"""The harnesses a project declares in ``VNX_PROJECT_HARNESSES`` (ADR-125, decisions 1 and 2): one parser, one reader.
As a program with ``[PROJECT_ROOT [STATE_DIR]]`` it prints one name per line, or one stderr line and exit 2."""
from __future__ import annotations

import logging
import sys
import warnings
from pathlib import Path

import config_registry
import vnx_paths

KEY = "VNX_PROJECT_HARNESSES"
ALLOWED = ("claude", "codex", "gemini")


class HarnessesUnreadable(RuntimeError):
    """The declaration cannot be read; the message holds no path and no value."""


def parse(value: object) -> tuple[str, ...]:
    """The names in the order of ``ALLOWED``. Raises ValueError, without the value, on anything else."""
    names = {name.strip() for name in value.split(",")} if isinstance(value, str) else set()
    if "claude" not in names or not names <= set(ALLOWED):
        raise ValueError(f"{KEY} takes a comma-separated list out of {', '.join(ALLOWED)}; claude is mandatory")
    return tuple(name for name in ALLOWED if name in names)


def declared(project_id: str | None, state_dir: Path | None = None) -> tuple[str, ...]:
    """The declared harnesses, read in ``state_dir`` or else in the store of ``project_id``."""
    def row(pid: str | None, key: str) -> str | None:
        import config_store_db  # deferred: it imports this module
        state = state_dir or vnx_paths.resolve_project_data_root(project_id or "") / "state"
        try:
            (state / "runtime_coordination.db").stat()
        except FileNotFoundError:
            return None  # only a store that is not there yet is "no value"; any other error goes on
        if not pid:
            raise LookupError("a store without a project id")
        return config_store_db.make_db_resolver(lambda _pid: state, raise_on_error=True)(pid, key)
    value, source = config_registry.resolve_with_source(KEY, project_id, row, strict_resolver=True)
    try:
        return parse(value)  # an unreadable layer gives None, which parse refuses
    except ValueError as exc:
        raise HarnessesUnreadable(f"no usable value from {source}: {exc}") from exc


def declared_in(project_root: Path | str = ".", state_dir: str | None = None) -> tuple[str, ...]:
    """:func:`declared` for a checkout; the store names the project, else the checkout does."""
    try:
        state = Path(state_dir) if state_dir else vnx_paths.resolve_data_root(project_root) / "state"
        pid = vnx_paths.project_id_from_state_dir(state) or vnx_paths._resolve_state_project_id(Path(project_root))
    except (OSError, RuntimeError, ValueError) as exc:
        raise HarnessesUnreadable(f"{KEY}: no project store resolved ({type(exc).__name__})") from exc
    return declared(pid, state)


if __name__ == "__main__":
    logging.disable(logging.CRITICAL)  # the registry logs the text of a store error, which can hold a path
    warnings.simplefilter("ignore")
    try:
        print("\n".join(declared_in(*sys.argv[1:3])))
    except HarnessesUnreadable as error:
        sys.exit(print(error, file=sys.stderr) or 2)
