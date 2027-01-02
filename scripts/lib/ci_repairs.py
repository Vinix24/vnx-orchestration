"""The record of the repair rounds after a red CI, and whether one may start (ADR-133). Nothing here starts a round.
``<state dir>/ci_repair.ndjson`` is append-only and holds ids, numbers and codes, never log text."""
from __future__ import annotations

import fcntl
import json
import re
from collections import namedtuple
from datetime import datetime, timedelta, timezone
from operator import itemgetter
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Set, Tuple

import action_ledger_write as ledger_io
import ci_snapshot as cs
import config_registry
import config_store_db
import forge
import machine_limits
import main_window
import open_outcomes
import pr_size_policy
import publication_names
from dispatch_start import LEDGER_FILENAME
from lane_inputs import failed_test
from ndjson_io import TORN_TAIL_CLOSED, read_ndjson_strict_bytes, read_ndjson_strict_naming
from rework_metrics import delivery_of
from secret_patterns import mask

RECORD, SCHEMA, SWITCH = "ci_repair.ndjson", "ci_repair/1", "VNX_CI_REPAIR"
FRESH_S, GRACE, TS = 3600.0, timedelta(minutes=30), "%Y-%m-%dT%H:%M:%SZ"
RUNNING = ("queued", "in_progress", "waiting", "requested", "pending")
_SHA, _WORD = re.compile(r"[0-9a-f]{40}"), re.compile(r"[a-z_]{1,40}")
#: state -> the lines that may follow it (ADR-133 decisions 4 and 5)
AFTER = {"claimed": {"staged", "refused"}, "staged": {"started", "refused", "unknown"}, "started": {"ended", "unknown"},
         "unknown": {"started", "refused", "ended"}, "refused": {"staged", "given_back"}, "ended": set(), "given_back": set()}
_CLAIM = {"schema", "project_id", "seq", "ts", "event", "round", "pr", "head", "delivery", "slot", "tests"}
_STEP = {"schema", "project_id", "seq", "ts", "event", "round", "code", "new_head"}
#: stop -> what a T0 needs next; a stop on a file or a run names that one itself
NEXT = {"green": "vnx ci status", "head_moved": "gh pr view {pr} --json headRefOid", "claimed_elsewhere": "vnx ci-repair list",
        "rounds_used": "vnx ci-repair list", "red_on_main": "gh run list --branch main", "unmeasured": "vnx ci status --refresh",
        "security_path": "gh pr diff {pr} --name-only", "no_root_id": "gh pr view {pr} --json headRefName",
        "policy_unreadable": "vnx config explain VNX_SECURITY_PATHS", "machine_limits": str(machine_limits.PATH)}
Claim = namedtuple("Claim", "round pr head delivery slot tests state since code new_head", defaults=(None, None))


class Stop(Exception):
    """Why no line is written or no round may start: a fixed code, a fixed word that says more, and where to go on."""
    def __init__(self, code: str, why: str = "", go_on: object = ""):
        super().__init__(f"{code} {why}".strip())
        self.code, self.why, self.go_on = code, why, str(go_on)


def _at(text: str) -> datetime:
    return datetime.strptime(text, TS).replace(tzinfo=timezone.utc)


def root_of(dispatch_id: Any) -> Optional[str]:
    """The root delivery of a round or a split; None for an id that is not of a ``dlv-<hex>`` delivery."""
    found = re.fullmatch(r"(dlv-[0-9a-f]+)[a-z0-9-]*", dispatch_id) if isinstance(dispatch_id, str) else None
    return found[1] if found and delivery_of(dispatch_id) == found[1] else None


def _slot(claims: Mapping[str, Claim], delivery: Optional[str], head: str) -> int:
    """The slot a claim on this head gets, or a Stop. Only ``given_back`` frees a slot, and it does not free the head."""
    if delivery is None:
        raise Stop("no_root_id")
    if any(one.head == head for one in claims.values()):
        raise Stop("claimed_elsewhere")
    taken = {one.slot for one in claims.values() if one.delivery == delivery and one.state != "given_back"}
    if {1, 2} <= taken:
        raise Stop("rounds_used")
    return 2 if 1 in taken else 1


