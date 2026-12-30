"""``red-main``: an open item and a staged brief per test that was red, then green.

Exit 0 after a complete read, 1 when it was incomplete or something was refused,
2 for a wrong call. It stages and never fires.
"""
from __future__ import annotations

import contextlib
import fcntl
import hashlib
import io
import json
import os
import re
import sys
from argparse import Namespace
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import secret_patterns
from config_registry import resolve_with_source
from config_store_db import make_db_resolver
from daily_metrics import red_main
from daily_metrics.collect import CollectContext
from daily_metrics.github_fetch import RunReader, RunReadFailure
from daily_metrics.sources.ci_runs import append_line
from launchd_project_root import ProjectRootRefused
from project_root import resolve_central_data_dir

LEDGER_NAME = "red_main_followups.ndjson"
DAYS_DEFAULT, DAYS_MAX = 3, 30
# A rerun is the whole CI matrix again, on the runners the open PRs wait for: a backlog of
# red runs is worked off a few per call instead of all at once.
MAX_RERUNS = 5
DAILY_STEP = 40
SINCE_KEY, WORKFLOWS_KEY = "VNX_RED_MAIN_FOLLOW_SINCE", "VNX_RED_MAIN_RERUN_WORKFLOWS"
_SCRIPTS = Path(__file__).resolve().parents[3]
_PROJECT = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*")
_TEXT_FIELDS = ("node_id", "sha", "shard", "url", "message")


def register(subparsers: Any) -> None:
    parser = subparsers.add_parser("red-main", help="tests that failed and passed on one commit")
    for option in ("--project-id", "--since", "--state-dir"):
        parser.add_argument(option, default=None)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--rerun", action="store_true", help="repeat old red runs once")
    parser.add_argument("--workflow", action="append", metavar="NAME",
                        help=f"with --rerun: a workflow that may run again; wins over {WORKFLOWS_KEY}")
    parser.add_argument("--json", action="store_true")


def _items_store(state: Path) -> Any:
    """``open_items_manager``, only when the store it picked at import is ``state``."""
    if str(_SCRIPTS) not in sys.path:
        sys.path.append(str(_SCRIPTS))  # last, so scripts/daily_metrics.py never shadows the package
    import open_items_manager

    if open_items_manager.STATE_DIR.resolve() != state.resolve():
        raise ValueError(f"open items live in {open_items_manager.STATE_DIR}, not in {state}: "
                         "run from the checkout of this project")
    return open_items_manager


def _key(record: dict[str, Any]) -> tuple:
    return (record["project_id"], record["node_id"], record["run_id"], record["attempt"])


def _ledger(fd: int) -> list[dict[str, Any]]:
    """Every line, or ``ValueError``: a damaged ledger is never an empty one."""
    os.lseek(fd, 0, os.SEEK_SET)
    text = b"".join(iter(lambda: os.read(fd, 65536), b"")).decode("utf-8")
    if text and not text.endswith("\n"):
        raise ValueError("partial last line")
    records = [json.loads(line) for line in text.splitlines()]
    for record in records:
        if not isinstance(record, dict) or record.get("status") not in ("claimed", "done", "rerun_claimed", "rerun"):
            raise ValueError("a line without a known status")
        if record["status"] in ("rerun_claimed", "rerun"):
            if (not all(isinstance(record.get(n), str) for n in ("project_id", "sha", "url", "ts"))
                    or type(record.get("run_id")) is not int):
                raise ValueError("a line with a missing or wrong field")
            continue
        texts = ["project_id", "node_id"]
        texts += [*_TEXT_FIELDS] if record["status"] == "claimed" else ["item_id"]
        if (not all(isinstance(record.get(name), str) for name in texts)
                or not all(type(record.get(name)) is int for name in ("run_id", "attempt"))
                or (record["status"] == "claimed" and not isinstance(record.get("lines"), list))):
            raise ValueError("a line with a missing or wrong field")
    return records


