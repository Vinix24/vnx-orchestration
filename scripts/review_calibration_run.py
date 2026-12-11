#!/usr/bin/env python3
"""Isolated calibration runs of locked cases on a seat (ADR-103).

``run-one`` runs one case, ``run-set`` every case for the given seats and repeats. Each verifies
the set, builds a throwaway repository holding only the case commit and its history, and goes
through ``bounded_call``: claim the item for this month, reserve budget (paid seats), call, append
the attempt to ``<state dir>/review_calibration/runs.ndjson``. It writes no gate request or PR.

An item is ``pending`` (no claim), ``claimed`` (a live process holds it), ``done`` (the claim names
its result) or ``held_unknown`` (a claim without a result: the call may have been billed, so only
``run-set --release <claim> --reason <text>`` frees it).

Seats: ``deepseek-flash`` (paid) and stubs. A stub answers from ``--stub-response``:
``{"answer": str, "model": str, "tokens": {...}}`` or
``{"error": "timeout|quota_refused|budget_refused|provider_error"}``.

Exit 0: every attempt has a record, whatever its outcome. Exit 1: something was refused before its
call. Exit 2: internal error. stderr carries reason codes only.
"""
from __future__ import annotations

import argparse
import contextlib
import fcntl
import hashlib
import importlib.util
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS))
sys.path.insert(0, str(SCRIPTS / "lib"))
import review_calibration_set as rcs  # noqa: E402
import cost_ledger  # noqa: E402
import paid_lane_budget  # noqa: E402
import provider_costs  # noqa: E402
import vnx_paths  # noqa: E402
from atomic_io import atomic_write_json  # noqa: E402
from codex_parser import extract_verdict_block  # noqa: E402
from gate_lane_contract import VERDICT_CONTRACT, canonical_review_verdict  # noqa: E402
from gate_prompt import build_review_prompt  # noqa: E402

STUB_SEAT = re.compile(r"stub(-[a-z0-9]+)*")
CALL_ERRORS = ("timeout", "quota_refused", "budget_refused", "provider_error")
SEVERITIES = ("error", "warning", "info")
# seat -> (provider, model, maximum expected USD of one review; the 28-10 runs peaked at 0.97)
PAID_SEATS = {"deepseek-flash": ("deepseek-harness", "deepseek-flash", 1.00)}
HEADROOM_USD = 1.0  # calibration stops this far below the day ceiling, which production shares
RELEASING = ("budget_refused", "quota_refused")  # nothing was reviewed: the item is pending again
USAGE_FIELDS = ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens", "output_tokens")
STATES = ("pending", "claimed", "done", "held_unknown")


class Refused(Exception):
    """Refused before a call; the message is a reason code, never case or provider text."""


def load_guards():
    """(secret_patterns, private_names module, names). Either guard missing refuses the run."""
    try:
        import secret_patterns
        spec = importlib.util.spec_from_file_location("vnx_private_names", SCRIPTS / "ci" / "private_names.py")
        guard = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(guard)
        listed = os.environ.get("VNX_PRIVATE_NAMES_FILE") or guard.DEFAULT_LIST
        names = guard.load_names(Path(os.path.expanduser(listed)))
    except Exception as exc:
        raise Refused(f"guard_unavailable ({type(exc).__name__})") from None
    if not names:  # an empty list guards nothing
        raise Refused("guard_unavailable (no names listed)")
    return secret_patterns, guard, names


class ItemTaken(Refused):
    """The item already has a claim this month."""


