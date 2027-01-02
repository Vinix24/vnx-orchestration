"""The shared snapshot of the CI runs (ADR-120): one file per GitHub login and repository, refreshed by whoever needs it.
Only this module reads or writes it. What ``gh`` said travels in ``Reading.problem`` for the terminal, never in the file."""
from __future__ import annotations

import fcntl
import json
import os
import re
import stat
import subprocess
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Mapping, NamedTuple, Optional, Tuple

import atomic_io

OK, SCHEMA, WORKFLOW = "ok", "ci_snapshot/1", "vnx-ci.yml"
NOT_KNOWN = frozenset({"no_run", "incomplete", "rate_limited", "refresh_busy", "unreadable", "failed", "not_found"})
PAGE, OWN_CALLS, REFRESH_S, BACKOFF_S, BACKOFF_MAX_S, BLOCK_MAX_S = 100, 10, 20.0, 60.0, 900.0, 3600.0
_SHA, _WORD, _DIGITS = re.compile(r"[0-9a-f]{40}"), re.compile(r"[a-z_]{1,40}"), re.compile(r"[0-9]{1,10}")
_ORIGIN = re.compile(r"(?:https://(?:[^@/]*@)?|ssh://git@|git@)github\.com[:/]([\w-]+/[\w.-]+?)(?:\.git)?/?", re.ASCII)
_WORKFLOW_PATH = re.compile(r"\.github/workflows/(\w[\w.-]*\.ya?ml)", re.ASCII)
_SHAPE = (ValueError, KeyError, TypeError, AttributeError, RecursionError)


class NotKnown(Exception):
    """``code`` is one of NOT_KNOWN; ``said`` is the text of gh, for the terminal and through ``mask`` only."""
    def __init__(self, code: str, said: str = "", status: int = 0, headers: Optional[Mapping[str, str]] = None):
        super().__init__(code)
        self.code, self.said, self.status, self.headers = code, said, status, headers or {}


class Reading(NamedTuple):
    """Only a ``fresh`` one may decide; ``reason`` is ``ok`` or says why the data is old."""
    data: Mapping[str, Any]
    fresh: bool
    reason: str
    blocked: bool
    problem: Optional[NotKnown] = None


def _private(info: os.stat_result, kind: Callable[[int], bool], mode: int) -> bool:
    return kind(info.st_mode) and info.st_uid == os.geteuid() and stat.S_IMODE(info.st_mode) == mode


def _good_run(run: Mapping[str, Any]) -> bool:
    return (all(type(run[k]) is int and run[k] > 0 for k in ("id", "attempt")) and bool(_WORD.fullmatch(run["status"]))
            and (run["conclusion"] is None or bool(_WORD.fullmatch(run["conclusion"]))))


def _newest(body: Any) -> Dict[str, Dict[str, Any]]:
    """Per head the pull request run with the highest id and attempt; one row that is not understood refuses them all."""
    best: Dict[str, Dict[str, Any]] = {}
    for row in (r for r in body["workflow_runs"] if r["event"] == "pull_request"):
        run = {"id": row["id"], "attempt": row["run_attempt"], "status": row["status"], "conclusion": row["conclusion"]}
        head = _SHA.fullmatch(row["head_sha"]).group()
        if not _good_run(run):
            raise ValueError("run")
        if run["status"] == "completed" and isinstance(row.get("updated_at"), str):
            run["ended_at"] = row["updated_at"]  # the last change of an ended run; a reader that does not know it ignores it
        if head not in best or (run["id"], run["attempt"]) > (best[head]["id"], best[head]["attempt"]):
            best[head] = run
    return best


def _open_heads(body: Any) -> Dict[str, str]:
    return {str(int(row["number"])): _SHA.fullmatch(row["head"]["sha"]).group() for row in body}


def _pull_state(body: Any) -> str:
    return {("open", False): "open", ("closed", False): "closed", ("closed", True): "merged"}[body["state"], body["merged"]]


def _exhausted_until(body: Any) -> int:
    core = body["resources"]["core"]
    return int(core["reset"]) if core["remaining"] == 0 else 0


