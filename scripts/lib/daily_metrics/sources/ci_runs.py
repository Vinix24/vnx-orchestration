"""ADR-097 append-only attempt observations. Called once per nightly window.

No collect(ctx): these records are not ADR-063 merged-PR aggregate metrics.
Readers must take a shared flock on the ledger; writers hold EX across validation,
deduplication and all short writes. A failed/partial line blocks later appends.
"""
import fcntl
import json
import math
import os
import re
from datetime import timedelta
from pathlib import Path

from daily_metrics import days
from daily_metrics.github_fetch import RunReader, RunReadFailure, parse_timestamp
from daily_metrics.sources.ci_junit import STOP_REASONS, JUnitReader
from health_beacon import HealthBeacon
from vnx_paths import resolve_central_data_dir

FIELDS = ("wall_seconds", "queue_seconds", "critical_path_job", "conclusion", "failed_tests", "retry_pass_tests")
COMMON = {"source_missing", "source_invalid", "rate_limited", "call_budget_exhausted", "local_gate_unmapped"}
TEST_REASONS = {"junit_not_configured", "junit_artifact_missing", "junit_unreadable", "junit_attempt_unverified"}
CONCLUSIONS = {"success", "failure", "neutral", "cancelled", "skipped", "timed_out", "action_required", "stale", "startup_failure"}
STATUSES = {"completed", "queued", "in_progress", "requested", "waiting", "pending"}
EVENTS = {"pull_request", "push", "schedule", "workflow_dispatch"}
REPOSITORY = r"[A-Za-z0-9][\w.-]*/[A-Za-z0-9_][\w.-]*"
# GitHub allows reruns for 30 days after creation:
# https://docs.github.com/en/actions/managing-workflow-runs-and-deployments/managing-workflow-runs/re-running-workflows-and-jobs
RERUN_HORIZON_DAYS = 30
# Test reasons a later night can still resolve (a failed read); absence and unverified are final.
OPEN_TEST_REASONS = {"source_missing", "source_invalid", "junit_unreadable", "retry_history_unavailable"}
REASON_PRIORITY = ("rate_limited", "call_budget_exhausted", "source_invalid", "source_missing")

# ADR-097 section 1 amendment (M9): only a record that says gate == "local" may carry a
# string invocation key as run_id and a null run_attempt. A GitHub record stays strict.
LOCAL_GATE = "local"

def positive(value):
    return type(value) is int and value > 0

def identity(record):
    return tuple(record[k] for k in ("repository", "project_id", "run_id", "run_attempt"))

def actions_open(record):
    return record.get("pr_id_unknown_reason") == "source_invalid" or any(
        record[name]["unknown_reason"] is not None for name in FIELDS[:4])

def retryable(record):
    """Validated observations with unresolved Actions or JUnit evidence are not final."""
    return actions_open(record) or any(
        record[name]["unknown_reason"] in OPEN_TEST_REASONS for name in FIELDS[4:])

def supersedes(new, old):
    """A successor never loses a known field, and an unresolved one must add evidence."""
    had = {name for name in FIELDS if old[name]["value"] is not None}
    has = {name for name in FIELDS if new[name]["value"] is not None}
    if new.get("gate") == LOCAL_GATE and old.get("gate") == LOCAL_GATE:
        # Local records always keep queue/critical path unknown, so actions_open never clears:
        # the successor is accepted exactly when its known fields strictly extend the old ones.
        return had < has
    if not retryable(old) or not had <= has:
        return False
    return not retryable(new) or (not actions_open(new) and (actions_open(old) or had < has))

