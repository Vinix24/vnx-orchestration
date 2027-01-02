"""The step ``providers`` of ``vnx setup`` (ADR-131, decision 9), and how a step writes a setting: the answer of the
person is its approval, and a row that stands is never replaced. To change one is ``vnx config set``."""
from __future__ import annotations

import contextlib
import json
import sqlite3
import sys
from pathlib import Path
from typing import Dict, List, Mapping, Optional, Tuple

import config_registry
import config_store_db
import provider_access
import readiness
import secret_patterns
import setup_steps
from setup_steps import Question, SetupRefused, StepContext, StepResult
from vendor_policy import VENDORS
from vnx_cli import _engine


def _row(state_dir: Path, project_id: str, key: str) -> Optional[str]:
    """What stands, approved or not. A store that cannot be read is no empty one."""
    try:
        return config_store_db.make_db_resolver(lambda _: state_dir, raise_on_error=True)(project_id, key)
    except sqlite3.Error:
        raise SetupRefused("store_unreadable", key) from None


def _absent(project: Path, *keys: str) -> bool:
    where = _engine.resolve_data_root(project) / "state", _engine.derive_project_id(project)
    return any(_row(*where, key) is None for key in keys)


def _shown(key: str, value: str) -> str:
    entry = config_registry.CONFIG_REGISTRY[key]
    try:
        return config_store_db._coerce(entry.type, value, key, entry.allowed_values) or "empty"
    except ValueError:  # it can hold a secret, so it is not shown
        return "a value that is not valid"


def _put(ctx: StepContext, key: str, value: str) -> None:
    """Write a key that has no row; one that has a row is shown and stays."""
    if (stands := _row(ctx.state_dir, ctx.project_id, key)) is not None:
        print(f"{key} stands already and stays: {_shown(key, stands)}. To change it: vnx config set {key}", file=sys.stderr)
        return
    run_id = setup_steps.read_rows(ctx.state_dir, ctx.project_id)[-1].run_id  # the line of this step, stored before it acts
    with contextlib.closing(sqlite3.connect(f"file:{Path(ctx.state_dir) / 'runtime_coordination.db'}?mode=rw", uri=True)) as conn:
        config_store_db.set_config(conn, ctx.project_id, key, value, actor="operator", approval_id=f"setup:{run_id}",
                                   reason=f"answered in vnx setup ({ctx.face})")


def _access(vendor: str, answer: Optional[str]) -> Optional[Dict[str, str]]:
    """The entry of ``VNX_PROVIDER_ACCESS`` for an answer, or None when it is none. ``X=`` shows a long value as a secret."""
    access, colon, name = (answer or "").partition(":")
    entry = {"access": access, **({"secret_name": name} if colon else {})}
    try:
        return None if secret_patterns.find(f"X={name}") else provider_access.parse(json.dumps({vendor: entry})) and entry
    except provider_access.ProviderRefused:
        return None


def providers_needs(project: Path, answers: Mapping[str, str]) -> Tuple[Question, ...]:
    if not _absent(project, provider_access.KEY):
        return ()
    return tuple(Question(vendor, "providers", f"How this project reaches {vendor}: subscription, not_used, or own_key:NAME with the "
                          "name of the environment variable that holds the key, never the key.", ())
                 for vendor in VENDORS if _access(vendor, answers.get(vendor)) is None)


def _seats(ctx: StepContext) -> List[Tuple[str, str]]:
    """The builder, and each seat that ``readiness`` asks for, once per model. A vendor that is not used, or that has no
    probe, gets none: its seat stays open in the stages. Under ``single`` only the seats of that vendor count."""
    access = provider_access.configured(ctx.project_id, ctx.state_dir)
    only = readiness._single_vendor(ctx.project_id, ctx.state_dir)
    found: Dict[Tuple[str, str], Tuple[str, str]] = {}
    for work in "build", "plan", "review":
        for vendor, model in readiness._needed(ctx.project_dir, ctx.project_id, ctx.state_dir, work):
            used = vendor in VENDORS and vendor in access and access[vendor].access != "not_used"
            if only in (None, vendor) and (used or work == "build"):
                found.setdefault((vendor, provider_access.model_key(model)), (vendor, model))
            elif only is None:
                print(f"{vendor}/{model}: no probe, this vendor is not used. Its seat in '{work}' stays open.", file=sys.stderr)
    return [*found.values()]


def _probed(ctx: StepContext, call: bool) -> StepResult:
    """``done`` when each model has a fresh answer. With ``call`` a model without one gets one call."""
    try:
        seats = _seats(ctx)
    except provider_access.ProviderRefused as exc:
        print(exc)
        return StepResult("failed", exc.code)
    reasons = [] if seats else ["not_used"]
    for vendor, model in seats:
        asked = {"project_id": ctx.project_id, "state_dir": ctx.state_dir, "now": ctx.clock()}
        found = provider_access.last_probe(vendor, model, **asked)
        if call and (found is None or found.result != "answered"):
            found = provider_access.probe(vendor, model, **asked)
        if found is None or found.result != "answered":  # its text is not told: what is told goes into the log
            reasons.append((found and found.reason) or "seat_unmeasured")
            print(f"{vendor}/{model}: {reasons[-1]}")
    return StepResult("failed", reasons[0]) if reasons else StepResult("done")


def providers(ctx: StepContext) -> StepResult:
    _put(ctx, provider_access.KEY, json.dumps({vendor: _access(vendor, ctx.answers.get(vendor)) for vendor in VENDORS}))
    return _probed(ctx, True)


def providers_there(ctx: StepContext) -> StepResult:
    return _probed(ctx, False)