def _append(fd: int, record: dict[str, Any]) -> None:
    append_line(fd, (json.dumps(record, allow_nan=False) + "\n").encode("utf-8"))


def _screened(compose: Any, message: str, withheld: bool) -> str:
    """``compose(message)``; the message is left out when the text holds a secret."""
    note = red_main.WITHHELD
    text = compose(note if withheld else message)
    return compose(note) if secret_patterns.find(text) else text


def _facts(finding: dict[str, Any], function: str, message: str) -> str:
    return "\n".join([
        f"Test: {function}", f"Commit: {finding['sha']}", f"Shard: {finding['shard']}",
        f"Run: {finding['url']}", f"Message: {message}",
        f"Places: {', '.join(finding['lines']) or 'none in the log'}"])


def _brief(finding: dict[str, Any], function: str, message: str) -> str:
    return (f"# Repair a test that fails now and then\n\n{_facts(finding, function, message)}\n\n"
            "This test failed and then passed on the same commit of the default branch. A test "
            "that fails now and then can point at a real fault in the code, so find the cause "
            "first. A longer time limit, a retry or an exclusion is not a repair.\n")


def _names(item: dict[str, Any], function: str) -> bool:
    text = f"{item.get('title') or ''}\n{item.get('details') or ''}"
    path, *names = function.split("::")
    return bool(re.search(rf"(?<![\w/]){re.escape(path)}(?!\w)", text)) and all(
        re.search(rf"(?<!\w){re.escape(name)}(?!\w)", text) for name in names)


def _attach(oim: Any, item: dict[str, Any], finding: dict[str, Any], dispatch_id: str) -> None:
    if any(e.get("report_path") == finding["url"] for e in item.get("evidence", [])):
        return
    with contextlib.redirect_stdout(io.StringIO()):  # it prints, and --json owns stdout
        code = oim.attach_evidence(Namespace(
            pr=None, item_id=item["id"], report=finding["url"], dispatch=dispatch_id))
    if code != 0:
        raise ValueError(f"evidence was not attached to {item['id']}")


def _stage(state: Path, project: str, dispatch_id: str, item_id: str, text: str) -> None:
    """Stage once: a bundle that already moved on, or has a receipt, is not staged again."""
    import dispatch_id_use
    from dispatch_bridge import stage_spec_bundle

    folders = (state.parent / "dispatches").glob("*")
    if (any((f / dispatch_id).exists() for f in folders if f.name != "pending")
            or (state.parent / "dispatches" / "pending" / dispatch_id / "dispatch-spec.json").exists()
            or dispatch_id_use.use_of(state, project, dispatch_id)):
        return
    stage_spec_bundle(instruction_text=text, dispatch_id=dispatch_id, role="quality-engineer",
                      target_slot="T1", project_id=project, provider="claude",
                      task_class="05_debugging", origin_oi=item_id, data_dir=state.parent)


def _follow_one(oim: Any, state: Path, claim: dict[str, Any]) -> tuple[str, str | None]:
    """``(item id, dispatch id)``; no dispatch id when an open item already covers the test."""
    project, function = claim["project_id"], claim["node_id"].split("[")[0]
    dedup = "red_main:" + ":".join(map(str, _key(claim)))
    dispatch_id = "red-main-" + hashlib.sha256(dedup.encode("utf-8")).hexdigest()[:12]
    items = oim.load_items()["items"]
    own = next((i for i in items if i.get("dedup_key") == dedup), None)
    if own is None:
        other = next((i for i in items if i["status"] == "open" and _names(i, function)), None)
        if other is not None:
            _attach(oim, other, claim, dispatch_id)
            return other["id"], None
    message, withheld = claim["message"], bool(claim.get("withheld"))
    if own is None:
        title = f"{function} failed and then passed on the same commit of the default branch"
        details = _screened(lambda m: _facts(claim, function, m), message, withheld)
        with contextlib.redirect_stdout(io.StringIO()):  # the digest prints
            item_id, _ = oim.add_item_programmatic(
                title=title, severity="warn", details=details, **dict([("dedup_key", dedup)]),
                dispatch_id=f"red-main-run-{claim['run_id']}-{claim['attempt']}",
                report_path=claim["url"], source="daily_metrics_red_main")
    else:
        item_id = own["id"]
    _stage(state, project, dispatch_id, item_id,
           _screened(lambda m: _brief(claim, function, m), message, withheld))
    return item_id, dispatch_id