def load_set(root: Path, base: str) -> tuple:
    """(cases, dataset digest) from a set that verifies; drift refuses."""
    try:
        rcs.verify(root, base)
        vdir = root / rcs.SET_DIR / f"v{rcs._current(root)}"
        cases, lock = rcs._load(vdir / "cases.json"), rcs._load(vdir / "lock.json")
    except rcs.SetError:
        raise Refused("set_drift") from None
    dataset = rcs.make_lock(0, cases)["set_digest"]  # over the cases used below
    if dataset != lock.get("set_digest"):
        raise Refused("set_drift")
    for case in cases:
        if not re.fullmatch(r"[0-9a-f]{40}", str(case.get("sha"))):
            raise Refused("case_sha_invalid")
        if not re.fullmatch(r"[A-Za-z0-9_-]+", str(case.get("id"))):  # it becomes part of a file name
            raise Refused("case_id_invalid")
    return cases, dataset


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True)
    if proc.returncode != 0:
        raise Refused(f"git_{args[0].replace('-', '_')}_failed")
    return proc.stdout.decode("utf-8", "replace")


def build_checkout(root: Path, sha: str, target: Path) -> None:
    """A repository with the commit and its ancestry only: no other ref, no remote."""
    target.mkdir()
    _git(target, "init", "-q")
    _git(target, "fetch", "-q", "--no-tags", root.resolve().as_uri(), sha)
    _git(target, "checkout", "-q", "--detach", sha)
    (target / ".git" / "FETCH_HEAD").unlink(missing_ok=True)  # it names the source path


def build_prompt(sha: str, diff: str) -> str:
    """The same gate prompt for every seat, under a label that names no PR or branch."""
    try:
        return build_review_prompt(gate_name="reviewer", pr=f"rv-{sha[:8]}", diff_text=diff,
                                   verdict_contract=VERDICT_CONTRACT, max_chars=0, agentic=True)
    except Exception as exc:
        raise Refused(f"prompt_unbuildable ({type(exc).__name__})") from None


def check_diff(diff: str, guards: tuple) -> None:
    secrets_mod, guard, names = guards
    if not diff.strip():
        raise Refused("empty_diff")
    if hits := secrets_mod.find(diff):
        raise Refused(f"secret_in_diff ({', '.join(hits)})")
    if guard.scan_text("diff", diff, names):
        raise Refused("private_name_in_diff")


def call_seat(seat: str, prompt: str, *, cwd: Path, env: dict, stub_response: Path) -> dict:
    """The seat adapter. Only ``bounded_call`` calls it: a direct call has no claim and no budget."""
    if seat in PAID_SEATS:
        return _call_harness(PAID_SEATS[seat][1], prompt, cwd, env)
    if not STUB_SEAT.fullmatch(seat):
        raise Refused("seat_not_supported")
    try:
        reply = json.loads(Path(stub_response).read_text(encoding="utf-8"))
    except (OSError, TypeError, ValueError):
        raise Refused("stub_response_unreadable") from None
    if not isinstance(reply, dict):
        raise Refused("stub_response_unreadable")
    return reply


@contextlib.contextmanager
def _pinned_environ(env: dict):
    """The spawn writes its events from this process: point that at the throwaway store too."""
    keys = ("VNX_DATA_DIR", "VNX_DATA_DIR_EXPLICIT", "VNX_STATE_DIR")
    before = {k: os.environ.get(k) for k in keys}
    os.environ.update({k: env[k] for k in keys})
    try:
        yield
    finally:
        for key, value in before.items():
            os.environ.pop(key, None)
            if value is not None:
                os.environ[key] = value


def _call_harness(model: str, prompt: str, cwd: Path, env: dict) -> dict:
    """One review-scoped DeepSeek harness call. A spawn that never started raises ``Refused``."""
    import provider_switch
    from claude_gate_lane import _completion_causes, final_answer
    from provider_spawns import deepseek_harness_spawn
    try:
        with _pinned_environ(env):
            result = deepseek_harness_spawn.spawn_deepseek_harness(
                prompt, model, f"calibration-{uuid.uuid4().hex[:12]}", "T3", cwd=cwd, extra_env=env,
                role="review-gate", total_deadline=900.0)
    except provider_switch.ProviderDisabledError:
        raise Refused("seat_provider_disabled") from None
    if result.spawn_refused:
        raise Refused("seat_spawn_refused")
    reply = {"model": result.model, "tokens": result.token_usage or (result.completion or {}).get("usage")}
    if result.timed_out:
        return {**reply, "error": "timeout"}
    if result.returncode != 0 or _completion_causes(result.completion):
        return {**reply, "error": "provider_error"}
    return {**reply, "answer": final_answer(result)}