def validate_record(record):
    """Strict ci_run/1 validation, including every wrapper; raises ValueError."""
    if record.get("schema") != "ci_run/1":
        raise ValueError("unsupported ci_run schema")
    resolve_central_data_dir(record.get("project_id"))
    if not re.fullmatch(REPOSITORY, str(record.get("repository", ""))):
        raise ValueError("invalid repository")
    gate = record.get("gate")
    if gate not in (None, "github", LOCAL_GATE):
        raise ValueError("unknown gate")
    if gate == LOCAL_GATE:
        key = record.get("run_id")
        if (not isinstance(key, str) or not key.strip() or record.get("run_attempt") is not None
                or record.get("run_attempt_unknown_reason") != "local_gate_unmapped"):
            raise ValueError("unresolved local gate identity")
    elif not all(positive(record.get(k)) for k in ("run_id", "run_attempt")):
        raise ValueError("unresolved attempt identity")
    if record.get("pr_id") is None:
        if record.get("pr_id_unknown_reason") not in {"source_missing", "source_invalid"}:
            raise ValueError("unexplained missing PR identity")
    elif not positive(record["pr_id"]) or record.get("pr_id_unknown_reason") is not None:
        raise ValueError("invalid PR identity")
    if not re.fullmatch(r"[0-9a-f]{40}", str(record.get("head_sha", ""))):
        raise ValueError("invalid head_sha")
    start = parse_timestamp(record.get("run_started_at"))
    if (start is None or record.get("day") != start.date().isoformat()
            or parse_timestamp(record.get("collected_at")) is None
            or record.get("event") != "pull_request" or record.get("status") != "completed"):
        raise ValueError("invalid attempt population/time")
    for name in FIELDS:
        field = record.get(name)
        if not isinstance(field, dict) or set(field) != {"value", "source", "unknown_reason"}:
            raise ValueError(f"invalid wrapper: {name}")
        value, reason = field["value"], field["unknown_reason"]
        allowed = COMMON | (TEST_REASONS if name in FIELDS[4:] else set())
        if name == "retry_pass_tests":
            allowed = allowed | {"retry_history_unavailable"}
        if not isinstance(field["source"], str) or not field["source"].strip():
            raise ValueError(f"missing source: {name}")
        if value is None:
            valid = isinstance(reason, str) and reason in allowed
        elif reason is not None:
            valid = False
        elif name.endswith("seconds"):
            valid = type(value) in (int, float) and math.isfinite(value) and value >= 0
        elif name == "conclusion":
            valid = isinstance(value, str) and value in CONCLUSIONS
        elif name == "critical_path_job":
            valid = (isinstance(value, dict) and positive(value.get("id"))
                     and isinstance(value.get("name"), str) and bool(value["name"]))
        else:
            valid = isinstance(value, list) and all(isinstance(v, str) and v for v in value) and value == sorted(set(value))
        if not valid:
            raise ValueError(f"invalid field: {name}")
    json.dumps(record, allow_nan=False)

def append_records(path, records):
    """Append at most one complete successor per unresolved identity under the ledger flock."""
    for record in records:
        validate_record(record)
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_APPEND | os.O_NOFOLLOW, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        seen = {}
        with os.fdopen(os.dup(fd), "r", encoding="utf-8") as source:
            for line in source:
                if not line.endswith("\n"):
                    raise ValueError("partial ci_run line")
                existing = json.loads(line)
                validate_record(existing)
                key = identity(existing)
                if key not in seen or supersedes(existing, seen[key]):
                    seen[key] = existing
        written = 0
        for record in records:
            key = identity(record)
            if key in seen and not supersedes(record, seen[key]):
                continue
            data = (json.dumps(record, allow_nan=False, separators=(",", ":")) + "\n").encode()
            append_line(fd, data)
            seen[key] = record
            written += 1
        return written
    finally:
        os.close(fd)

def append_line(fd, data):
    """Roll back only this uncommitted tail on I/O failure, while holding EX."""
    offset = os.lseek(fd, 0, os.SEEK_END)
    try:
        while data:
            count = os.write(fd, data)
            if count <= 0:
                raise OSError("ci_run short write made no progress")
            data = data[count:]
        os.fsync(fd)
    except OSError:
        os.ftruncate(fd, offset)
        os.fsync(fd)
        raise