def _line(command: List[str], deadline: Optional[float]) -> str:
    try:
        done = subprocess.run(command, capture_output=True, text=True, stdin=subprocess.DEVNULL,
                              timeout=REFRESH_S if deadline is None else max(min(REFRESH_S, deadline - time.monotonic()), 0))
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        raise NotKnown("failed", f"{command[0]}: {type(exc).__name__}") from exc
    if done.returncode != 0:
        raise NotKnown("failed", done.stderr)
    return done.stdout.strip()


def _ask(path: str, limit: float, shape: Callable[[Any], Any], etag: str = "") -> Tuple[Any, str]:
    """One GET. ``(None, etag)`` for a 304 on the ``etag`` we sent; every answer that is not understood raises NotKnown."""
    if limit <= time.monotonic():
        raise NotKnown("failed", "no time left for a call")
    command = ["gh", "api", "-i", "--hostname", "github.com", *(["-H", f"If-None-Match: {etag}"] if etag else []), path]
    try:
        done = subprocess.run(command, capture_output=True, stdin=subprocess.DEVNULL, timeout=limit - time.monotonic())
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise NotKnown("failed", f"gh: {type(exc).__name__}") from exc
    head, _, body = done.stdout.decode("utf-8", "replace").replace("\r\n", "\n").partition("\n\n")
    said = done.stderr.decode("utf-8", "replace")
    found = re.match(r"HTTP/[\d.]+ (\d{3})\b", head) or re.search(r"\bHTTP (\d{3})\b", said)
    status = int(found.group(1)) if found else 0
    headers = {k.strip().lower(): v.strip() for k, _, v in (line.partition(":") for line in head.split("\n")[1:])}
    if status == 304 and etag:
        return None, etag
    if status == 200 and done.returncode == 0:
        try:
            return shape(json.loads(body)), headers.get("etag", "")
        except _SHAPE as exc:
            raise NotKnown("unreadable", f"answer not understood: {type(exc).__name__}") from exc
    limited = status == 429 or status == 403 and (
        "retry-after" in headers or headers.get("x-ratelimit-remaining", "0") == "0" or "rate limit" in (said + body).lower())
    raise NotKnown("rate_limited" if limited else "failed", said, status, headers)


def _block(refused: NotKnown, old: Mapping[str, Any], limit: float) -> Dict[str, Any]:
    """Until when nobody calls: what the refused answer says, else the counter, else a wait that doubles."""
    now, headers, until, strikes = time.time(), refused.headers, 0.0, old["strikes"]
    if _DIGITS.fullmatch(headers.get("retry-after", "")):
        until = now + int(headers["retry-after"])
    elif headers.get("x-ratelimit-remaining") == "0" and _DIGITS.fullmatch(headers.get("x-ratelimit-reset", "")):
        until = int(headers["x-ratelimit-reset"])
    elif "x-ratelimit-remaining" not in headers:
        try:
            until = _ask("rate_limit", limit, _exhausted_until)[0]
        except NotKnown:  # vnx-silent-except: the refusal itself is reported; without a counter the wait doubles
            until = 0.0
    if until <= now:
        until, strikes = now + min(BACKOFF_S * 2 ** min(strikes, 9), BACKOFF_MAX_S), strikes + 1
    return {"blocked_until": min(until, now + BLOCK_MAX_S), "strikes": strikes, "error": "rate_limited"}


def _reading(data: Mapping[str, Any], max_age_s: float, problem: Optional[NotKnown] = None) -> Reading:
    now = time.time()
    fresh, blocked = 0 <= now - data["read_at"] < max_age_s, now < data["blocked_until"] <= now + BLOCK_MAX_S
    why = problem.code if problem else "rate_limited" if blocked else data["error"]
    return Reading(data, fresh, OK if fresh else why, blocked, problem)