def _after(claims: Mapping[str, Claim], line: Mapping[str, Any]) -> Claim:
    """The claim as this line leaves it; a line that is not allowed here is a ValueError or a Stop."""
    own, event, old = line["round"], line["event"], claims.get(line["round"])
    if event == "claimed" and old is None and line.keys() == _CLAIM:
        pr, head, slot, tests = (line[key] for key in ("pr", "head", "slot", "tests"))
        if (type(pr) is type(slot) is int and pr > 0 and _SHA.fullmatch(head) and line["delivery"] == root_of(own)
                and slot == _slot(claims, root_of(own), head)
                and type(tests) is list and tests and all(type(one) is str for one in tests)):
            return Claim(own, pr, head, root_of(own), slot, tuple(tests), event, line["ts"])
    elif old and line.keys() == _STEP and event in AFTER[old.state]:
        code, new_head = line["code"], line["new_head"]
        code_fits = _WORD.fullmatch(code) if code is not None else event != "ended"
        if code_fits and (new_head is None or _SHA.fullmatch(new_head)):
            return old._replace(state=event, since=line["ts"], code=code, new_head=new_head)
    raise ValueError("not allowed")


def fold(data: bytes, project_id: str, code: str = "unmeasured") -> Dict[str, Claim]:
    """The claims by round. One line that is damaged, not allowed or of another project: a Stop, and never a part."""
    claims: Dict[str, Claim] = {}
    try:
        for seq, line in enumerate(read_ndjson_strict_bytes(data, source=RECORD), 1):
            _at(line["ts"])
            if (line["schema"], line["project_id"], line["seq"]) != (SCHEMA, project_id, seq):
                raise ValueError("not a line of this record")
            claims[line["round"]] = _after(claims, line)
    except (KeyError, TypeError, ValueError, AttributeError, RecursionError, Stop) as exc:
        raise Stop(code, "record_unreadable" if code == "unmeasured" else "", RECORD) from exc
    return claims


def read(state_dir: Path, project_id: str) -> Dict[str, Claim]:
    """Without a lock and without making a file; only a record that is not there has no claims."""
    return fold(ledger_io._load(state_dir / RECORD), project_id)


def _write(state_dir: Path, project_id: str, build: Callable[[Dict[str, Claim]], Dict[str, Any]], now: datetime) -> Claim:
    """Read in full, judge, append, fsync and read back, all under one lock."""
    path = state_dir / RECORD
    try:
        with ledger_io._lock(path, fcntl.LOCK_EX):
            before = ledger_io._load(path)
            line = build(fold(before, project_id))
            data = before
            tail = data.rpartition(b"\n")[2]
            if tail:  # a whole last line only misses its newline; a torn one is sealed, and every reader then skips it
                data += b"\n" if read_ndjson_strict_bytes(tail) else TORN_TAIL_CLOSED + b"\n"
            seq = len(read_ndjson_strict_bytes(data)) + 1
            line.update(schema=SCHEMA, project_id=project_id, seq=seq, ts=now.astimezone(timezone.utc).strftime(TS))
            data += json.dumps(line, allow_nan=False).encode() + b"\n"
            made = fold(data, project_id, "transition_refused")
            ledger_io._append(path, data[len(before):])
            if ledger_io._load(path) != data:
                raise OSError("not read back")
            return made[line["round"]]
    except (OSError, ledger_io.ActionRefused) as exc:
        raise Stop("unmeasured", "record_not_written", path) from exc


