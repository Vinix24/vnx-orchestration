"""The two host-wide locations of the capacity store and the operator policy, per platform.

ADR-062 fixes them: the store and the policy are host-wide by design, shared by every user
on the machine, so they are not a user path. No environment variable chooses a path. The
doctor scan excludes this module by name.
"""
import sys
from pathlib import Path

_PATHS = {
    "darwin": (Path("/Users/Shared/vnx-slots"), Path("/Users/Shared/vnx-slots-policy/host.json")),
    "linux": (Path("/var/lib/vnx-slots"), Path("/etc/vnx/slots-policy/host.json")),
}


class UnsupportedPlatform(RuntimeError):
    """No capacity store location is defined for this platform."""


def default_paths(platform=None):
    """``(store directory, policy file)`` for ``platform`` (default: this host)."""
    name = sys.platform if platform is None else platform
    if name not in _PATHS:
        raise UnsupportedPlatform(f"no capacity store location for platform {name!r}; "
                                  f"supported: {', '.join(sorted(_PATHS))}")
    return _PATHS[name]