def _claim(project: str, finding: dict[str, Any]) -> dict[str, Any]:
    hit = bool(secret_patterns.find(finding["message"]))
    return {"status": "claimed", "project_id": project, **finding,
            "message": "" if hit else finding["message"], "withheld": hit}


@contextlib.contextmanager
def _locked_ledger(state: Path, *, write: bool = True) -> Any:
    """The ledger's descriptor under its lock; ``None`` for a read of an absent ledger."""
    flags = os.O_RDWR | os.O_CREAT | os.O_APPEND if write else os.O_RDONLY
    if write:
        state.mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(state / LEDGER_NAME, flags | os.O_NOFOLLOW, 0o600)
    except FileNotFoundError:
        if write:
            raise
        yield None
        return
    try:
        fcntl.flock(fd, fcntl.LOCK_EX if write else fcntl.LOCK_SH)
        yield fd
    finally:
        os.close(fd)


def _refusal(exc: RunReadFailure) -> str:
    text = exc.detail.strip() or str(exc)  # searched whole, before one_line cuts it
    return red_main.WITHHELD if secret_patterns.find(text) else red_main.one_line(text)


def _start(fd: int, project: str, reader: RunReader, repo: str, run_: dict[str, Any],
           claimed: bool) -> tuple[bool, str | None, bool]:
    """``(started now, refusal, start no more)``; a claim stands before GitHub is asked."""
    def record(status: str) -> None:
        _append(fd, {"status": status, "project_id": project, **run_,
                     "ts": datetime.now(timezone.utc).isoformat()})

    what, accepted = f"run {run_['run_id']}", False
    try:
        if not claimed:
            record("rerun_claimed")
        else:  # the outcome of an earlier call is not known: the run itself tells
            attempt = reader.read(["api", f"repos/{repo}/actions/runs/{run_['run_id']}"]).get(
                "run_attempt")
            if type(attempt) is not int or attempt < 1:
                return False, f"{what}: its attempt cannot be read, not started", False
            if attempt > 1:
                record("rerun")
                return False, None, False
        reader.rerun(run_["run_id"])
        accepted = True
        record("rerun")
    except RunReadFailure as exc:  # the claim stays open: GitHub may have accepted it
        return False, f"{what}: {_refusal(exc)}", False
    except OSError as exc:  # start no more runs that cannot be recorded
        word = "started but not recorded" if accepted else "not recorded, nothing started"
        return accepted, f"{what}: {word}: {exc}", True
    return True, None, False


def _rerun(state: Path, project: str, reader: RunReader, repo: str, runs: list[dict[str, Any]],
           dry_run: bool) -> tuple[list, list, list[str]]:
    """``(started, left over, refused)``; one lock from the ledger read to the last line."""
    started: list[dict[str, Any]] = []
    left: list[dict[str, Any]] = []
    refused: list[str] = []
    with _locked_ledger(state, write=not dry_run) as fd:
        records = [] if fd is None else _ledger(fd)
        done, claimed = ({r["run_id"] for r in records
                          if r["status"] == status and r["project_id"] == project}
                         for status in ("rerun", "rerun_claimed"))
        halted = False
        for run_ in (r for r in runs if r["run_id"] not in done):
            planned = len(started) if dry_run else 0  # a dry run spends no calls
            if (halted or len(started) >= MAX_RERUNS or reader.stopped
                    or reader.calls + planned >= reader.maximum):
                left.append(run_)
                continue
            now, refusal = True, None
            if not dry_run:
                now, refusal, halted = _start(fd, project, reader, repo, run_,
                                              run_["run_id"] in claimed)
            if refusal:
                refused.append(refusal)
            if now:
                started.append(run_)
    return started, left, refused