class CiSnapshot:
    """Raises NotKnown when the project has no GitHub origin, gh has no login or the folder is not private."""
    def __init__(self, project_root: Path, *, workflow: str = WORKFLOW, deadline: Optional[float] = None):
        origin = _ORIGIN.fullmatch(_line(["git", "-C", str(project_root), "remote", "get-url", "origin"], deadline))
        # The config answers without a call. A token in the environment can belong to another login, so that one is asked.
        asked = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
        self.login = _line(["gh", "api", "--hostname", "github.com", "user", "--jq", ".login"] if asked
                           else ["gh", "config", "get", "user", "-h", "github.com"], deadline).lower()
        if not origin or not re.fullmatch(r"[a-z0-9][a-z0-9_-]*", self.login):
            raise NotKnown("failed", "no GitHub login" if origin else "no GitHub origin")
        self.repo, self.workflow = origin.group(1).lower(), workflow
        folder = Path(os.path.realpath(Path.home() / ".vnx-data")) / "_ci_snapshot" / self.login
        # The default workflow keeps the name its running readers know; every other one gets its own file.
        other = "" if workflow == WORKFLOW else f"--{workflow}"
        self.path = folder / f"{self.repo.replace('/', '-')}{other}.json"
        try:
            for made in (folder.parent, folder):
                made.mkdir(mode=0o700, parents=True, exist_ok=True)
                if not _private(os.lstat(made), stat.S_ISDIR, 0o700):
                    raise OSError("not private")
        except OSError as exc:
            raise NotKnown("unreadable", f"the snapshot folder is not a private folder: {type(exc).__name__}") from exc

    @contextmanager
    def _locked(self, deadline: float) -> Iterator[Dict[str, Any]]:
        """The data under the lock. Not given by ``deadline`` (time.monotonic) is ``refresh_busy``; a dead holder frees it."""
        fd = -1
        try:
            fd = os.open(self.path.with_suffix(".lock"), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise NotKnown("refresh_busy", "another process holds the lock") from None
                    time.sleep(0.05)
            yield self._load()
        except OSError as exc:
            raise NotKnown("unreadable", f"snapshot: {type(exc).__name__}") from exc
        finally:
            if fd >= 0:
                os.close(fd)

    def _load(self) -> Dict[str, Any]:
        """The file; one that is absent, not private or damaged is an empty snapshot that says so."""
        empty = {"schema": SCHEMA, "repo": self.repo, "workflow": self.workflow, "read_at": 0, "tried_at": 0, "blocked_until": 0,
                 "strikes": 0, "error": "incomplete", "complete": False, "etags": ["", ""], "runs": {}, "prs": {}}
        try:
            with os.fdopen(os.open(self.path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), encoding="utf-8") as handle:
                data = json.load(handle) if _private(os.fstat(handle.fileno()), stat.S_ISREG, 0o600) else {}
            prs = data["prs"].values()
            numbers = [*(data[k] for k in ("read_at", "tried_at", "blocked_until", "strikes")), *(pr["asked_at"] for pr in prs)]
            good = (data.keys() == empty.keys() and all(data[k] == empty[k] for k in ("schema", "repo", "workflow"))
                    and all(type(n) in (int, float) and 0 <= n < 1e11 for n in numbers) and type(data["complete"]) is bool
                    and data["error"] in NOT_KNOWN | {OK} and [type(tag) for tag in data["etags"]] == [str, str]
                    and all(pr["state"] in (OK, "no_run", "incomplete") for pr in prs) and all(map(_DIGITS.fullmatch, data["prs"]))
                    and all(map(_good_run, [*data["runs"].values(), *(pr["run"] for pr in prs if pr["state"] == OK)]))
                    and all(map(_SHA.fullmatch, [*data["runs"], *(pr["head"] for pr in prs)])))
            return data if good else {**empty, "error": "unreadable"}
        except FileNotFoundError:
            return empty
        except (OSError, *_SHAPE):
            return {**empty, "error": "unreadable"}

    def _write(self, data: Mapping[str, Any]) -> None:
        if os.path.lexists(self.path) and not _private(os.lstat(self.path), stat.S_ISREG, 0o600):
            os.unlink(self.path)  # atomic_write_text would copy the mode of a link's target or of an open file
        atomic_io.atomic_write_text(self.path, json.dumps(data, allow_nan=False) + "\n")

    def read(self, max_age_s: float = 30.0, deadline: Optional[float] = None, *, refresh: bool = True) -> Reading:
        """The snapshot, refreshed when older than ``max_age_s``; back by ``deadline`` (time.monotonic) and never raises."""
        deadline = time.monotonic() + REFRESH_S if deadline is None else deadline

        def settled(data: Mapping[str, Any]) -> bool:  # a failed attempt is shared too, or every waiter repeats it
            seen = _reading(data, max_age_s)
            return seen.fresh or seen.blocked or 0 <= time.time() - data["tried_at"] < max_age_s

        data = self._load()
        if not refresh or settled(data) or time.monotonic() >= deadline:
            return _reading(data, max_age_s)
        try:
            with self._locked(deadline) as data:
                return _reading(data, max_age_s) if settled(data) else self._refresh(data, max_age_s, deadline)
        except NotKnown as exc:
            return _reading(self._load(), max_age_s, exc)

    def _refresh(self, old: Dict[str, Any], max_age_s: float, deadline: float) -> Reading:
        """Under the lock. A refresh that fails keeps the old data and its time; only the reason is new."""
        limit = min(deadline, time.monotonic() + REFRESH_S)
        try:
            new, problem = self._collect(old, limit)
        except NotKnown as exc:
            new, problem = {**old, "error": exc.code, "tried_at": time.time()}, exc
            if exc.code == "failed" and limit == deadline <= time.monotonic():
                return _reading(old, max_age_s, exc)  # the caller's own short deadline says nothing to the others
        if problem and problem.code == "rate_limited":
            new.update(_block(problem, old, limit))
        self._write(new)
        return _reading(new, max_age_s, problem)

    def _collect(self, old: Dict[str, Any], limit: float) -> Tuple[Dict[str, Any], Optional[NotKnown]]:
        now, problem = time.time(), None
        path = f"repos/{self.repo}/actions/workflows/{self.workflow}/runs?event=pull_request&per_page={PAGE}"
        heads, tag = _ask(f"repos/{self.repo}/pulls?state=open&per_page={PAGE}", limit, _open_heads, old["etags"][0])
        runs, runs_tag = _ask(path, limit, _newest, old["etags"][1])
        complete = old["complete"] if heads is None else len(heads) < PAGE
        heads = {n: pr["head"] for n, pr in old["prs"].items()} if heads is None else heads
        runs = old["runs"] if runs is None else runs
        asked = {(n, pr["head"]): pr["asked_at"] for n, pr in old["prs"].items()}
        prs = {n: {"head": head, "state": OK if head in runs else "incomplete", "run": runs.get(head),
                   "asked_at": asked.get((n, head), 0)} for n, head in heads.items()}
        missing = [n for _, _, n in sorted((pr["asked_at"], int(n), n) for n, pr in prs.items() if pr["state"] != OK)]
        for pr in (prs[n] for n in missing[:OWN_CALLS]):
            pr["asked_at"] = now
            try:
                pr["run"] = _ask(f"{path}&head_sha={pr['head']}", limit, _newest)[0].get(pr["head"])
                pr["state"] = OK if pr["run"] else "no_run"
            except NotKnown as exc:  # this head stays incomplete and the two lists are good
                problem = exc
                if exc.code == "rate_limited":
                    break
        return {**old, "read_at": now, "tried_at": now, "blocked_until": 0, "strikes": 0, "error": OK, "complete": complete,
                "etags": [tag, runs_tag], "runs": runs, "prs": prs}, problem

    def workflow_file(self, name: str, deadline: float) -> str:
        """The file of the one workflow called ``name``; zero, two or a list that is not whole is NotKnown."""
        def files(body: Any) -> List[str]:
            rows = body["workflows"]
            if body["total_count"] != len(rows):
                raise ValueError("more than one page")
            return [_WORKFLOW_PATH.fullmatch(row["path"]).group(1) for row in rows if row["name"] == name]

        limit = min(deadline, time.monotonic() + REFRESH_S)
        found = _ask(f"repos/{self.repo}/actions/workflows?per_page={PAGE}", limit, files)[0]
        if len(found) != 1:
            raise NotKnown("unreadable", f"{len(found)} workflows are called {name!r}")
        return found[0]

    def pull_state(self, number: int, deadline: float) -> str:
        """``open``, ``closed``, ``merged`` or ``not_found``, for a number that a complete reading does not hold; else NotKnown."""
        with self._locked(deadline) as data:
            if _reading(data, 0).blocked:
                raise NotKnown("rate_limited")
            limit = min(deadline, time.monotonic() + REFRESH_S)
            try:
                return _ask(f"repos/{self.repo}/pulls/{number}", limit, _pull_state)[0]
            except NotKnown as exc:
                if exc.code == "rate_limited":
                    self._write({**data, **_block(exc, data, limit)})
                if exc.status == 404:
                    return "not_found"
                raise