def claim(state_dir: Path, project_id: str, *, pr: int, head: str, round_id: str, tests: Iterable[str], now: datetime) -> Claim:
    """Takes the red head and one slot of the root delivery in one line, or raises a Stop."""
    delivery = root_of(round_id)
    own = {"event": "claimed", "round": round_id, "pr": pr, "head": head, "delivery": delivery, "tests": shown_ids(tests)}
    return _write(state_dir, project_id, lambda claims: {**own, "slot": _slot(claims, delivery, head)}, now)


def record(state_dir: Path, project_id: str, round_id: str, event: str, *, now: datetime, code: Any = None, new_head: Any = None) -> Claim:
    """One later line of a claimed round; ``ended`` needs a code."""
    line = {"event": event, "round": round_id, "code": code, "new_head": new_head}
    return _write(state_dir, project_id, lambda _: line, now)


def shown_ids(tests: Iterable[str]) -> List[str]:
    """Test ids as they may be stored and shown: no parameters, no secret, no listed private name."""
    try:
        listed = publication_names._load_lists(publication_names._private_list(), *publication_names._folder_lists())
    except Exception as exc:  # a list that is there and cannot be used: nothing can be masked, so nothing is shown
        raise Stop("unmeasured", "private_names_unusable") from exc
    found = {mask(test.partition("[")[0]) + ("[...]" if "[" in test else "") for test in tests}
    for _, pattern in listed:
        found = {pattern.sub("<name>", test) for test in found}
    return sorted(found)


def _published(state_dir: Path, project_id: str) -> Dict[str, List[Tuple[Any, str]]]:
    """head -> (dispatch, time) of each end line of this project that says the lane pushed it."""
    found: Dict[str, List[Tuple[Any, str]]] = {}
    for line in read_ndjson_strict_naming((state_dir / LEDGER_FILENAME).read_bytes(), '"dispatch_finished"'):
        ours = (line.get("event_type"), line.get("project_id")) == ("dispatch_finished", project_id)
        if ours and line.get("pushed") is True:
            found.setdefault(str(line.get("head_sha")), []).append((line.get("dispatch_id"), str(line.get("timestamp"))))
    return found


def _snapshot(root: Path) -> Mapping[str, Any]:
    """The shared reading of at most an hour old, without a question to GitHub; an older one is a Stop."""
    reading = cs.CiSnapshot(root).read(FRESH_S, refresh=False)
    if not reading.fresh:
        raise Stop("unmeasured", "snapshot_old" if reading.reason == cs.OK else f"snapshot_{reading.reason}")
    return reading.data


def _ended_run(row: Mapping[str, Any]) -> Optional[Mapping[str, Any]]:
    """The run of a head when it ended, None while it runs; a head without a run or a conclusion is a Stop."""
    run = row["run"] if row["state"] == cs.OK else {"status": None}
    if run["status"] not in RUNNING and (run["status"] != "completed" or run["conclusion"] is None):
        raise Stop("unmeasured", "head_without_run")
    return run if run["status"] == "completed" else None


def _end_of(run: Mapping[str, Any]) -> datetime:
    """When an ended run ended. A snapshot from before ``ended_at`` has no such time, and that is a Stop."""
    try:
        return _at(run["ended_at"])
    except (KeyError, TypeError, ValueError) as exc:
        raise Stop("unmeasured", "run_without_end") from exc


def _ask(root: Path, question: Callable[..., Any], *args: Any, **more: Any) -> str:
    """What GitHub answered; no answer is a Stop, and what ``gh`` said goes nowhere."""
    done = question(*args, cwd=str(root), timeout=120, errors="replace", **more)
    if done.returncode != 0 or not done.stdout.strip():
        raise Stop("unmeasured", "github_gave_no_answer")
    return done.stdout