def classify(reply: dict) -> tuple:
    """(outcome, reason, verdict, findings); only ``completed`` has a verdict and findings."""
    if (error := reply.get("error")) is not None:
        known = error in CALL_ERRORS
        return (error if known else "provider_error"), (None if known else "unknown_error"), None, None
    answer = reply.get("answer")
    if answer is None or (isinstance(answer, str) and not answer.strip()):
        return "empty", None, None, None
    if not isinstance(answer, str):
        return "malformed", "answer_not_text", None, None
    block = extract_verdict_block(answer)
    if not block:
        return "malformed", "no_verdict", None, None
    verdict = canonical_review_verdict(block.get("verdict"))
    if verdict == "blocked":  # the seat did not review: not a miss
        return "provider_error", "reviewer_blocked", None, None
    findings = block.get("findings")
    if not isinstance(findings, list) or not all(
            isinstance(f, dict) and isinstance(f.get("message"), str) and f["message"].strip() for f in findings):
        return "malformed", "bad_findings", None, None
    return "completed", None, verdict, findings


def redact(text: str, guards: tuple, checkout: Path) -> str:
    secrets_mod, _, names = guards
    for path in (str(checkout.resolve()), str(checkout)):
        text = text.replace(path + os.sep, "").replace(path, ".")
    text = secrets_mod.mask(text.replace(str(Path.home()), "~"))
    for _, pattern in names:
        text = pattern.sub("<private>", text)
    return text


def clean_finding(finding: dict, guards: tuple, checkout: Path) -> dict:
    severity, path, line = finding.get("severity"), finding.get("file_path"), finding.get("line")
    return {"severity": severity if severity in SEVERITIES else "unknown",
            "message": redact(finding["message"], guards, checkout),
            "file_path": redact(path, guards, checkout) if isinstance(path, str) else "",
            "line": line if type(line) is int else 0}


def reply_fields(reply: dict, guards: tuple, checkout: Path) -> dict:
    """Outcome, reported model, tokens and, for ``completed``, the redacted findings."""
    outcome, reason, verdict, findings = classify(reply)
    model, tokens = reply.get("model"), reply.get("tokens")
    counts = {redact(str(k), guards, checkout): v for k, v in tokens.items()
              if type(v) is int} if isinstance(tokens, dict) else {}
    fields = {"outcome": outcome, "reason": reason, "tokens": counts or None,
              "model": redact(model, guards, checkout) if isinstance(model, str) else None}
    if outcome == "completed":
        fields["verdict"] = verdict
        fields["findings"] = [clean_finding(f, guards, checkout) for f in findings]
    return fields


def append_record(path: Path, record: dict) -> None:
    """Append one fsynced line under a lock on the ledger itself; a failed write is cut off again."""
    data = (json.dumps(record, allow_nan=False) + "\n").encode("utf-8")
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_APPEND | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        size = os.fstat(fd).st_size
        if size and os.pread(fd, 1, size - 1) != b"\n":
            data = b"\n" + data
        try:
            while data:
                data = data[os.write(fd, data):]
            os.fsync(fd)
        except OSError:
            os.ftruncate(fd, size)
            raise
    finally:
        os.close(fd)