def _follow(state: Path, project: str, findings: list[dict[str, Any]], oim: Any,
            held: set[tuple]) -> list[str]:
    """Claim, act and close each finding under one lock; returns what was refused."""
    refused: list[str] = []
    with _locked_ledger(state) as fd:
        records = _ledger(fd)
        done = {_key(r) for r in records if r["status"] == "done"}
        claims = {_key(r): r for r in records if r["status"] == "claimed"}
        for finding in findings:
            claim = _claim(project, finding)
            if _key(claim) not in claims and _key(claim) not in done:
                claims[_key(claim)] = claim
                _append(fd, claim)
        for key, claim in claims.items():
            if key in done or key[0] != project or key in held:
                continue
            try:
                item_id, dispatch_id = _follow_one(oim, state, claim)
                _append(fd, {**{k: claim[k] for k in ("project_id", "node_id", "run_id", "attempt")},
                             "status": "done", "item_id": item_id, "dispatch_id": dispatch_id})
            except Exception as exc:  # noqa: BLE001 - reported, exit 1; the open claim is retried
                refused.append(f"{claim['node_id'].split('[')[0]}: {type(exc).__name__}: {exc}")
    return refused


def _hold_back(state: Path, project: str, reading: Any) -> tuple[list[dict[str, Any]], set[tuple]]:
    """``(findings that stand, keys held back)``, also of an open claim whose run left the read days."""
    with _locked_ledger(state, write=False) as fd:
        records = [] if fd is None else _ledger(fd)
    done = {_key(r) for r in records if r["status"] == "done"}
    read = {_key({"project_id": project, **f}): f for f in reading.findings.values()}
    claims = {_key(r): r for r in records if r["status"] == "claimed" and r["project_id"] == project}
    held = {k for k, f in {**claims, **read}.items() if k not in done and reading.held_back(f)}
    return [f for k, f in read.items() if k not in held], held


def _setting(key: str, project: str, state: Path) -> str:
    """The value of a project setting; an unreadable configuration is never an empty one."""
    resolver = make_db_resolver(lambda _pid: state, raise_on_error=True)
    value, source = resolve_with_source(key, project, resolver, strict_resolver=True)
    if value is None:
        raise ValueError(f"{key}: {source}")
    return value


def _workflows(names: list[str]) -> set[str]:
    return {name.strip() for name in names if name.strip()}


def _since(value: str | None, today: date) -> date:
    if value is None:
        return today - timedelta(days=DAYS_DEFAULT)
    since = date.fromisoformat(value)
    if not 0 <= (today - since).days <= DAYS_MAX:
        raise ValueError(f"--since must lie in the last {DAYS_MAX} days")
    return since