def _named_in(text: str) -> Tuple[str, str]:
    """The test id and the error of one log line, both without a secret; the id is "" when the line names no test.
    Each part is masked on its own: ``mask`` takes the whole word around a secret, and a test id is one word."""
    line = failed_test(text)
    named, _, error = line.partition(" - ")
    name, bracket, _ = named.partition("[")
    test = mask(name.strip())
    if not re.match(r"[\w./-]+\.py(?:::|$)", test):
        return "", ""
    if bracket:  # the parameters can hold " - " themselves, so they end at their bracket
        parameters, _, error = line.partition("[")[2].partition("] - ")
        test += f"[{mask(parameters.strip().removesuffix(']'))}]"
    return test, mask(error.strip())


def _red_tests(root: Path, run_id: int) -> Dict[str, Set[str]]:
    """test id -> its error lines, from the log of the failed steps; only for a comparison, never stored or shown."""
    found: Dict[str, Set[str]] = {}
    for raw in _ask(root, forge.failed_log, str(run_id)).splitlines():
        text = re.sub(r"^\ufeff?[\d-]{10}T[\d:.]+Z ?", "", raw.split("\t", 2)[-1])  # without job, step and time
        test, error = _named_in(text)
        if test:
            found.setdefault(test, set()).add(error)
    return found


def _red_on_main(root: Path) -> Dict[str, Set[str]]:
    """The red tests of the newest run on main that ended and ran the tests; a run of documents alone says nothing."""
    for run in json.loads(_ask(root, forge.runs_on_branch, "main", cs.WORKFLOW, "20", "databaseId,headSha,status,conclusion", event="push")):
        files = [] if run["status"] in RUNNING else _ask(root, forge.commit_files, run["headSha"]).splitlines()
        profile = main_window.profile_from_files(files)
        if run["status"] in RUNNING or run["conclusion"] == "cancelled" or profile == main_window.PROFILE_LIGHT:
            continue
        ended = run["conclusion"] if (profile, run["status"]) == (main_window.PROFILE_HEAVY, "completed") else ""
        red = _red_tests(root, run["databaseId"]) if ended == "failure" else {}
        if red or ended == "success":
            return red
        break
    raise Stop("unmeasured", "main_unreadable", NEXT["red_on_main"])


def _examined(root: Path, state_dir: Path, project_id: str, pr: int, head: str, now: datetime) -> Dict[str, Any]:
    row = _snapshot(root)["prs"].get(str(pr), {"head": head, "state": "absent"})
    if row["head"] != head:
        raise Stop("head_moved")
    run = _ended_run(row)
    if run and run["conclusion"] == "success":
        raise Stop("green")
    if not run or run["conclusion"] != "failure":
        raise Stop("unmeasured", "no_red_conclusion")
    change = json.loads(_ask(root, forge.change, pr, "headRefName,headRefOid,baseRefName,state"))
    if (change["headRefOid"], change["state"]) != (head, "OPEN"):
        raise Stop("head_moved")
    branch = change["headRefName"]
    claims = read(state_dir, project_id)
    delivery = root_of(branch[9:]) if branch.startswith("dispatch/") else None
    slot = _slot(claims, delivery, head)
    if all(root_of(own) != delivery for own, _ in _published(state_dir, project_id).get(head, [])):
        raise Stop("not_published", go_on=state_dir / LEDGER_FILENAME)
    log = state_dir / open_outcomes.DECISION_LOG_NAME
    decided = open_outcomes.read_outcome_decisions_strict(log, project_id)
    if any(root_of(own) == delivery and one["decision"] == "accept" for own, one in decided.items()):
        raise Stop("accepted", go_on=log)
    room = machine_limits.read(project_id, now)
    refused = room if isinstance(room, machine_limits.Refusal) else machine_limits.measure(room)
    if refused:
        raise Stop("machine_limits", refused.reason)
    if room.quiet_until or room.max_builders < 1:
        raise Stop("machine_limits", "quiet_hours" if room.quiet_until else "no_builders")
    stored = config_store_db.make_db_resolver(lambda _: state_dir, raise_on_error=True)
    try:
        prefixes = pr_size_policy.read_policy(project_id, stored)[0]["security_prefixes"]
    except Exception as exc:  # also the None of a policy that is refused
        raise Stop("policy_unreadable", type(exc).__name__) from exc
    if any(pr_size_policy.is_security_path(path, prefixes) for path in pr_size_policy.measure(pr, head, change["baseRefName"], root).paths):
        raise Stop("security_path")
    red = _red_tests(root, run["id"])
    if not red:
        raise Stop("no_named_test", go_on=f"gh run view {run['id']} --log-failed")
    tests = shown_ids(red)
    ended = [one for one in claims.values() if one.delivery == delivery and one.state == "ended"]
    if any(set(one.tests) & set(tests) for one in ended):
        raise Stop("same_red", go_on=state_dir / RECORD)
    main = _red_on_main(root)  # the same test for the same reason; a line without a reason cannot prove another one
    if any(test in main and (errors & main[test] or "" in errors | main[test]) for test, errors in red.items()):
        raise Stop("red_on_main")
    return {"delivery": delivery, "slot": slot, "tests": tests}