@contextlib.contextmanager
def _claims_lock(claims: Path):
    claims.mkdir(parents=True, exist_ok=True)
    fd = os.open(claims / ".lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def claim_name(dataset: str, month: str, case_id: str, seat: str, repeat: int) -> str:
    return f"{month}.{case_id}.{seat}.r{repeat}.{dataset}"


def claim_state(path: Path) -> tuple:
    """(item state, outcome). The owner holds an flock on its claim for as long as it lives."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return "pending", None
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return "claimed", None
        try:  # by path, after the lock: the owner may have replaced the file with its result
            data = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return "pending", None
        except ValueError:
            return "held_unknown", None
    finally:
        os.close(fd)
    if isinstance(data, dict) and isinstance(data.get("result_id"), str) and data["result_id"]:
        return "done", data.get("outcome")
    return "held_unknown", None


def take_claim(claims: Path, name: str) -> int:
    """Create the claim with O_EXCL and return its locked descriptor."""
    with _claims_lock(claims):
        try:
            fd = os.open(claims / name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            raise ItemTaken(f"item_{claim_state(claims / name)[0]}") from None
        fcntl.flock(fd, fcntl.LOCK_EX)
        os.fsync(fd)
        dir_fd = os.open(claims, os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    return fd


def reserve(seat: str, state_dir: Path, claim: str) -> tuple:
    """(reservation or None, budget refusal code or None); a stub seat costs nothing."""
    if seat not in PAID_SEATS:
        return None, None
    from providers import provider_registry
    provider, model, bound = PAID_SEATS[seat]
    section = provider_costs.registry_key_for_provider(provider)
    version = provider_registry.resolve_price_versions(section, model)[-1].date or "undated"
    run_id = cost_ledger.run_id_for(vnx_paths.project_id_from_state_dir(state_dir), "review_calibration",
                                    f"{claim}.{uuid.uuid4().hex}", 1)  # the line names its item
    try:
        return cost_ledger.reserve_run(
            run_id, provider=provider, model=model, bound_usd=bound, price_version=version,
            ledger_path=paid_lane_budget.cost_ledger_path(state_dir), headroom_usd=HEADROOM_USD), None
    except cost_ledger.BudgetRefused as exc:
        return None, str(exc).split(":")[0]


def settle(held: dict, state_dir: Path, cost: float) -> None:
    try:
        cost_ledger.settle_run(held["run_id"], held["record_id"], cost,
                               ledger_path=paid_lane_budget.cost_ledger_path(state_dir))
    except (cost_ledger.CostLedgerRefusal, OSError) as exc:
        print(f"WARNING: reservation_kept_at_maximum ({type(exc).__name__})", file=sys.stderr)


def measured_cost(held: dict, record: dict):
    """The cost of an answered call with known usage, else None: the reservation then stays."""
    tokens = record.get("tokens") or {}
    counts = [tokens.get(k, -1) for k in USAGE_FIELDS]
    if record["outcome"] not in ("completed", "malformed", "empty") or min(counts) < 0 or counts[0] == 0:
        return None
    fresh, written, cached, out = counts
    segment = {"input": fresh + written, "output": out, "cache_read": cached}
    return provider_costs.price_run(held["provider"], held["model"], [segment])[0]


def _attempt(seat: str, prompt: str, guards: tuple, cwd: Path, env: dict, stub_response) -> dict:
    started = time.monotonic()
    try:
        reply = call_seat(seat, prompt, cwd=cwd, env=env, stub_response=stub_response)
    except Refused:
        raise
    except Exception:  # the call may have happened: it gets a record, its text goes nowhere
        reply = {"error": "provider_error"}
    return {"duration_seconds": round(time.monotonic() - started, 3), **reply_fields(reply, guards, cwd)}


def bounded_call(item: dict, state_dir: Path, call) -> dict:
    """The one boundary of every external call: claim, reserve, call, record, then close the claim.

    A refusal before the call releases the claim. Anything that stops the process after the
    reservation leaves claim and reservation standing.
    """
    claims = state_dir / "review_calibration" / "claims"
    name = claim_name(item["dataset_digest"], item["month"], item["case_id"], item["seat"], item["repeat"])
    fd = take_claim(claims, name)
    try:
        try:
            held, refusal = reserve(item["seat"], state_dir, name)
        except Exception:
            os.unlink(claims / name)
            raise
        record = {"record_id": uuid.uuid4().hex, "recorded_at": datetime.now(timezone.utc).isoformat(),
                  "claim": name, **item}
        if refusal:
            record.update(outcome="budget_refused", reason=refusal)
        else:
            try:
                record.update(call())
            except Refused:  # no process started: nothing was spent
                if held:
                    settle(held, state_dir, 0.0)
                os.unlink(claims / name)
                raise
        append_record(state_dir / "review_calibration" / "runs.ndjson", record)
        if record["outcome"] in RELEASING:
            os.unlink(claims / name)
        else:
            atomic_write_json(claims / name, {"result_id": record["record_id"], "outcome": record["outcome"]})
        if held and (cost := measured_cost(held, record)) is not None:
            settle(held, state_dir, cost)
        return record
    finally:
        os.close(fd)


def run_item(args, guards: tuple, state_dir: Path, case: dict, dataset: str, month: str,
             seat: str, repeat: int) -> dict:
    root, sha = Path(args.root), case["sha"]
    with tempfile.TemporaryDirectory(prefix="vnx-calibration-") as tmp:
        checkout, home, data = Path(tmp) / "repo", Path(tmp) / "home", Path(tmp) / "data"
        home.mkdir()
        (data / "state").mkdir(parents=True)
        build_checkout(root, sha, checkout)
        base = _git(root, "merge-base", args.base, sha).strip()
        diff = _git(root, "diff", "--no-ext-diff", "--no-textconv", base, sha)
        check_diff(diff, guards)
        prompt = build_prompt(sha, diff)
        env = {"PATH": os.environ.get("PATH", os.defpath), "HOME": str(home), "VNX_DATA_DIR": str(data),
               "VNX_DATA_DIR_EXPLICIT": "1", "VNX_STATE_DIR": str(data / "state")}
        if seat in PAID_SEATS:  # the operator's provider switch is per project
            env["VNX_PROJECT_ID"] = vnx_paths.project_id_from_state_dir(state_dir)
        item = {"case_id": case["id"], "seat": seat, "repeat": repeat, "month": month, "dataset_digest": dataset,
                "gate_prompt_digest": hashlib.sha256(prompt.encode("utf-8")).hexdigest()}
        return bounded_call(item, state_dir, lambda: _attempt(
            seat, prompt, guards, checkout, env, args.stub_response))


def check_seats(seats: list, state_dir: Path) -> None:
    """A paid seat books and claims in the project's own store only, never in one an argument names."""
    if not all(seat in PAID_SEATS or STUB_SEAT.fullmatch(seat) for seat in seats):
        raise Refused("seat_not_supported")
    if any(seat in PAID_SEATS for seat in seats):
        if state_dir.resolve() != vnx_paths.resolve_state_dir().resolve():
            raise Refused("state_dir_not_the_projects")
        if not vnx_paths.project_id_from_state_dir(state_dir):
            raise Refused("project_unknown")


def _month() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m")


def run_one(args, state_dir: Path) -> int:
    check_seats([args.seat], state_dir)
    if args.repeat < 1:
        raise Refused("repeat_not_positive")
    guards = load_guards()
    cases, dataset = load_set(Path(args.root), args.base)
    match = [c for c in cases if c["id"] == args.case]
    if not match:
        raise Refused("unknown_case")
    record = run_item(args, guards, state_dir, match[0], dataset, _month(), args.seat, args.repeat)
    print(f"{record['record_id']} {record['case_id']} {record['outcome']} findings={len(record.get('findings', []))}")
    return 0


def release_claim(state_dir: Path, name: str, reason: str) -> None:
    """Free one ``held_unknown`` claim; the release is on record before the claim goes."""
    if not reason.strip():
        raise Refused("release_needs_a_reason")
    if not re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9_.-]*", name):
        raise Refused("claim_name_invalid")
    guards = load_guards()
    claims = state_dir / "review_calibration" / "claims"
    with _claims_lock(claims):
        if (state := claim_state(claims / name)[0]) != "held_unknown":
            raise Refused(f"claim_not_held_unknown ({state})")
        append_record(claims.parent / "runs.ndjson", {
            "event": "claim_released", "claim": name, "reason": redact(reason, guards, claims),
            "recorded_at": datetime.now(timezone.utc).isoformat()})
        os.unlink(claims / name)


