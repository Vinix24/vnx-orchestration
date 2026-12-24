"""Termination and measurement of the seat probe's child (bouwer-sandbox P3c).

:func:`supervise` caps requests, measured spend and wall-clock time. :func:`arm` starts a separate watchdog that
kills the child's process group when the driver's end of its stdin closes (the driver died, however
it died) or after its own limit, so no driver ``finally`` is needed to stop the spending.
"""
from __future__ import annotations

import json
import math
import os
import selectors
import signal
import subprocess
import sys
import time
from collections import namedtuple
from typing import Optional

sys.path.append(os.path.join(os.path.dirname(os.path.abspath(__file__)), os.pardir, "lib"))
import provider_costs

MAX_OUTPUT_TOKENS = 8192
DRAIN_S = 5  # after a kill: how long what is left in the pipes is still read
USAGE_FIELDS = ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens", "output_tokens")
# stopped is None for a clean exit 0; spent_usd is the priced sum of the requests on the stream
Supervised = namedtuple("Supervised", "stdout stderr stopped spent_usd")
WATCHDOG = """import os,select,signal,sys
print("armed",flush=True)
select.select([sys.stdin],[],[],float(sys.argv[2]))
try: os.killpg(int(sys.argv[1]),signal.SIGKILL)
except (ProcessLookupError,PermissionError): pass
"""


def request_cap(steps: list) -> int:
    """``R``: one request per tool step, the final answer, and one more, at which the kill falls."""
    return len(steps) + 2


def arm(pgid: int, limit_s: float) -> subprocess.Popen:
    """A watchdog over ``pgid`` in its own session; raises ``OSError`` unless it reports armed."""
    dog = subprocess.Popen([sys.executable, "-I", "-S", "-c", WATCHDOG, str(pgid), str(limit_s)],
                           stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                           start_new_session=True)
    if dog.stdout.readline() != b"armed\n":
        disarm(dog)
        raise OSError("watchdog_unarmed: the probe child is not released")
    return dog


def disarm(dog: subprocess.Popen) -> None:
    """Only after the group is dead. Killed first, so a closing pipe cannot make it signal again."""
    dog.kill()
    dog.wait(timeout=30)
    dog.stdin.close()
    dog.stdout.close()


def _kill_group(pgid: int) -> None:
    try:
        os.killpg(pgid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):  # vnx-silent-except: nothing left to signal (macOS: EPERM on a zombie)
        pass


def _record(line: bytes):
    try:
        return json.loads(line)
    except ValueError:  # vnx-silent-except: None is counted as a request and is never a result record
        return None


def is_init(record) -> bool:
    return isinstance(record, dict) and record.get("type") == "system" and record.get("subtype") == "init"


def _price(usage, priced_as: tuple) -> Optional[float]:
    """``usage`` in USD, every input-side token as uncached input at the peak rate; else ``None``."""
    counts = [usage.get(name) for name in USAGE_FIELDS] if isinstance(usage, dict) else [None]
    if not all(type(n) is int and n >= 0 for n in counts) or not sum(counts):
        return None
    segment = {"input": sum(counts[:-1]), "output": counts[-1]}
    return provider_costs.price_run(*priced_as, [segment])[0]


def _count(lines: list, seen: dict, request_usd: float, priced_as: Optional[tuple]) -> None:
    """``seen``: USD per request, the highest per message id. What cannot be identified counts as a
    request of its own; what cannot be priced counts as ``request_usd``."""
    for line in filter(bytes.strip, lines):
        record = _record(line)
        if isinstance(record, dict) and record.get("type") != "assistant":
            continue
        message = record.get("message") if isinstance(record, dict) else None
        message = message if isinstance(message, dict) else {}
        ident = message.get("id")
        ident = ident if isinstance(ident, str) and ident else object()  # one id per content block
        usd = _price(message.get("usage"), priced_as) if priced_as else None
        seen[ident] = max(seen.get(ident, 0.0), request_usd if usd is None else usd)


def _cap_reached(seen: dict, max_requests: int, cap_usd: float, request_usd: float) -> Optional[str]:
    if len(seen) >= max_requests:
        return "request_cap"
    # ``not <``: a NaN on either side stops the run.
    return None if sum(seen.values()) + request_usd < cap_usd else "spend_cap"


def supervise(child: subprocess.Popen, max_requests: int, limit_s: float, cap_usd: float = math.inf,
              request_usd: float = 0.0, priced_as: Optional[tuple] = None, until_init: bool = False) -> Supervised:
    """Drain both pipes; kill the group at the ``max_requests``-th request, after ``limit_s``, or when
    the spend on the stream plus ``request_usd`` for one more request reaches ``cap_usd``.

    ``priced_as`` is ``(provider, model)``; without it every request counts as ``request_usd``.
    With ``until_init`` the group is also killed at its ``init`` record (``stopped`` is ``init``).
    """
    chunks = {child.stdout: [], child.stderr: []}
    seen, tail, stopped, deadline = {}, b"", None, time.monotonic() + limit_s
    try:
        with selectors.DefaultSelector() as selector:
            for pipe in chunks:
                selector.register(pipe, selectors.EVENT_READ)
            while selector.get_map():
                left = deadline - time.monotonic()
                if left <= 0:
                    if stopped:
                        break  # something outside the group still holds a pipe
                    stopped, deadline = "wall_clock", time.monotonic() + DRAIN_S
                    _kill_group(child.pid)
                    continue
                for key, _ in selector.select(left):
                    data = os.read(key.fd, 65536)
                    if not data:
                        selector.unregister(key.fileobj)
                        continue
                    chunks[key.fileobj].append(data)
                    if key.fileobj is child.stdout:
                        *lines, tail = (tail + data).split(b"\n")
                        _count(lines, seen, request_usd, priced_as)
                        at_init = until_init and any(is_init(_record(line)) for line in lines)
                        if not stopped and (reached := "init" if at_init else _cap_reached(seen, max_requests, cap_usd, request_usd)):
                            stopped, deadline = reached, time.monotonic() + DRAIN_S
                            _kill_group(child.pid)
        try:
            code = child.wait(timeout=max(deadline - time.monotonic(), 0))
        except subprocess.TimeoutExpired:  # vnx-silent-except: closed its pipes but runs on; named wall_clock
            stopped, code = stopped or "wall_clock", None
    finally:
        _kill_group(child.pid)
    child.wait(timeout=30)
    if not stopped and code != 0:
        stopped = f"exit:{code}"
    _count([tail], seen, request_usd, priced_as)  # a last record without its newline was spent too
    return Supervised(b"".join(chunks[child.stdout]), b"".join(chunks[child.stderr]), stopped,
                      sum(seen.values(), 0.0))


def measured_cost(stdout: str, provider: str, model: str) -> Optional[float]:
    """The run's cost from its one successful ``result`` record, or ``None`` (not measured).

    Every input-side token is priced as uncached input at the peak rate: an overcount, never under.
    """
    records = [_record(line.encode()) for line in stdout.splitlines()]
    results = [r for r in records if isinstance(r, dict) and r.get("type") == "result"]
    if len(results) != 1 or results[0].get("subtype") != "success" or results[0].get("is_error") is not False:
        return None
    return _price(results[0].get("usage"), (provider, model))