def decide(root: Path, state_dir: Path, project_id: str, pr: int, head: str, now: datetime) -> Dict[str, Any]:
    """``would_repair`` with the red tests and the slot, or one stop with where to go on. Writes nothing in the state directory."""
    try:
        return {"result": "would_repair", "pr": pr, "head": head, **_examined(root, state_dir, project_id, pr, head, now)}
    except Exception as exc:  # an answer that is not understood is a stop too
        why = getattr(exc, "code", None) or type(exc).__name__  # never its text
        stop = exc if isinstance(exc, Stop) else Stop("unmeasured", why, getattr(exc, "filename", None) or "")
    return {"result": stop.code, "pr": pr, "head": head, "why": stop.why, "next": stop.go_on or NEXT[stop.code].format(pr=pr)}


def view(root: Path, state_dir: Path, project_id: str, now: datetime) -> Dict[str, Any]:
    """What a T0 has to look at, oldest first; ``count`` is None when it is not measured, never zero.
    The switch is an approved row with ``1``; a setting that the registry does not know is off."""
    status, why, heads = "switch_off", "", None
    items: List[Dict[str, Any]] = []
    claims: Dict[str, Claim] = {}
    try:
        claims = read(state_dir, project_id)
        if SWITCH in config_registry.CONFIG_REGISTRY and config_store_db.read_approved(state_dir, project_id, SWITCH) == "1":
            data = _snapshot(root)
            ends = _published(state_dir, project_id)
            today = any(at[:10] == now.strftime("%Y-%m-%d") for one in ends.values() for _, at in one)
            if not ends or not data["complete"] or (today and not data["prs"]):
                raise Stop("unmeasured", "snapshot_incomplete" if ends else "no_published_head")
            for number, row in data["prs"].items():
                head = row["head"]
                run = _ended_run(row) if head in ends else None
                if not run or run["conclusion"] != "failure" or any(one.head == head for one in claims.values()):
                    continue
                if now - _end_of(run) >= GRACE:
                    go_on = f"vnx ci-repair decide {number} --head {head}"
                    items.append({"state": "never_started", "pr": int(number), "head": head, "since": run["ended_at"], "next": go_on})
            heads = {int(number): row["head"] for number, row in data["prs"].items()}
            status = "measured"
    except Exception as exc:  # shown as unmeasured
        status, why = "unmeasured", getattr(exc, "why", "") or type(exc).__name__
    for one in claims.values():
        # an ended round asks for a T0 unless it is green, until its pull request is known to be closed or further on
        asks = one.code != "green" and (heads is None or heads.get(one.pr) == (one.new_head or one.head))
        if one.state not in ("ended", "given_back") or (one.state == "ended" and asks):
            items.append({**one._asdict(), "next": str(state_dir / RECORD)})
    items.sort(key=itemgetter("since"))  # one form of time, so the text sorts as the time
    return {"status": status, "why": why, "count": None if status == "unmeasured" else len(items), "items": items}