def status_line(claims: Path, names: list) -> str:
    with _claims_lock(claims):
        found = [claim_state(claims / name) for name in names]
    counts = " ".join(f"{s}={sum(state == s for state, _ in found)}" for s in STATES)
    failed = sum(state == "done" and outcome != "completed" for state, outcome in found)
    held = [f"held_unknown {name}" for name, (state, _) in zip(names, found) if state == "held_unknown"]
    return "\n".join([*held, f"{counts} failed={failed}"])


def run_set(args, state_dir: Path) -> int:
    if args.release:
        release_claim(state_dir, args.release, args.reason or "")
        print(f"released {args.release}")
        return 0
    if not args.seat or args.repeats < 1:
        raise Refused("seat_and_positive_repeats_required")
    check_seats(args.seat, state_dir)
    guards = load_guards()
    cases, dataset = load_set(Path(args.root), args.base)
    month, claims = _month(), state_dir / "review_calibration" / "claims"
    items = [(case, seat, n, claim_name(dataset, month, case["id"], seat, n))
             for seat in args.seat for case in cases for n in range(1, args.repeats + 1)]
    stopped, refused = set(), 0
    for case, seat, repeat, name in [] if args.status else items:
        if seat in stopped or (claims / name).exists():
            continue
        try:
            record = run_item(args, guards, state_dir, case, dataset, month, seat, repeat)
        except ItemTaken:
            continue
        except Refused as exc:
            refused += 1
            print(f"REFUSED: {case['id']} {seat} r{repeat} {exc}", file=sys.stderr)
            continue
        print(f"{record['record_id']} {case['id']} {seat} r{repeat} {record['outcome']}")
        if record["outcome"] in RELEASING:  # the rest of this seat would be refused the same way
            stopped.add(seat)
    print(status_line(claims, [item[3] for item in items]))
    return 1 if refused else 0


