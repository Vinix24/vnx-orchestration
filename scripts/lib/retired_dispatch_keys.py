#!/usr/bin/env python3
"""retired_dispatch_keys.py - the door's retired rollback keys refuse visibly (ADR-106).

ADR-106 retired ``VNX_DISPATCH_LEGACY`` and ``VNX_SINGLE_ENTRY_DISPATCH``: neither selects a
lane any more. A caller that still sets one must learn that, so each entry point
(``vnx dispatch``, ``vnx dispatch-agent``, the pool path) refuses BEFORE the door takes its
claim. The rule (ADR-106 Decision point 2): the key is present with a non-empty value,
matched by exact name; the value is not interpreted, so ``=1`` refuses too.

Python callers use :func:`refuse_if_set` (raises :class:`RetiredDispatchKey`) or
:func:`find_retired_key`. Bash callers source ``retired_dispatch_keys.sh`` and call
``vnx_refuse_retired_dispatch_keys``, which runs this file: exit 0 when no key is set, exit 1
with a ``retired_key`` line on stderr when one is.
"""
from __future__ import annotations

import os
import sys
from typing import Mapping, Optional

REASON_CODE = "retired_key"
ADR = "ADR-106"
RETIRED_KEYS = ("VNX_DISPATCH_LEGACY", "VNX_SINGLE_ENTRY_DISPATCH")


class RetiredDispatchKey(RuntimeError):
    """A retired rollback key is set; the dispatch must not start."""

    reason_code = REASON_CODE

    def __init__(self, key: str) -> None:
        self.key = key
        super().__init__(refusal_message(key))


def refusal_message(key: str) -> str:
    return (
        f"{REASON_CODE}: {key} is set, but it is retired and selects no lane ({ADR}, "
        f"docs/governance/decisions/ADR-106-retired-rollback-routes.md). The single-entry "
        f"door is the only route. Unset {key} and run the dispatch again; to roll back, "
        f"revert the change or re-pin the install as ADR-106 'Recovery' describes."
    )


def find_retired_key(env: Optional[Mapping[str, str]] = None) -> Optional[str]:
    """Return the first retired key present with a non-empty value, else None."""
    env = os.environ if env is None else env
    for key in RETIRED_KEYS:
        if env.get(key):
            return key
    return None


def refuse_if_set(env: Optional[Mapping[str, str]] = None) -> None:
    """Raise RetiredDispatchKey when a retired key is set (ADR-106 point 2)."""
    key = find_retired_key(env)
    if key is not None:
        raise RetiredDispatchKey(key)


def main() -> int:
    key = find_retired_key()
    if key is None:
        return 0
    print(f"[dispatch] {refusal_message(key)}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
