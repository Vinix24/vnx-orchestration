"""machine_limits: one operator file (ADR-130, 8 and 9). Unreadable or unmeasured is never room."""
import json
import os
import re
import shutil
import stat
import subprocess
import sys
from collections import namedtuple
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from itertools import combinations
from pathlib import Path

from slot.host_paths import UnsupportedPlatform, default_paths

LIMITS_MISSING, LIMITS_UNREADABLE = "limits_missing", "limits_unreadable"
LIMITS_UNKNOWN_KEY, LIMITS_KEY_MISSING = "limits_unknown_key", "limits_key_missing"
LIMITS_BAD_VALUE, LIMITS_WINDOW_CONFLICT = "limits_bad_value", "limits_window_conflict"
LOAD_UNMEASURED, LOAD_TOO_HIGH = "load_unmeasured", "load_too_high"
MEMORY_UNMEASURED, MEMORY_TOO_LOW = "memory_unmeasured", "memory_too_low"
DISK_UNMEASURED, DISK_TOO_LOW = "disk_unmeasured", "disk_too_low"

try:
    PATH = default_paths()[1].with_name("machine-limits.json")
except UnsupportedPlatform:
    PATH = None
MEMINFO = Path("/proc/meminfo")
_PLATFORM = sys.platform
_MAX_BYTES, _GB = 64 * 1024, 1024 ** 3
_NUMBERS = ("max_load_5m", "min_free_memory_gb", "min_free_disk_gb")
_KEYS = ("max_builders", *_NUMBERS, "quiet_hours")
_WINDOW_KEYS = ("first_day", "last_day", "start", "end")


@dataclass(frozen=True)
class Limits:
    max_builders: int
    max_load_5m: float
    min_free_memory_gb: float
    min_free_disk_gb: float
    quiet_until: datetime | None


@dataclass(frozen=True)
class Refusal:
    reason: str
    detail: str


# Days are ordinals; start and end are minutes after midnight, end above 1440 past midnight.
_Window = namedtuple("_Window", "first last start end reason")
# Carries (reason, detail) out of the parser, never out of the module.
_Refused = type("_Refused", (Exception,), {})


def _need(ok, detail, reason=LIMITS_BAD_VALUE):
    if not ok:
        raise _Refused(reason, detail)


def _object(value, known, where):
    _need(isinstance(value, dict), f"{where}: not an object")
    for key in value:
        _need(known is None or key in known, f"{where}: key {key!r}", LIMITS_UNKNOWN_KEY)
    return value


def _unique(pairs):
    found = {}
    for key, value in pairs:
        _need(key not in found, f"key {key!r} stands twice in one object")
        found[key] = value
    return found


def _parsed(value, pattern, parse, where):
    _need(isinstance(value, str) and re.fullmatch(pattern, value), f"{where}: wrong form")
    try:
        return parse(value)
    except ValueError:
        raise _Refused(LIMITS_BAD_VALUE, f"{where}: does not exist") from None


def _window(raw, where):
    _object(raw, (*_WINDOW_KEYS, "reason"), where)
    for key in _WINDOW_KEYS:
        _need(key in raw, f"{where}: key {key!r}", LIMITS_KEY_MISSING)
    first, last = (_parsed(raw[k], r"[0-9]{4}-[0-9]{2}-[0-9]{2}", date.fromisoformat, f"{where}.{k}")
                   for k in _WINDOW_KEYS[:2])
    start, end = (_parsed(raw[k], r"[0-9]{2}:[0-9]{2}", lambda t: datetime.strptime(t, "%H:%M"),
                          f"{where}.{k}") for k in _WINDOW_KEYS[2:])
    start, end = start.hour * 60 + start.minute, end.hour * 60 + end.minute
    # Year 9999 is refused: a window past midnight would end after the last datetime.
    _need(first <= last and last.year < 9999, f"{where}: last_day before first_day or too late")
    _need(start != end, f"{where}: start equals end")
    reason = raw.get("reason", "")
    _need(isinstance(reason, str), f"{where}.reason: not a text")
    return _Window(first.toordinal(), last.toordinal(), start, end + 1440 * (end < start), reason)


def _overlap(a, b):
    # A window is shorter than a day, so only neighbouring start days can meet.
    return any(a.start < b.end + shift * 1440 and b.start + shift * 1440 < a.end
               and max(a.first, b.first - shift) <= min(a.last, b.last - shift) for shift in (-1, 0, 1))


def _section(raw, where):
    values = dict(_object(raw, _KEYS, where))
    for key, value in values.items():
        at = f"{where}.{key}"
        if key == "max_builders":
            _need(type(value) is int and value in (0, 1), f"{at}: not 0 or 1")
        elif key in _NUMBERS:
            _need(type(value) in (int, float) and 0 <= value <= sys.float_info.max,
                  f"{at}: not a finite number of 0 or more")
        else:
            _need(isinstance(value, list), f"{at}: not a list")
            values[key] = [_window(item, f"{at}[{i}]") for i, item in enumerate(value)]
            for a, b in combinations(values[key], 2):
                _need(not _overlap(a, b), f"{at}: windows {a.reason!r} and {b.reason!r} overlap",
                      LIMITS_WINDOW_CONFLICT)
    return values


