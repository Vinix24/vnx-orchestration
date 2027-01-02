"""vendor_policy.py: ``multi`` or ``single`` vendor, and the seats one vendor can give (ADR-131, decisions 7 and 8).

Both keys come from the approved ``project_config`` row alone, so an environment variable never
changes a vendor. A refusal is :class:`VendorRefused` with a code of the O3 row of the ADR.
"""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Dict, Optional, Sequence, Tuple

import config_runtime
import config_store_db
import provider_switch
import review_vendor
import vnx_paths
from gate_lane_contract import MODEL_DEFAULTS
from providers.model_normalizer import comparable_model_name

VENDORS_KEY, VENDOR_KEY, VENDORS = "VNX_VENDORS", "VNX_SINGLE_VENDOR", ("anthropic", "openai")
MULTI, SINGLE, OTHER_MODEL, SAME_MODEL = "multi", "single", "other_model", "same_model"
# The review gate of a vendor, from the gate registry. VNX_REVIEW_SAME_MODEL_GATES names it to allow one model in both seats.
FIRST_GATE = {v: g for g in ("codex_gate", *MODEL_DEFAULTS) for v in (review_vendor.gate_vendor(g),) if v in VENDORS}


class VendorRefused(Exception):
    """A refusal: ``code`` from ADR-131, ``field`` the key, identifier or file it is about."""

    def __init__(self, code: str, field: Optional[str]) -> None:
        super().__init__(f"{code}: {field}" if field else code)
        self.code, self.field = code, field


@dataclass(frozen=True)
class VendorPolicy:
    mode: str
    vendor: Optional[str]  # None with multi
    same_model_gates: frozenset = frozenset()  # approved gates that may read a build of their own model


@dataclass(frozen=True)
class Seats:
    first: str
    second: Optional[str]
    second_is: Optional[str]  # OTHER_MODEL, SAME_MODEL, or None without a second seat
    reason: Optional[str] = None  # the code that says why there is no second seat


def _approved(project_id: str, state_dir: Path, key: str) -> Optional[str]:
    try:
        return config_store_db.read_approved(Path(state_dir), project_id, key)
    except (sqlite3.Error, OSError, config_store_db.ApprovalMissing) as exc:
        raise VendorRefused("vendors_unreadable", key) from exc


def read(project_id: str, state_dir: Path) -> VendorPolicy:
    """The policy of the project. No row is ``multi``; a row without an approval is unreadable."""
    mode = _approved(project_id, state_dir, VENDORS_KEY)
    vendor = _approved(project_id, state_dir, VENDOR_KEY)
    if mode not in (None, MULTI, SINGLE) or (vendor and vendor not in FIRST_GATE):
        raise VendorRefused("vendors_unreadable", f"{VENDORS_KEY}={mode} {VENDOR_KEY}={vendor}")
    if mode != SINGLE:
        return VendorPolicy(MULTI, None)
    if not vendor:
        raise VendorRefused("vendor_unnamed", VENDOR_KEY)
    gates = _approved(project_id, state_dir, review_vendor.SAME_MODEL_GATES_KEY) or ""  # no row allows no gate
    return VendorPolicy(SINGLE, vendor, frozenset(part.strip() for part in gates.split(",") if part.strip()))


def check(policy: VendorPolicy, identifier: str) -> None:
    """Refuse ``identifier`` (a provider, model or gate name) of another or an unknown maker, under ``single``."""
    if policy.mode == MULTI:
        return
    maker = review_vendor.vendor_of(identifier)
    if maker is None:
        raise VendorRefused("vendor_unknown", identifier)
    if maker != policy.vendor:
        raise VendorRefused("vendor_not_configured", identifier)


def require_vendor(identifier: str, *, project_id: str, state_dir: Path) -> None:
    """The guard before a start: nothing under ``multi``, only the one vendor under ``single``."""
    check(read(project_id, state_dir), identifier)


def _store(project_id: Optional[str], state_dir: Optional[Path]) -> Tuple[Optional[str], Path]:
    """The project whose policy counts and its state dir. No project, or ``global``, is the project of this process."""
    home = Path(state_dir or config_runtime._resolve_state_dir(None)[0])  # TypeError when none was found, which refuses
    own = config_runtime._resolve_project_id(home, None)
    pid = project_id if project_id not in (None, "", provider_switch.SCOPE_GLOBAL) else own
    if state_dir is None and pid != own:
        home = vnx_paths.resolve_project_data_root(pid) / "state"
    return pid or None, home


def start_refusal(identifier: str, *, project_id: Optional[str] = None,
                  state_dir: Optional[Path] = None) -> Optional[Tuple[str, str]]:
    """``(code, text)`` when ``identifier`` may not start, else None. Never raises: a policy that cannot be found
    or read refuses. A process that belongs to no project at all has no policy."""
    policy = None
    try:
        pid, store = _store(project_id, state_dir)
        if pid is not None:
            policy = read(pid, store)
            check(policy, identifier)
        return None
    except VendorRefused as exc:
        one = f" (the one vendor of this project is {policy.vendor}, set in {VENDOR_KEY})" if policy else ""
        return exc.code, f"{exc}{one}"
    except Exception as exc:
        return "vendors_unreadable", f"vendors_unreadable: the state dir was not found ({type(exc).__name__})"


def models_reached(vendor: str, *, project_id: str, state_dir: Path, now: datetime) -> Tuple[str, ...]:
    """The models of ``vendor`` whose last probe answered, by the rules of ``provider_access.probes``.

    In the order first probed, and never empty: an access or a limit that cannot be read, no file or a folder, a line
    that is not whole with no answer after it, or no such model is ``models_unmeasured``.
    """
    import provider_access  # deferred: it imports this module
    try:
        found, torn, limit_read = provider_access.probes(vendor, project_id=project_id, state_dir=state_dir, now=now)
    except provider_access.ProviderRefused as exc:
        raise VendorRefused("models_unmeasured", exc.field) from exc
    reached = tuple(model for model, probe in found.values() if probe.result == "answered")
    if not reached:
        field = provider_access.LEDGER if torn else vendor
        raise VendorRefused("models_unmeasured", field if limit_read else provider_access.AGE_KEY)
    return reached


def seats(policy: VendorPolicy, models: Sequence[str], *, builder_model: Optional[str]) -> Seats:
    """The two seats ``policy.vendor`` can give on ``models``; a model that did not build comes first.

    Two names of one model count once; a name the registry cannot place takes no seat. A second seat on the
    only model, and any seat on the builder's model, needs the approved key."""
    if policy.mode != SINGLE:
        raise ValueError("vendor_policy.seats is for a single vendor")
    by_model: Dict[str, str] = {}
    for model in models:
        check(policy, model)
        by_model.setdefault(comparable_model_name(model), model)
    by_model.pop("", None)
    if not by_model:
        raise VendorRefused("models_unmeasured", policy.vendor)
    built = comparable_model_name(builder_model) if builder_model is not None else None
    if built == "":
        raise VendorRefused("same_model_not_allowed", builder_model)
    others = [model for key, model in by_model.items() if key != built]
    if len(others) >= 2:
        return Seats(others[0], others[1], OTHER_MODEL)
    if FIRST_GATE[policy.vendor] in policy.same_model_gates:
        order = others + [model for key, model in by_model.items() if key == built]
        return Seats(order[0], order[-1], SAME_MODEL)
    if not others:
        raise VendorRefused("same_model_not_allowed", review_vendor.SAME_MODEL_GATES_KEY)
    return Seats(others[0], None, None, "same_model_not_allowed")