def _report(args: Any, project: str, state: Path, workflows: set[str]) -> dict[str, Any]:
    today = getattr(args, "today", None) or datetime.now(timezone.utc).date()
    since = _since(args.since, today)
    oim = None if args.dry_run else _items_store(state)
    root = getattr(args, "project_root", None) or CollectContext(
        project, today, datetime.now(timezone.utc)).project_root()
    reader = RunReader(root, red_main.MAX_CALLS, getattr(args, "runner", None))
    try:
        reading = red_main.read(reader, since, today)
    except RunReadFailure as exc:
        empty = {"reruns": [], "reruns_left": []} if args.rerun else {}
        return {"findings": [], "counts": {}, "unknown": [], "refused": [], "changed_since": [],
                "incomplete": [f"the repository: {exc}"], **empty}
    findings = list(reading.findings.values())
    runs = reading.to_repeat(workflows) if args.rerun else []
    refused: list[str] = []
    started: list[dict[str, Any]] = []
    left: list[dict[str, Any]] = []
    try:
        findings, held = _hold_back(state, project, reading)
        if oim is not None:
            refused = _follow(state, project, findings, oim, held)
        if args.rerun:
            started, left, more = _rerun(state, project, reader, reading.repo, runs,
                                          args.dry_run)
            refused += more
    except (OSError, ValueError) as exc:
        refused.append(f"the ledger {LEDGER_NAME} cannot be used: {exc}")
    shown = [{k: f[k] for k in ("node_id", "sha", "shard", "url")} for f in findings]
    repeated = {"reruns": started, "reruns_left": left} if args.rerun else {}
    return {"findings": shown, "counts": dict(reading.counts), "unknown": reading.unknown,
            "incomplete": reading.incomplete, "refused": refused,
            "changed_since": reading.changed_since, **repeated}


def _render(report: dict[str, Any]) -> list[str]:
    out = [f"findings: {len(report['findings'])}"]
    out += [f"  {f['node_id']} {f['sha']} {f['shard']} {f['url']}" for f in report["findings"]]
    out += [f"{word}: {count}" for word, count in report["counts"].items()]
    out += [f"  changed_since: {c['node_id']} red {c['sha']} newer {c['newer']}"
            for c in report["changed_since"]]
    for word in ("reruns", "reruns_left"):
        if word in report:
            out.append(f"{word}: {len(report[word])}")
            out += [f"  {r['run_id']} {r['sha']} {r['url']}" for r in report[word]]
    for word in ("unknown", "incomplete", "refused"):
        out += [f"  {word}: {entry}" for entry in report[word]]
    return out


def _daily(args: Any) -> int:
    """The step of ``daily``: silent for a project without ``VNX_RED_MAIN_FOLLOW_SINCE``."""
    project, state = args.project_id, Path(args.state_dir)
    today = args.now.astimezone(timezone.utc).date()
    try:
        text = _setting(SINCE_KEY, project, state).strip()
        if not text:
            return 0
        try:
            first = date.fromisoformat(text) if re.fullmatch(r"\d{4}-\d\d-\d\d", text) else None
        except ValueError:
            first = None
        if first is None or first > today:
            raise ValueError(f"{SINCE_KEY} must be a day YYYY-MM-DD, not after {today}: "
                             "nothing was read")
        names = sorted(_workflows(_setting(WORKFLOWS_KEY, project, state).split(",")))
    except (ValueError, RuntimeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    since = max(first, today - timedelta(days=DAYS_DEFAULT))
    return run(Namespace(project_id=project, state_dir=str(state), since=since.isoformat(),
                         today=today, dry_run=False, rerun=bool(names), workflow=names,
                         json=False))


def run(args: Any) -> int:
    if not hasattr(args, "since"):  # the context of ``daily`` carries no options
        return _daily(args)
    project = (args.project_id or os.environ.get("VNX_PROJECT_ID") or "").strip()
    try:
        if not _PROJECT.fullmatch(project):
            raise ValueError("--project-id or VNX_PROJECT_ID must name a project")
        state = Path(args.state_dir or resolve_central_data_dir(project) / "state")
        workflows: set[str] = set()
        if args.rerun:
            workflows = _workflows(getattr(args, "workflow", None)
                                   or _setting(WORKFLOWS_KEY, project, state).split(","))
            if not workflows:
                raise ValueError(f"--rerun starts only named workflows: give --workflow NAME "
                                 f"or set {WORKFLOWS_KEY}")
        report = _report(args, project, state, workflows)
    except (ValueError, RuntimeError, ProjectRootRefused) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(report, allow_nan=False) if args.json else "\n".join(_render(report)))
    return 1 if report["incomplete"] or report["refused"] else 0
