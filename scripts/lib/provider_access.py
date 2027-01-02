"""How a project reaches each vendor, and one real call that proves it (ADR-131, decisions 9 and 10).
Claude and Codex have a probe; every other vendor is refused with ``not_used``. A provider's text is never stored."""
from __future__ import annotations

import json
import os
import re
import signal
import sqlite3
import subprocess
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Mapping, NamedTuple, Optional

import config_registry
import config_store_db
import paid_lane_budget
import secret_patterns
import vendor_policy
from claude_gate_lane import seat_scope_args
from codex_review_argv import closed_review_argv
from env_scrub_patterns import SUBSCRIPTION_SCRUB_KEYS
from provider_spawns.codex_spawn import _build_cmd as codex_argv
from providers.constraint_enforcer import check_constraints
from providers.model_normalizer import comparable_model_name
from review_vendor import VENDOR_BY_FAMILY
from state_writer import append_locked
from subprocess_adapter import _child_env, _headless_head

KEY, LEDGER, WORD = "VNX_PROVIDER_ACCESS", "provider_probes.ndjson", "PINEAPPLE"
AGE_KEY = "VNX_PROVIDER_PROBE_MAX_AGE_HOURS"
PROMPT = f"Use no tool. Answer with exactly this one word and nothing else: {WORD}"
# vendor: (lane, route as in provider_constraints.yaml, the variable its CLI reads a key from)
_LANES = {"anthropic": ("claude", "headless", "ANTHROPIC_API_KEY"), "openai": ("codex", "cli", "CODEX_API_KEY")}
_SIGNS = (("model_not_reached", r"model_not_found|issue with the selected model|model\b.{0,80}(does not exist|is not supported)"),
    ("credit_empty", r"credit balance|insufficient.{0,3}(balance|credit|quota)|hit your .{0,20}limit|usage_limit_exceeded"),
    ("login_missing", r"not logged in|please run /login|login expired|(invalid|incorrect) api key|401 unauthorized"))

class ProviderRefused(ValueError):
    """The key cannot be used: a code of ADR-131 and the name of the key, never its value."""
    def __init__(self, code: str, field: Optional[str] = KEY):
        super().__init__(code if field is None else f"{code}: {field}")
        self.code, self.field = code, field

class Access(NamedTuple):
    access: str
    secret_name: Optional[str] = None

class Probe(NamedTuple):
    result: str  # answered, refused, unreadable
    reason: Optional[str] = None
    detail: str = ""  # to show once: masked, at most 200 characters, never stored

def _json(text: str) -> Any:
    try:  # an object with a double key is None
        return json.loads(text, object_pairs_hook=lambda pairs: dict(pairs) if len(dict(pairs)) == len(pairs) else None)
    except (ValueError, RecursionError):
        return None  # refused by each caller; the error itself would hold the whole text

def _dict(value: Any) -> dict:  # empty names no access, word or model, so it never passes
    return value if isinstance(value, dict) else {}

def parse(raw: str) -> dict[str, Access]:
    """The whole key or ``ProviderRefused``; an empty value configures nothing."""
    data = {} if not raw.strip() else None if secret_patterns.find(raw) else _json(raw)
    if not isinstance(data, dict) or not data.keys() <= set(VENDOR_BY_FAMILY.values()):
        raise ProviderRefused("access_unreadable")
    for row in map(_dict, data.values()):
        own = row.get("access") == "own_key"
        if not own and row not in ({"access": "subscription"}, {"access": "not_used"}) or row.keys() - {"access", "secret_name"}:
            raise ProviderRefused("access_unreadable")
        if own and not re.fullmatch(r"[A-Z][A-Z0-9_]*", str(row.get("secret_name"))):
            raise ProviderRefused("secret_name_invalid")
    return {vendor: Access(**row) for vendor, row in data.items()}

def configured(project_id: str, state_dir: Path) -> Mapping[str, Access]:
    """The approved row, never the environment. A vendor that is not in it has no permission to be tried."""
    try:
        raw = config_store_db.read_approved(state_dir, project_id, KEY) or ""
    except (sqlite3.Error, OSError, config_store_db.ApprovalMissing):
        raw = "unreadable"  # no JSON, so ``parse`` refuses it
    return parse(raw)

def _command(vendor: str, model: str, project_id: str, folder: str, drop: frozenset) -> tuple[list[str], dict, str]:
    """(argv, environment, stdin) from the builders of the lane itself, without a key. Codex needs its last flag outside a git checkout."""
    env = _child_env(None, {"VNX_PROJECT_ID": project_id}, SUBSCRIPTION_SCRUB_KEYS | drop)  # holds the set of the codex lane
    if vendor == "anthropic":  # the scope of the review seat, with an empty list of tools in place of its first two flags
        return [*_headless_head(model, None, PROMPT), "--tools", "", *seat_scope_args()[4:]], env, ""
    return closed_review_argv([*codex_argv(model, folder, project_id), "--skip-git-repo-check"], Path(folder), env), env, PROMPT