def existing_records(path):
    """Shared-lock snapshot: complete Actions evidence supersedes unknowns, never regresses."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return {}  # No ledger yet is a new collection, not missing GitHub evidence.
    with os.fdopen(fd, "r", encoding="utf-8") as source:
        fcntl.flock(fd, fcntl.LOCK_SH)
        records = {}
        for line in source:
            if not line.endswith("\n"):
                raise ValueError("partial ci_run line")
            record = json.loads(line)
            validate_record(record)
            key = identity(record)
            if key not in records or supersedes(record, records[key]):
                records[key] = record
        return records

def wrapper(source, value=None, reason=None):
    return {"value": value, "source": source, "unknown_reason": reason}

def elapsed(start, end):
    if start in (None, "") or end in (None, ""):
        return None, "source_missing"
    first, last = parse_timestamp(start), parse_timestamp(end)
    if first is None or last is None or last < first:
        return None, "source_invalid"
    return (last - first).total_seconds(), None

def carried_over(row, job):
    """True only on full proof: a rerun made this job anew, but it ran before the rerun began."""
    attempt = row.get("run_attempt")
    if not positive(attempt) or attempt == 1:
        return False
    stamps = [parse_timestamp(value) for value in (row.get("run_started_at"), job.get("created_at"),
                                                   job.get("started_at"), job.get("completed_at"))]
    if any(stamp is None for stamp in stamps):
        return False
    begun, created, started, completed = stamps
    return created >= begun and started <= completed <= begun

def job_fields(row, jobs, source, error):
    starts, terminal, qerror, cerror = [], [], error, error
    for job in jobs:
        conclusion = job.get("conclusion")
        valid_conclusion = isinstance(conclusion, str) and conclusion in CONCLUSIONS
        if not valid_conclusion:
            qerror = cerror = "source_missing" if conclusion in (None, "") else "source_invalid"
        if carried_over(row, job):
            continue  # Its times belong to an earlier attempt, not to this one.
        start = job.get("started_at")
        if conclusion == "skipped" and start in (None, ""):
            continue
        seconds, reason = elapsed(row.get("run_started_at"), start)
        if reason:
            qerror = reason
        else:
            starts.append(seconds)
        if conclusion == "skipped":
            continue
        duration, reason = elapsed(start, job.get("completed_at"))
        if reason or not positive(job.get("id")) or not isinstance(job.get("name"), str) or not job["name"]:
            cerror = reason or "source_invalid"
        else:
            terminal.append((parse_timestamp(job["completed_at"]), duration, -job["id"], job))
    queue = wrapper(source, reason=qerror or (None if starts else "source_missing"))
    critical = wrapper(source, reason=cerror or (None if terminal else "source_missing"))
    if queue["unknown_reason"] is None:
        queue["value"] = min(starts)
    if critical["unknown_reason"] is None:
        chosen = max(terminal, key=lambda item: item[:3])[3]
        critical["value"] = {"id": chosen["id"], "name": chosen["name"]}
    return queue, critical

def make_record(project, repo, row, now, source, jobs, error, artifact, tests=None):
    prs = row.get("pull_requests")
    pr = prs[0].get("number") if isinstance(prs, list) and len(prs) == 1 and isinstance(prs[0], dict) else None
    pr_reason = None if positive(pr) else "source_missing" if prs in (None, []) else "source_invalid"
    start = parse_timestamp(row.get("run_started_at"))
    record = dict(schema="ci_run/1", project_id=project, repository=repo,
                  pr_id=pr if positive(pr) else None, pr_id_unknown_reason=pr_reason,
                  head_sha=row.get("head_sha"), run_id=row.get("id"),
                  run_attempt=row.get("run_attempt"), event=row.get("event"), status=row.get("status"),
                  run_started_at=row.get("run_started_at"), day=start.date().isoformat() if start else None,
                  collected_at=now.isoformat())
    wall, reason = elapsed(row.get("run_started_at"), row.get("updated_at"))
    record["wall_seconds"] = wrapper(source + " timestamps", wall, reason)
    value = row.get("conclusion")
    known = isinstance(value, str) and value in CONCLUSIONS
    record["conclusion"] = wrapper(source + " conclusion", value if known else None,
                                    None if known else "source_missing" if value in (None, "") else "source_invalid")
    record["queue_seconds"], record["critical_path_job"] = job_fields(row, jobs, source + "/jobs", error)
    if tests is None:  # No artifact name, or the attempt was not readable enough to look.
        unread = wrapper(source + f" artifact={artifact!r} not read",
                         reason=(error or "source_missing") if artifact else "junit_not_configured")
        tests = unread, dict(unread)
    record["failed_tests"], record["retry_pass_tests"] = tests
    if error in STOP_REASONS:
        for name in FIELDS:
            record[name] = wrapper(record[name]["source"], reason=error)
    validate_record(record)
    return record

def note_failure(issues, skipped, run_id, attempt, reason, detail):
    """Record one attempt's failed read: an unusable answer once as unreadable, all else as an issue.

    Only the exact ``source_invalid`` (GitHub answered, the answer cannot be used) may be set
    aside, and ``summarize`` bounds how many. Every other reason stays a blocking issue.
    """
    if reason != "source_invalid":
        issues.append(f"{reason}: {detail}")
        skipped.append({"run_id": run_id, "run_attempt": attempt, "reason": reason})
    elif not any((s["run_id"], s["run_attempt"], s["reason"]) == (run_id, attempt, reason) for s in skipped):
        skipped.append({"run_id": run_id, "run_attempt": attempt, "reason": reason, "detail": detail})

def note_record(issues, skipped, record, source):
    """Name the Actions fields of a written record that stayed unknown."""
    refused = {name: record[name]["unknown_reason"] for name in FIELDS[:4]}
    if record["pr_id_unknown_reason"] == "source_invalid":
        refused["pr_id"] = "source_invalid"
    for reason in REASON_PRIORITY:
        names = [name for name, value in refused.items() if value == reason]
        if names and reason == "source_invalid":
            note_failure(issues, skipped, record["run_id"], record["run_attempt"], reason,
                         f"{source}: {', '.join(names)}")
        elif names:
            issues.append(f"{reason}: {source}")

def summarize(issues, skipped, stopped, max_unreadable):
    """Coverage fields of the beacon; more unreadable attempts than the limit is a blocking issue."""
    unreadable = [{"run_id": s["run_id"], "run_attempt": s["run_attempt"]}
                  for s in skipped if s["reason"] == "source_invalid"]
    if len(unreadable) > max_unreadable:
        issues.append(f"source_invalid: {len(unreadable)} unreadable attempts exceed "
                      f"VNX_CI_RUNS_MAX_UNREADABLE={max_unreadable}")
    reasons = ({issue.split(":", 1)[0] for issue in issues} | {stopped}
               | {s["reason"] for s in skipped if s["reason"] != "source_invalid"})
    return dict(coverage="incomplete" if issues or unreadable else "complete", issues=issues,
                skipped_attempts=skipped, unreadable_count=len(unreadable),
                unreadable_attempts=unreadable, max_unreadable=max_unreadable,
                reason=next((reason for reason in REASON_PRIORITY if reason in reasons), None))

def discover_attempts(reader, project, repo, rows, first, last, workflows, issues, skipped, existing):
    """Yield attempts individually so each job read precedes the next attempt read."""
    for row in rows:
        event, status = row.get("event"), row.get("status")
        if not isinstance(event, str) or event not in EVENTS or not isinstance(status, str) or status not in STATUSES:
            issues.append(f"source_invalid: population run {row.get('id')}")
            continue
        if event in {"push", "schedule", "workflow_dispatch"}:
            continue
        if workflows and (not isinstance(row.get("name"), str) or not row["name"]):
            issues.append(f"source_missing: workflow run {row.get('id')}")
            continue
        if workflows and row["name"] not in workflows:
            continue
        start, count = parse_timestamp(row.get("run_started_at")), row.get("run_attempt")
        if start is None or not positive(count):
            issues.append(f"source_invalid: attempt identity run {row['id']}")
            continue
        updated = parse_timestamp(row.get("updated_at"))
        if start.date() < first and (count == 1 or (updated is not None and updated.date() < first)):
            continue
        for number in range(1, count + 1):
            saved = existing.get((repo, project, row["id"], number))
            if saved is not None:
                if saved["head_sha"] != row.get("head_sha"):
                    issues.append(f"source_invalid: stored head contradicts run {row['id']}")
                    continue
                if not retryable(saved):
                    if first.isoformat() <= saved["day"] <= last.isoformat():
                        yield saved, None, None
                    continue
            source = f"repos/{repo}/actions/runs/{row['id']}/attempts/{number}"
            read_error = None
            try:
                attempt = reader.read(["api", source])
            except RunReadFailure as exc:
                read_error = str(exc)
                note_failure(issues, skipped, row["id"], number, read_error, source)
                # Only the latest listing has attempt-specific envelope evidence.
                if number != count:
                    continue
                attempt = row
                source += " (envelope from latest run listing)"
            repository = attempt.get("repository")
            if (attempt.get("id") != row["id"] or attempt.get("run_attempt") != number
                    or attempt.get("head_sha") != row.get("head_sha")
                    or not isinstance(repository, dict) or repository.get("full_name") != repo
                    or attempt.get("event") != "pull_request"
                    or not isinstance(attempt.get("status"), str) or attempt["status"] not in STATUSES):
                note_failure(issues, skipped, row["id"], number, "source_invalid",
                             f"contradictory attempt {source}")
                continue
            stamp = parse_timestamp(attempt.get("run_started_at"))
            if stamp is None:
                note_failure(issues, skipped, row["id"], number, "source_invalid",
                             f"attempt timestamp {source}")
            elif attempt["status"] == "completed" and first <= stamp.date() <= last:
                yield attempt, source, read_error

def resolve_pr(reader, repo, row, known):
    """Use commit-associated PRs only with an exact head SHA; refuse ambiguous/partial reads."""
    if row.get("pull_requests") not in (None, []):
        return row
    sha = row.get("head_sha")
    if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise RunReadFailure("source_invalid")
    if sha in known:
        return dict(row, pull_requests=list(known[sha]))
    matches, page = {}, 1
    while True:
        data = reader.read(["api", f"repos/{repo}/commits/{sha}/pulls?per_page=100&page={page}",
                            "--jq", "{pull_requests: .}"])
        batch = data.get("pull_requests")
        if not isinstance(batch, list) or len(batch) > 100:
            raise RunReadFailure("source_invalid")
        for pr in batch:
            if not isinstance(pr, dict) or not positive(pr.get("number")) or not isinstance(pr.get("head"), dict):
                raise RunReadFailure("source_invalid")
            if not re.fullmatch(r"[0-9a-f]{40}", str(pr["head"].get("sha", ""))):
                raise RunReadFailure("source_invalid")
            if pr["head"].get("sha") == sha:
                matches[pr["number"]] = {"number": pr["number"]}
        if len(batch) < 100:
            if len(matches) > 1:
                raise RunReadFailure("source_invalid")
            known[sha] = list(matches.values())  # Only a complete answer is kept, never a failed read.
            return dict(row, pull_requests=list(known[sha]))
        page += 1

def read_tests(junit, row):
    """``(test wrappers or None, stop reason or None)``; only a budget or rate stop is raised."""
    if junit is None:
        return None, None
    try:
        return junit.fields(row), None
    except RunReadFailure as exc:
        return None, str(exc)

def unknown_tests(record):
    """Beacon evidence for each configured test field that stayed unknown."""
    return [{"run_id": record["run_id"], "run_attempt": record["run_attempt"], "field": name,
             "reason": record[name]["unknown_reason"]} for name in FIELDS[4:]
            if record[name]["unknown_reason"] not in (None, "junit_not_configured")]

def write_runs(project_id, from_day, to_day, *, now, project_root, state_dir=None,
               max_calls=1000, workflows="", artifact="", runner=None, max_unreadable=5):
    """Collect a settled window with one budget. Return coverage and persist its beacon."""
    if type(max_unreadable) is not int or max_unreadable < 0:
        raise ValueError("VNX_CI_RUNS_MAX_UNREADABLE must be an integer >= 0")
    central = resolve_central_data_dir(project_id)
    state = Path(state_dir) if state_dir is not None else central / "state"
    if now.utcoffset() is None or from_day > to_day or not days.is_settled(to_day, now):
        raise ValueError("ci_runs requires an aware clock and settled UTC days")
    reader = RunReader(project_root, max_calls, runner)
    existing = existing_records(state / "ci_runs.ndjson")
    issues, records, skipped = [], [], []
    info = reader.read(["repo", "view", "--json", "nameWithOwner,createdAt"])
    repo, created = info.get("nameWithOwner"), parse_timestamp(info.get("createdAt"))
    if not isinstance(repo, str) or not re.fullmatch(REPOSITORY, repo):
        raise ValueError("unresolved repository")
    if created is None:
        raise ValueError("unresolved repository creation time")
    lower = max(created, parse_timestamp(f"{from_day}T00:00:00Z") - timedelta(days=RERUN_HORIZON_DAYS))
    reserve = max(0, max_calls - max(2, max_calls // 3))
    rows, error = reader.runs(repo, lower, parse_timestamp(f"{to_day}T23:59:59Z"), reserve=reserve)
    if error:
        issues.append(error)
    attempts = discover_attempts(reader, project_id, repo, rows, from_day, to_day,
                                 {name.strip() for name in workflows.split(",") if name.strip()}, issues, skipped, existing)
    junit = JUnitReader(reader, repo, project_id, artifact, existing) if artifact else None
    identified, junit_unknown, known = 0, [], {}  # known: PRs per commit, this night only.
    for row, source, read_error in attempts:
        identified += 1
        if source is None:
            continue  # Already validated in the ledger, which append_records rechecks under EX.
        endpoint = f"repos/{repo}/actions/runs/{row['id']}/attempts/{row['run_attempt']}/jobs"
        calls = reader.calls
        jobs, error = reader.pages(endpoint, "jobs")
        # A failed call or a new reason; a stopped reader only repeats the reason already noted.
        if error and (reader.calls > calls or error != read_error):
            note_failure(issues, skipped, row["id"], row["run_attempt"], error, endpoint)
        try:
            if not read_error and not error:
                row = resolve_pr(reader, repo, row, known)
        except RunReadFailure as exc:
            error = str(exc)
            note_failure(issues, skipped, row["id"], row["run_attempt"], error, f"{source}: PR association")
            if error not in STOP_REASONS:
                continue
        tests, stop = read_tests(None if read_error or error in STOP_REASONS else junit, row)
        if stop:
            error = stop
            note_failure(issues, skipped, row["id"], row["run_attempt"], stop, f"{source}: JUnit")
        try:
            record = make_record(project_id, repo, row, now, source, jobs, read_error or error, artifact, tests)
            if read_error:
                for name in FIELDS if artifact else FIELDS[:4]:
                    record[name] = wrapper(record[name]["source"], reason=read_error)
            records.append(record)
            junit_unknown.extend(unknown_tests(record))
            note_record(issues, skipped, record, source)
        except ValueError as exc:
            note_failure(issues, skipped, row["id"], row["run_attempt"], "source_invalid", f"{source}: {exc}")
    result = dict(project_id=project_id, identified_attempts=identified,
                  range=[from_day.isoformat(), to_day.isoformat()], calls=reader.calls,
                  budget=max_calls, junit_unknown=junit_unknown,
                  **summarize(issues, skipped, reader.stopped, max_unreadable))
    result["population_total"] = identified if result["coverage"] == "complete" else None
    result["written"] = append_records(state / "ci_runs.ndjson", records)
    HealthBeacon(state.parent, "ci_runs", 36 * 3600).heartbeat_strict("fail" if result["reason"] else "ok", result)
    return result
