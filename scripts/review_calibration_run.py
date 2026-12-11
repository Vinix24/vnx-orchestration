#!/usr/bin/env python3
"""One isolated calibration run of a locked case on a seat (ADR-103).

``run-one`` verifies the set, builds a throwaway repository holding only the case commit and its
history, calls the seat through ``call_seat`` and appends one record to
``<state dir>/review_calibration/runs.ndjson``. It writes no gate request, receipt or PR. Only stub
seats are accepted: a real seat is refused while ``call_seat`` takes no claim and reserves no budget.

A stub seat answers from ``--stub-response``: ``{"answer": str, "model": str, "tokens": {...}}`` or
``{"error": "timeout|quota_refused|budget_refused|provider_error"}``.

Exit 0: a record was written, whatever its outcome. Exit 1: refused before the call, no record.
Exit 2: internal error. stderr carries reason codes only.
"""
from __future__ import annotations

import argparse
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
from codex_parser import extract_verdict_block  # noqa: E402
from gate_lane_contract import VERDICT_CONTRACT, canonical_review_verdict  # noqa: E402
from gate_prompt import build_review_prompt  # noqa: E402

STUB_SEAT = re.compile(r"stub(-[a-z0-9]+)*")
CALL_ERRORS = ("timeout", "quota_refused", "budget_refused", "provider_error")
SEVERITIES = ("error", "warning", "info")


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


def load_case(root: Path, base: str, case_id: str) -> tuple:
    """(case, dataset digest) from a set that verifies; drift refuses."""
    try:
        rcs.verify(root, base)
        vdir = root / rcs.SET_DIR / f"v{rcs._current(root)}"
        cases, lock = rcs._load(vdir / "cases.json"), rcs._load(vdir / "lock.json")
    except rcs.SetError:
        raise Refused("set_drift") from None
    dataset = rcs.make_lock(0, cases)["set_digest"]  # over the cases used below
    if dataset != lock.get("set_digest"):
        raise Refused("set_drift")
    match = [c for c in cases if c["id"] == case_id]
    if not match:
        raise Refused("unknown_case")
    if not re.fullmatch(r"[0-9a-f]{40}", str(match[0].get("sha"))):
        raise Refused("case_sha_invalid")
    return match[0], dataset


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
    """The one boundary every external call goes through. Stub seats only: nothing leaves the process."""
    if not STUB_SEAT.fullmatch(seat):
        raise Refused("real_seat_refused_no_claim_or_budget")
    try:
        reply = json.loads(Path(stub_response).read_text(encoding="utf-8"))
    except (OSError, TypeError, ValueError):
        raise Refused("stub_response_unreadable") from None
    if not isinstance(reply, dict):
        raise Refused("stub_response_unreadable")
    return reply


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


def run_one(args) -> dict:
    if not STUB_SEAT.fullmatch(args.seat):
        raise Refused("real_seat_refused_no_claim_or_budget")
    if args.repeat < 1:
        raise Refused("repeat_not_positive")
    guards = load_guards()
    root = Path(args.root)
    case, dataset = load_case(root, args.base, args.case)
    sha = case["sha"]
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
        started = time.monotonic()
        try:
            reply = call_seat(args.seat, prompt, cwd=checkout, env=env, stub_response=args.stub_response)
        except Refused:
            raise
        except Exception:  # the call may have happened: it gets a record, its text goes nowhere
            reply = {"error": "provider_error"}
        duration = round(time.monotonic() - started, 3)
        fields = reply_fields(reply, guards, checkout)
    return {"record_id": uuid.uuid4().hex, "recorded_at": datetime.now(timezone.utc).isoformat(),
            "case_id": case["id"], "seat": args.seat, "repeat": args.repeat, "dataset_digest": dataset,
            "gate_prompt_digest": hashlib.sha256(prompt.encode("utf-8")).hexdigest(),
            "duration_seconds": duration, **fields}


def _state_dir(explicit: str | None) -> Path:
    if explicit:
        return Path(explicit)
    import vnx_paths
    return vnx_paths.resolve_state_dir()


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Run one calibration case on one seat.")
    one = ap.add_subparsers(dest="cmd", required=True).add_parser("run-one", help="one isolated run, one record")
    one.add_argument("--case", required=True)
    one.add_argument("--seat", required=True, help="stub seats only (stub or stub-<name>)")
    one.add_argument("--repeat", required=True, type=int)
    one.add_argument("--stub-response", help="JSON file the stub seat answers with")
    one.add_argument("--root", default=str(SCRIPTS.parent), help="repository that holds the set and the commits")
    one.add_argument("--base", default="origin/main")
    one.add_argument("--state-dir", help="where the record goes (default: the project's state dir)")
    args = ap.parse_args(argv)
    try:
        record = run_one(args)
        append_record(_state_dir(args.state_dir) / "review_calibration" / "runs.ndjson", record)
    except Refused as exc:
        print(f"REFUSED: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:  # a traceback could carry paths or provider text
        print(f"ERROR: internal_error ({type(exc).__name__})", file=sys.stderr)
        return 2
    print(f"{record['record_id']} {record['case_id']} {record['outcome']} findings={len(record.get('findings', []))}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