def _start_cli(argv: list[str], env: dict, folder: str, stdin: str, limit: int) -> Optional[tuple[int, str, str]]:
    """(exit code, output, error output), or None after the time limit, which ends the whole process group."""
    pipe = subprocess.PIPE
    with subprocess.Popen(argv, cwd=folder, env=env, stdin=pipe, stdout=pipe, stderr=pipe, start_new_session=True) as proc:
        try:
            out, err = proc.communicate(stdin.encode(), timeout=limit)
        except subprocess.TimeoutExpired:
            return None
        finally:
            if proc.returncode is None:  # not reaped yet, so the group is still ours
                os.killpg(proc.pid, signal.SIGKILL)
    return proc.returncode, out.decode(errors="replace"), err.decode(errors="replace")

def _answer(vendor: str, model: str, events: list[dict]) -> tuple[Any, bool]:
    """(the final answer or None, whether the model that was asked for gave it). Codex names a model only when it took another one."""
    end = next((e for e in reversed(events) if str(e.get("type")).startswith(("result", "turn."))), {})  # a CLI may write notes after it
    if vendor == "anthropic":
        made = {str(_dict(e.get("message")).get("model")) for e in events if e.get("type") == "assistant"}
        same = {comparable_model_name(m) for m in made} == {comparable_model_name(model) or None}
        return (end.get("result") if end.get("subtype") == "success" and end.get("is_error") is False else None), same
    items = [_dict(e.get("item")) for e in events if e.get("type") == "item.completed"]
    ended = end.get("type") == "turn.completed" and all(i.get("type") in ("agent_message", "reasoning", "error") for i in items)
    same = not any("model rerouted" in str(i.get("message")).lower() for i in items)
    return next((i.get("text") for i in reversed(items) if ended and i.get("type") == "agent_message"), None), same

def _judge(vendor: str, model: str, secret: str, code: int, out: str, err: str) -> Probe:
    events = [e for e in map(_json, out.splitlines()) if isinstance(e, dict)]
    said, same = _answer(vendor, model, events)
    if code == 0 and isinstance(said, str):  # an answer: its words choose no code
        if said.strip() == WORD:
            return Probe("answered") if same else Probe("refused", "model_not_reached")
    else:
        texts = [t for e in events for t in (e.get("result"), e.get("message"), *(_dict(e.get(k)).get("message") for k in ("error", "item")))]
        said = "\n".join([err, "" if events else out, *(t for t in texts if isinstance(t, str))])
        if reason := next((code for code, sign in _SIGNS if re.search(sign, said, re.I)), None):
            return Probe("refused", reason)
    return Probe("unreadable", "answer_unreadable", secret_patterns.mask(said.replace(secret or "\0", secret_patterns.SECRET))[:200])

def _call(vendor: str, model: str, rows: Mapping[str, Access], project_id: str, state_dir: Path) -> Probe:
    (provider, via, key_env), row = _LANES[vendor], rows[vendor]
    if any(v.severity == "blocking" for v in check_constraints(provider=provider, model=model, via=via, check_registry=True)):
        return Probe("refused", "model_not_reached")
    try:
        paid_lane_budget.enforce_daily_budget(provider, state_dir)
    except paid_lane_budget.PaidLaneBudgetExceededError:
        return Probe("refused", "credit_empty")
    secret = os.environ.get(row.secret_name, "").strip() if row.secret_name else ""
    if row.secret_name and not secret:
        return Probe("refused", "secret_absent")
    with tempfile.TemporaryDirectory(prefix="vnx-probe-", ignore_cleanup_errors=True) as folder:
        try:
            argv, env, stdin = _command(vendor, model, project_id, folder, frozenset(r.secret_name for r in rows.values() if r.secret_name))
            limit = config_registry.get_for_project("VNX_PROVIDER_PROBE_TIMEOUT_SECONDS", project_id, state_dir)
            done = _start_cli(argv, {**env, **({key_env: secret} if secret else {})}, folder, stdin, int(limit))
        except (OSError, RuntimeError) as exc:  # RuntimeError: the closed review argv of codex could not be proven
            return Probe("refused", "cli_missing") if isinstance(exc, FileNotFoundError) else Probe("unreadable", "answer_unreadable", type(exc).__name__)
    return Probe("unreadable", "probe_timeout") if done is None else _judge(vendor, model, secret, *done)