def _state_dir(explicit: str | None) -> Path:
    if explicit:
        return Path(explicit)
    return vnx_paths.resolve_state_dir()


def _parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--stub-response", help="JSON file a stub seat answers with")
    common.add_argument("--root", default=str(SCRIPTS.parent), help="repository that holds the set and the commits")
    common.add_argument("--base", default="origin/main")
    common.add_argument("--state-dir", help="claims and records (default and paid seats: the project's state dir)")
    ap = argparse.ArgumentParser(description="Run calibration cases on review seats.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    seats = f"{', '.join(PAID_SEATS)}, stub or stub-<name>"
    one = sub.add_parser("run-one", parents=[common], help="one isolated run, one record")
    one.add_argument("--case", required=True)
    one.add_argument("--seat", required=True, help=seats)
    one.add_argument("--repeat", required=True, type=int)
    many = sub.add_parser("run-set", parents=[common], help="every pending item of this month")
    many.add_argument("--seat", action="append", help=f"repeatable: {seats}")
    many.add_argument("--repeats", type=int, default=2)
    many.add_argument("--status", action="store_true", help="counts only, no call")
    many.add_argument("--release", metavar="CLAIM", help="free one held_unknown claim")
    many.add_argument("--reason", help="why the claim is released")
    return ap


def main(argv=None) -> int:
    args = _parser().parse_args(argv)
    try:
        return {"run-one": run_one, "run-set": run_set}[args.cmd](args, _state_dir(args.state_dir))
    except Refused as exc:
        print(f"REFUSED: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:  # a traceback could carry paths or provider text
        print(f"ERROR: internal_error ({type(exc).__name__})", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