def _document():
    _need(PATH is not None, "no path for this platform", LIMITS_MISSING)
    try:
        # O_NONBLOCK: a pipe in the place of the file must not hang the open.
        fd = os.open(PATH, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as handle:
            info = os.fstat(fd)
            _need(stat.S_ISREG(info.st_mode), "not a regular file", LIMITS_UNREADABLE)
            _need(not info.st_mode & 0o022, "others than the owner may write", LIMITS_UNREADABLE)
            data = handle.read(_MAX_BYTES + 1)
        _need(len(data) <= _MAX_BYTES, "above 64 KB", LIMITS_UNREADABLE)
        return json.loads(data.decode("utf-8"), object_pairs_hook=_unique,
                          parse_constant=lambda _: _need(False, "NaN or Infinity"))
    except FileNotFoundError:
        raise _Refused(LIMITS_MISSING, "no file") from None
    except (OSError, ValueError, RecursionError) as exc:
        raise _Refused(LIMITS_UNREADABLE, f"cannot read or parse: {type(exc).__name__}") from None


def _merged(project_id):
    top = _object(_document(), ("default", "projects"), "top level")
    default = _section(top.get("default", {}), "default")
    projects = {name: _section(raw, f"projects.{name}")
                for name, raw in _object(top.get("projects", {}), None, "projects").items()}
    merged = {**default, **projects.get(project_id, {})}
    for key in _KEYS:
        _need(key in merged, f"default and projects.{project_id}: key {key!r}", LIMITS_KEY_MISSING)
    return merged


def _quiet_until(windows, now):
    # fromtimestamp sets fold, which tells the two passes of a repeated hour apart.
    local = datetime.fromtimestamp(now.timestamp())

    def spans(day):
        for w in windows:
            if w.first <= day <= w.last:
                midnight = datetime.fromordinal(day)
                yield midnight + timedelta(minutes=w.start), midnight + timedelta(minutes=w.end)

    until = next((end for day in (local.toordinal() - 1, local.toordinal())
                  for start, end in spans(day) if start <= local < end), None)
    if until is None:
        return None
    # Follow the row of touching windows; one that starts at `until` belongs to that date.
    while later := [end for start, end in spans(until.toordinal()) if start == until]:
        until = later[0]
    return until.replace(fold=local.fold).astimezone()


def read(project_id: str, now: datetime) -> Limits | Refusal:
    """The limits of ``project_id``, or why there are none. A naive ``now`` is a ValueError."""
    if now.utcoffset() is None:
        raise ValueError("now must be timezone aware")
    try:
        merged = _merged(project_id)
    except _Refused as refused:
        return Refusal(*refused.args)
    return Limits(merged["max_builders"], *(float(merged[key]) for key in _NUMBERS),
                  _quiet_until(merged["quiet_hours"], now))


def _free_memory_gb():
    if _PLATFORM == "darwin":
        percent, size = (int(subprocess.run(["/usr/sbin/sysctl", "-n", name], capture_output=True,
                                            text=True, timeout=5, check=True).stdout)
                         for name in ("kern.memorystatus_level", "hw.memsize"))
        return percent / 100 * size / _GB if 0 <= percent <= 100 and size > 0 else None
    if _PLATFORM == "linux":
        found = re.search(r"^MemAvailable:\s+([0-9]+) kB$", MEMINFO.read_text(), re.M)
        return int(found[1]) * 1024 / _GB if found else None
    return None


def measure(limits: Limits) -> Refusal | None:
    """``None`` when there is room; else the first problem of load, memory and disk."""
    checks = (
        ("load over five minutes", lambda: os.getloadavg()[1], lambda v: v > limits.max_load_5m,
         LOAD_UNMEASURED, LOAD_TOO_HIGH),
        ("free memory in GB", _free_memory_gb, lambda v: v < limits.min_free_memory_gb,
         MEMORY_UNMEASURED, MEMORY_TOO_LOW),
        ("free disk in GB", lambda: shutil.disk_usage(Path.home()).free / _GB,
         lambda v: v < limits.min_free_disk_gb, DISK_UNMEASURED, DISK_TOO_LOW))
    for what, probe, no_room, unmeasured, refused in checks:
        try:
            value = probe()
        except (AttributeError, OSError, RuntimeError, ValueError, subprocess.SubprocessError):
            value = None
        if value is None:
            return Refusal(unmeasured, f"{what} cannot be read")
        if no_room(value):
            return Refusal(refused, f"{what} is {value:.2f}")
    return None
