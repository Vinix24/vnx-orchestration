"""One reading of a failed ``gh`` call, and the wait for a GitHub limit (ADR-120 decision 6).
The text of ``gh`` is never returned: it can carry a credential. A log line carries it through ``secret_patterns.mask``."""
import json
import logging
import re
import subprocess
import time
from collections import namedtuple
from typing import Any, Callable, Optional, Tuple

logger = logging.getLogger(__name__)
RATE_LIMITED, NOT_FOUND, FAILED = "rate_limited", "not_found", "failed"
UNKNOWN_RESET_S, WAIT_MAX_S, MARGIN_S = 60, 900, 1
GhFailure = namedtuple("GhFailure", "code reset_at", defaults=(0.0,))  # reset_at: epoch seconds, only for RATE_LIMITED
_DIGITS = re.compile(r"[0-9]{1,10}")
_LIMIT = re.compile(r"\brate limit (?:already )?exceeded\b|\bsecondary rate limit\b|\bsubmitted too quickly\b", re.I)
# GraphQL says this after it read the repository. A REST 404 is no proof: it can also mean no access.
_ABSENT = re.compile(r"^(?:GraphQL: )?Could not resolve to a PullRequest\b", re.M)


def _utc(at: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(at))


class GhRefused(RuntimeError):
    """``gh`` gave no answer. An exception, so that no caller can take it for "there is none"."""
    def __init__(self, failure: GhFailure = GhFailure(FAILED)) -> None:
        self.failure, limit = failure, f"the GitHub rate limit refused gh, reset at {_utc(failure.reset_at)}"
        super().__init__(f"{failure.code}: {limit if failure.code == RATE_LIMITED else 'gh gave no usable answer'}")


def read_failure(returncode: int, stdout: str, stderr: str, *, cwd: Any = None, clock: Callable[[], float] = time.time) -> GhFailure:
    """What a failed call says; everything that is not clearly a limit or an absence is ``failed``."""
    head, _, body = stdout.replace("\r\n", "\n").partition("\n\n")
    answered = re.match(r"HTTP/[\d.]+ (\d{3})\b", head)  # only with ``gh api -i``
    lines = [line.partition(":") for line in head.split("\n")[1:]] if answered else []
    headers = {name.strip().lower(): value.strip() for name, _, value in lines}
    said, found = f"{stderr}\n{body if answered else stdout}", answered or re.search(r"\bHTTP (\d{3})\b", stderr)
    status, spent = int(found.group(1)) if found else 0, headers.get("x-ratelimit-remaining") == "0"
    if type(returncode) is not int or returncode == 0:
        return GhFailure(FAILED)
    if status == 429 or status == 403 and (spent or "retry-after" in headers) or status in (0, 200, 403) and _LIMIT.search(said):
        now, after, at = clock(), headers.get("retry-after", ""), headers.get("x-ratelimit-reset", "") if spent else ""
        reset = now + int(after) if _DIGITS.fullmatch(after) else float(at) if _DIGITS.fullmatch(at) else 0.0
        if not headers:
            reset = _counter_reset("graphql" if "GraphQL" in said else "core", cwd)
        return GhFailure(RATE_LIMITED, reset if reset > now else now + UNKNOWN_RESET_S)
    return GhFailure(NOT_FOUND if status in (0, 200) and _ABSENT.search(stderr) else FAILED)


def _counter_reset(resource: str, cwd: Any) -> float:
    """The reset of a spent counter; 0.0 when it is not spent or not readable: then the wait is UNKNOWN_RESET_S."""
    try:
        done = subprocess.run(["gh", "api", "rate_limit"], capture_output=True, text=True, timeout=20, cwd=cwd)
        counter = json.loads(done.stdout)["resources"][resource]
        return float(counter["reset"]) if done.returncode == 0 and counter["remaining"] == 0 else 0.0
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError) as exc:
        logger.warning("gh rate_limit gave no reset: %s", type(exc).__name__)
        return 0.0


class LimitWait:
    """The waits of one caller: a step the limit refused runs once more after the reset, WAIT_MAX_S in total."""
    def __init__(self, what: str, *, clock: Callable[[], float] = time.time, sleep: Callable[[float], None] = time.sleep):
        self.what, self.clock, self.sleep, self.left = what, clock, sleep, WAIT_MAX_S

    def run(self, step: Callable[[], Any], again: bool = True) -> Tuple[Any, Optional[str]]:
        """``(answer, None)``, or ``(None, reason)`` when ``gh`` gave no answer; the reason starts with the code."""
        try:
            return step(), None
        except GhRefused as exc:
            wait = max(0.0, exc.failure.reset_at - self.clock()) + MARGIN_S
            if exc.failure.code != RATE_LIMITED or not again or wait > self.left:
                return None, str(exc)
        self.left -= wait
        logger.warning("%s: GitHub rate limit, waiting until %s", self.what, _utc(self.clock() + wait))
        self.sleep(wait)
        return self.run(step, again=False)