def probe(vendor: str, model: str, *, project_id: str, state_dir: Path, now: datetime) -> Probe:
    """One real, minimal call over the lane of the work, and its line in the ledger. Nothing starts without access."""
    try:
        rows = configured(project_id, state_dir)
    except ProviderRefused as exc:
        return Probe("refused", exc.code)
    if vendor not in _LANES or rows.get(vendor, Access("not_used")).access == "not_used":
        return Probe("refused", "not_used")
    if refusal := vendor_policy.start_refusal(vendor, project_id=project_id, state_dir=state_dir):
        return Probe("refused", *refusal)
    found = _call(vendor, model, rows, project_id, state_dir)
    try:
        append_locked(Path(state_dir) / LEDGER, {"schema": "provider_probe/1", "ts": now.astimezone(timezone.utc).isoformat(), "project_id": project_id,
            "vendor": vendor, **rows[vendor]._asdict(), "lane": _LANES[vendor][0],
            "model": secret_patterns.mask(model), "result": found.result, "reason": found.reason})
    except OSError:
        return Probe("unreadable", "answer_unreadable", "the probe could not be written")
    return found

def model_key(model: str) -> str:
    """Two names of one model are one model; a name the registry cannot place stands for itself."""
    return comparable_model_name(model) or model

def _row(line: bytes) -> tuple[dict, datetime]:
    """One line and its time; ValueError for a line that is not a whole ``provider_probe/1``."""
    row = _dict(_json(line.decode()))
    texts = ("ts", "project_id", "vendor", "access", "lane", "model")
    if row.get("schema") != "provider_probe/1" or row.get("result") not in ("answered", "refused", "unreadable") or not all(
            isinstance(row.get(name), str) and row[name].strip() for name in texts):
        raise ValueError("not a provider_probe/1 line")
    ts = datetime.fromisoformat(row["ts"].replace("Z", "+00:00"))
    if ts.tzinfo is None:
        raise ValueError("ts has no time zone")
    return row, ts

def _proven(row: dict, age: timedelta, limit: Optional[timedelta]) -> Probe:
    if (row["result"] == "answered") != (row.get("reason") is None):
        return Probe("unreadable", "answer_unreadable")
    if limit is None or age > limit:  # no limit that can be read: nothing is fresh
        return Probe("unreadable", "probe_stale")
    return Probe(row["result"], row.get("reason"))

def probes(vendor: Optional[str], *, project_id: str, state_dir: Path, now: datetime) -> tuple[dict[str, tuple[str, Probe]], bool, bool]:
    """The one reader of the ledger: ``({model_key: (model, last probe)}, ledger unreadable, limit read)``.

    Only a probe over the access of today counts, with the same name of the secret; ``ProviderRefused`` when that access
    cannot be read. The order in the file decides, the models stay in the order first probed. A line that is not whole,
    or from after ``now``, takes away every answer in front of it (``answer_unreadable``); a later probe repairs that.
    A new value behind the same name of a secret shows only in the next probe: no value and no hash of it is stored.
    """
    today = configured(project_id, state_dir).get(vendor, Access("not_used"))
    limit, torn = None, False
    try:
        limit = timedelta(hours=int(config_registry.get_for_project(AGE_KEY, project_id, state_dir)))
    except (sqlite3.Error, OSError, TypeError, ValueError, OverflowError):
        pass  # ``limit`` stays None, so no probe is fresh
    try:
        lines = (Path(state_dir) / LEDGER).read_bytes().splitlines()
    except FileNotFoundError:
        lines = []
    except OSError:
        return {}, True, limit is not None
    found: dict[str, tuple[str, Probe]] = {}
    for line in lines:
        try:
            row, ts = _row(line)
            if ts > now:
                raise ValueError("a probe from the future")
        except ValueError:
            found = {name: (model, Probe("unreadable", "answer_unreadable")) for name, (model, _) in found.items()}
            torn = True
            continue
        if (row["project_id"], row["vendor"], row["access"], row.get("secret_name")) == (project_id, vendor, *today):
            found[model_key(row["model"])] = (row["model"], _proven(row, now - ts, limit))
    return found, torn, limit is not None

def last_probe(vendor: str, model: str, *, project_id: str, state_dir: Path, now: datetime) -> Optional[Probe]:
    """The last probe of one model by the rules of ``probes``; None without one. Too old: ``probe_stale``."""
    found, torn, _ = probes(vendor, project_id=project_id, state_dir=state_dir, now=now)
    missing = Probe("unreadable", "answer_unreadable") if torn else None
    return found.get(model_key(model), (model, missing))[1]
