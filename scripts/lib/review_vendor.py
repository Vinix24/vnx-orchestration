"""review_vendor.py — who built a PR head, and whose model a reviewer is (R7, R7b).

Operator decision 2026-10-22 (dispatch dlv-9906a482950d), refined the same
evening (dispatch dlv-b4de838ac1ec): a review seat never gets a reviewer that
runs the SAME MODEL as the builder. A reviewer of the builder's vendor on a
different model may take the seat: a build by ``deepseek-flash`` may be read
by ``deepseek_gate`` on ``deepseek-v4-pro``, which lets a DeepSeek build be
reviewed by codex plus a DeepSeek seat while kimi is out, without spending
Claude quota. Two names are one model when the registry answers both with the
same model (``model_normalizer.comparable_model_name``): ``sonnet`` and
``claude-sonnet-5-5`` are one model, and so are the phased-out
``deepseek-v4-flash`` and ``deepseek-flash``. Same vendor with either model
unknown, or a name the registry does not resolve to a model it knows, fails
closed: the reviewer is passed over and the hop names the model.
VNX_REVIEW_SAME_MODEL_GATES exempts the gates it names, for known equal models only,
recorded as same_model_allowed with the setting's source. Its default is empty since the
operator decision of 2026-12-27: no gate reads a build of its own model. Unknown models stay blocked.

Measured on PR #2168 (the case that started R7): kimi was at its
weekly limit, ``deepseek_gate`` took the kimi seat, and round 5 of that PR was
built by ``deepseek-v4-pro`` (dispatch ``dlv-c089a8e32893-r5``, provider
``deepseek-harness``). DeepSeek reviewed DeepSeek, and nothing in the takeover
walk compared the two.

The vendor is the model maker. Both sides are read through
``provider_switch.family_of``, the fabric's one map from a provider, model or
gate identifier to its family, so an identifier is taught to the fabric once
and this module never keeps a second prefix table:

- a reviewer: ``codex_gate`` openai, ``kimi_gate`` moonshot, ``claude_gate``
  anthropic, ``deepseek_gate`` deepseek, ``glm_gate`` zhipu. A gate that calls
  no model (``ci_gate``, ``wiring_gate``, ``claude_github_optional``) has no
  vendor and is never passed over by this rule. Its model is
  ``gate_lane_contract.gate_model``, read at decision time.
- the builder: the ``provider`` and ``model`` of the dispatch spec of the
  dispatch the gate request names
  (``<data_dir>/dispatches/*/<dispatch_id>/dispatch-spec.json``, the lookup
  ``dispatch_identity.resolve_spec_role`` uses), in the store the review gates
  belong to. A placeholder model (``""``, ``default``, ``auto``, ``none``) means
  the lane picked its own, read from the latest receipt of that dispatch
  (:func:`builder_model`).

Never guessed. The builder's vendor is unknown, and the rule is not applied,
when the request names no dispatch, no spec is found, a spec cannot be read,
neither field names a maker, or the two fields name different makers (measured
2026-10-22: two specs in the vnx-dev store carry provider ``claude`` with model
``kimi``). Every one of those outcomes says why in :attr:`BuilderVendor.reason`,
and the seat records it (``builder_vendor``) so a reader sees whether the rule
was applied. A same-vendor reviewer that is allowed through carries
``rule: model_differs`` with both models on that record.
"""

from __future__ import annotations

import json
import os
import re
import stat
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import gate_lane_contract
import provider_switch
from dispatch_spec import ReviewGateConfigError
from ghost_receipt_filter import is_review_gate_line
from providers.model_normalizer import comparable_model_name, is_unknown_model

# Family (provider_switch) -> vendor, the model maker. A family with no entry
# here (local, openrouter, tooling, unresolved) names no maker.
VENDOR_BY_FAMILY: Dict[str, str] = {
    provider_switch.CLAUDE: "anthropic",
    provider_switch.CODEX: "openai",
    provider_switch.KIMI: "moonshot",
    provider_switch.DEEPSEEK: "deepseek",
    provider_switch.GLM: "zhipu",
    provider_switch.GEMINI: "google",
}

# A spec model value that names no model: the lane runs its own default.
_MODEL_PLACEHOLDERS = frozenset({"", "default", "auto", "none"})

# The takeover hop a reviewer gets when it runs the builder's model, or when it
# shares the builder's vendor and one of the two models is unknown: passed over
# exactly like an unavailable seat, under its own reason. R7 (dlv-9906a482950d)
# wrote ``vendor_matches_builder`` / ``vendor_match`` on request records; nothing
# in code reads those two strings, only the records on disk carry them.
MODEL_MATCH_REASON = "model_matches_builder"
MODEL_UNKNOWN_REASON = "model_unknown_for_same_vendor"
MODEL_MATCH_STATUS = "model_match"
# Programme decision 309, point 4 (operator, 2026-12-27): what codex builds is read by
# Claude or DeepSeek, never by codex itself, on whatever model and in whatever round.
NEVER_REVIEWS_ITSELF_VENDORS = frozenset({"openai"})
NEVER_REVIEWS_ITSELF_REASON = "builder_vendor_never_reviews_itself"
# The same vendor when the PR's builds were not all read: any of them may be its own.
PR_BUILDERS_UNKNOWN_REASON = "pr_builders_unknown"
_DISPATCH_LINE = re.compile(r"^[ \t]*Dispatch-ID:[ \t]*(\S+)[ \t\r]*$", re.MULTILINE)
_DISPATCH_BRANCH = re.compile(r"(?:^|/)dispatch/([^/\s]+)$")

RULE_APPLIED = "applied"
RULE_NOT_APPLIED = "not_applied"
# A reviewer of the builder's vendor on another model took the seat on purpose.
RULE_MODEL_DIFFERS = "model_differs"
SAME_MODEL_GATES_KEY = "VNX_REVIEW_SAME_MODEL_GATES"


def same_model_gates() -> Tuple[frozenset[str], str]:
    """Allowed reviewers and source; unreadable/invalid settings raise ReviewGateConfigError."""
    import config_registry
    import config_runtime

    config_runtime.autowire()
    resolver, project_id = config_runtime.strict_resolver() or (None, None)
    raw, source = config_registry.resolve_with_source(
        SAME_MODEL_GATES_KEY, project_id, resolver, strict_resolver=True,
    )
    if not isinstance(raw, str):
        raise ReviewGateConfigError(f"{SAME_MODEL_GATES_KEY}: cannot read {source}: {raw!r}")
    gates = frozenset(part.strip() for part in raw.split(",")) if raw.strip() else frozenset()
    unknown = gates - ({"codex_gate"} | gate_lane_contract.MODEL_DEFAULTS.keys())
    if unknown:
        raise ReviewGateConfigError(f"{SAME_MODEL_GATES_KEY} ({source}): unknown model review gates {sorted(unknown)!r}")
    return gates, source


def vendor_of(identifier: Optional[str]) -> Optional[str]:
    """The vendor ``identifier`` (a provider, model or gate name) names, or None."""
    if not isinstance(identifier, str) or not identifier.strip():
        return None
    try:
        family = provider_switch.family_of(identifier)
    except provider_switch.UnknownProviderError:
        return None
    return VENDOR_BY_FAMILY.get(family)


def gate_vendor(gate: str) -> Optional[str]:
    """The vendor of the model behind review gate ``gate``; None for a gate that calls no model."""
    return vendor_of(gate)


def vendor_from_spec(provider: Optional[str], model: Optional[str]) -> Tuple[Optional[str], str]:
    """``(vendor, reason)`` for a builder that ran ``provider`` with ``model``.

    The provider and the model each name a maker or nothing. One that names a
    maker decides; two that name the same maker agree; two that name different
    makers are a contradiction and decide nothing.
    """
    provider_text = _text(provider)
    model_text = _text(model)
    by_provider = vendor_of(provider_text)
    by_model = None if model_text.lower() in _MODEL_PLACEHOLDERS else vendor_of(model_text)
    if by_provider and by_model and by_provider != by_model:
        return None, (
            f"provider {provider_text!r} names {by_provider} and model {model_text!r} names "
            f"{by_model}: the spec contradicts itself, the vendor is not guessed"
        )
    vendor = by_provider or by_model
    if vendor is None:
        return None, f"neither provider {provider_text!r} nor model {model_text!r} names a model vendor"
    return vendor, f"provider {provider_text!r} with model {model_text or '(none)'!r} is {vendor}"


@dataclass(frozen=True)
class BuilderVendor:
    """The builder of the head a review round is about, as far as it can be known."""

    dispatch_id: str
    vendor: Optional[str]
    reason: str
    provider: str = ""
    model: str = ""
    source: str = ""
    # The model the build ran, the spec's own when it names one, else the one its
    # receipt names (empty when neither can be named).
    effective_model: str = ""
    # Every build in the PR by a vendor of NEVER_REVIEWS_ITSELF_VENDORS, and what was read to find them.
    own_vendor_builds: Tuple["BuilderVendor", ...] = ()
    pr_builders: Optional[Dict[str, Any]] = None
    unreadable: bool = False  # the spec exists, or may exist, and could not be read

    @property
    def applies(self) -> bool:
        return self.vendor is not None

    def to_record(self) -> Dict[str, Any]:
        """The ``builder_vendor`` field a seat carries on its payload and request record."""
        return {
            "dispatch_id": self.dispatch_id or None,
            "vendor": self.vendor,
            "provider": self.provider or None,
            "model": self.model or None,
            "builder_model": self.effective_model or None,
            "source": self.source or None,
            "rule": RULE_APPLIED if self.applies or self.own_vendor_builds else RULE_NOT_APPLIED,
            "reason": self.reason,
            **({"pr_builders": self.pr_builders} if self.pr_builders is not None else {}),
        }


def dispatch_spec_paths(dispatch_id: str, *, data_dir: Path) -> Tuple[Optional[List[Path]], str]:
    """The ``dispatch-spec.json`` files of ``dispatch_id`` in ``data_dir``, and why there are none.

    ``(paths, "")`` when found; ``([], reason)`` when this store has no spec
    for the id; ``(None, reason)`` for an invalid id or a failed directory
    scan, never partial paths. A missing dispatches directory is no spec;
    errors after opening it are unverifiable evidence. All callers retain
    the reason: unknown builder, high review risk, unknown blast-radius
    scope, or NO-GO at the merge base guard.
    """
    if "/" in dispatch_id or "\\" in dispatch_id or dispatch_id in (".", ".."):
        return None, f"dispatch id {dispatch_id!r} is not a plain name; no spec is read for it"
    dispatches_dir = Path(data_dir) / "dispatches"
    absent = f"no dispatch-spec.json for {dispatch_id} under {dispatches_dir}"
    try:
        try:
            entries = os.scandir(dispatches_dir)
        except FileNotFoundError:
            return [], absent
        specs = []
        with entries:
            for bucket in entries:
                if not stat.S_ISDIR(bucket.stat().st_mode):
                    continue
                with os.scandir(bucket.path) as dispatches:
                    for dispatch in dispatches:
                        if dispatch.name != dispatch_id or not stat.S_ISDIR(dispatch.stat().st_mode):
                            continue
                        with os.scandir(dispatch.path) as files:
                            specs.extend(Path(f.path) for f in files if f.name == "dispatch-spec.json")
    except OSError as exc:
        return None, f"cannot scan dispatch specs for {dispatch_id} under {dispatches_dir}: {type(exc).__name__}: {exc}"
    if not specs:
        return [], absent
    return sorted(specs), ""


def resolve_builder_vendor(dispatch_id: Optional[str], *, data_dir: Path) -> BuilderVendor:
    """The vendor of the builder of ``dispatch_id``, read from its spec in ``data_dir``.

    ``data_dir`` is the store the review gates belong to, passed explicitly:
    never the store the environment names. Never raises.
    """
    did = _text(dispatch_id)
    if not did:
        return BuilderVendor("", None, "the review request names no dispatch, so the builder is unknown")
    specs, why_none = dispatch_spec_paths(did, data_dir=data_dir)
    if not specs:
        return BuilderVendor(did, None, why_none)
    found = []
    for spec_path in specs:
        builder = _builder_from_spec_file(did, spec_path, Path(data_dir))
        if not builder.applies:
            return builder
        found.append(builder)
    vendors = sorted({builder.vendor for builder in found if builder.vendor})
    if len(vendors) > 1:
        return BuilderVendor(
            did, None,
            f"the specs of {did} name different vendors ({', '.join(vendors)}): not guessed",
            source=", ".join(builder.source for builder in found),
        )
    return found[0]


def pr_dispatch_ids(dispatch_id: str, branch: str, messages: Optional[List[str]]) -> Tuple[List[str], str]:
    """The dispatches that built in a PR, and how far its commits were read.

    The dispatch of the request, the one the head branch names, and each
    ``Dispatch-ID:`` line of ``messages`` (None: the commits were not read).
    ``gh`` lists the first 100 commits and says nothing about the rest.
    """
    on_branch = _DISPATCH_BRANCH.search(_text(branch))
    ids = [_text(dispatch_id), on_branch.group(1) if on_branch else ""]
    for message in messages or ():
        ids.extend(_DISPATCH_LINE.findall(message))
    commits = "not_read" if messages is None else "read" if len(messages) < 100 else "first_100_only"
    return [did for did in dict.fromkeys(ids) if did], commits


def with_pr_builders(builder: BuilderVendor, ids: List[str], commits: str, *, data_dir: Path) -> BuilderVendor:
    """``builder`` with every build among ``ids`` whose vendor never reviews itself.

    A spec counts when its provider or its model names such a vendor, also when
    the two contradict each other. An id whose spec is absent or names no maker
    is ``skipped`` on the record, with the reason; one whose spec cannot be
    read or parsed is named under ``unreadable`` too.
    """
    builds: List[BuilderVendor] = []
    skipped: Dict[str, str] = {}
    unreadable: Dict[str, str] = {}
    for did in ids:
        specs, why_none = dispatch_spec_paths(did, data_dir=data_dir)
        if not specs:
            skipped[did] = why_none
            if specs is None:
                unreadable[did] = why_none
        for build in (_builder_from_spec_file(did, path, Path(data_dir)) for path in specs or ()):
            own = {vendor_of(build.provider), vendor_of(build.model)} & NEVER_REVIEWS_ITSELF_VENDORS
            if own:
                builds.append(replace(build, vendor=own.pop()))
            elif not build.applies:
                skipped[did] = build.reason
                if build.unreadable:
                    unreadable[did] = build.reason
    return replace(builder, own_vendor_builds=tuple(builds), pr_builders={
        "dispatch_ids": ids, "commits": commits, "skipped": skipped,
        "never_reviews_itself": [
            {"dispatch_id": b.dispatch_id, "vendor": b.vendor, "builder_model": b.effective_model or None} for b in builds
        ],
        **({"unreadable": unreadable} if unreadable else {}),
    })


def _builds_of_reviewers_vendor(gate: str, builder: Optional[BuilderVendor]) -> List[BuilderVendor]:
    vendor = gate_vendor(gate)
    if builder is None or vendor is None:
        return []
    return [build for build in (builder, *builder.own_vendor_builds) if build.vendor == vendor]


def vendor_match_hop(gate: str, builder: Optional[BuilderVendor]) -> Optional[Dict[str, Any]]:
    """The takeover hop for ``gate`` when it may not read what ``builder`` built, else None.

    A reviewer of another vendor, or of the builder's vendor on a different
    model, is not passed over. Same vendor with either model unknown is (fail
    closed), and the hop says which. Listed gates may run a known equal model.
    A vendor of NEVER_REVIEWS_ITSELF_VENDORS is passed over on every model, for
    every build of its own in the PR, unless the gate is listed; so it is when
    the PR's builds were not all read. A known build's reason comes first.
    """
    hops = (_build_hop(gate, build) for build in _builds_of_reviewers_vendor(gate, builder))
    return next((hop for hop in hops if hop is not None), None) or _unread_hop(gate, builder)


def _unread_history(gate: str, builder: Optional[BuilderVendor]) -> str:
    """What of the PR's builds was not read, for a vendor that never reviews itself; else "".

    A builder without ``pr_builders`` was not asked about a PR (``with_pr_builders``).
    """
    if builder is None or builder.pr_builders is None or gate_vendor(gate) not in NEVER_REVIEWS_ITSELF_VENDORS:
        return ""
    commits = builder.pr_builders.get("commits")
    missing = [] if commits == "read" else [
        "only the first 100 commits of the PR were read" if commits == "first_100_only"
        else "the commits of the PR were not read"
    ]
    missing.extend(
        f"the spec of dispatch {did} was not read ({why})"
        for did, why in builder.pr_builders.get("unreadable", {}).items()
    )
    return "; ".join(missing)


def _unread_hop(gate: str, builder: Optional[BuilderVendor]) -> Optional[Dict[str, Any]]:
    """The hop for ``gate`` over a PR whose builds were not all read, unless the gate is listed."""
    missing = _unread_history(gate, builder)
    if not missing or gate in same_model_gates()[0]:
        return None
    return {
        "gate": gate,
        "reason": PR_BUILDERS_UNKNOWN_REASON,
        "status": MODEL_MATCH_STATUS,
        "builder_model": builder.effective_model or None,
        "reviewer_model": gate_lane_contract.gate_model(gate) or None,
        "detail": f"{gate} cannot be shown not to read a build of its own vendor: {missing}",
    }


def _build_hop(gate: str, builder: BuilderVendor) -> Optional[Dict[str, Any]]:
    """The hop for ``gate`` over one build of its own vendor, or None when it may read that build."""
    allowed, _source = same_model_gates()
    reviewer_model = gate_lane_contract.gate_model(gate) or ""
    names = (("builder", builder.effective_model), ("reviewer", reviewer_model))
    served = {who: comparable_model_name(name) for who, name in names}
    unresolved = [(who, name) for who, name in names if not served[who]]
    never = builder.vendor in NEVER_REVIEWS_ITSELF_VENDORS and gate not in allowed
    if not never and not unresolved and (served["builder"] != served["reviewer"] or gate in allowed):
        return None
    return {
        "gate": gate,
        "reason": NEVER_REVIEWS_ITSELF_REASON if never else MODEL_UNKNOWN_REASON if unresolved else MODEL_MATCH_REASON,
        "status": MODEL_MATCH_STATUS,
        "builder_model": builder.effective_model or None,
        "reviewer_model": reviewer_model or None,
        "detail": (
            f"{gate} is a {builder.vendor} reviewer on {reviewer_model or '(unknown model)'} and dispatch "
            f"{builder.dispatch_id} built in this PR on {builder.provider or '?'}/"
            f"{builder.effective_model or '(unknown model)'}: {builder.vendor} never reviews its own build, on whatever model"
        ) if never else _model_match_detail(
            gate, builder.vendor or "", reviewer_model, builder, unresolved, served["builder"]),
    }


def same_vendor_record(gate: str, builder: Optional[BuilderVendor], record: Dict[str, Any]) -> Dict[str, Any]:
    """``record`` (a seat's ``builder_vendor``) as it reads when ``gate`` fills the seat.

    A known different model says model_differs; a permitted equal model says
    same_model_allowed with the setting's source, and so does the record of a
    listed gate whose vendor never reviews itself, on another model too.
    Unknown models grant nothing. A listed gate that reads a PR whose builds
    were not all read names the setting's source. When an earlier build of the
    reviewer's vendor decided, ``decided_by`` names it (``builder_model`` stays
    the request's). Any other record comes back unchanged.
    """
    builds = _builds_of_reviewers_vendor(gate, builder)
    if _unread_history(gate, builder):
        allowed, source = same_model_gates()
        if gate in allowed:
            record = {**record, "same_model_gates_source": source}
    if builder is None or not builds:
        return record
    allowed, source = same_model_gates()
    reviewer_model = gate_lane_contract.gate_model(gate)
    built, reviewed = [comparable_model_name(b.effective_model) for b in builds], comparable_model_name(reviewer_model)
    by_setting = reviewed in built or gate_vendor(gate) in NEVER_REVIEWS_ITSELF_VENDORS
    if not all(built) or not reviewed or (by_setting and gate not in allowed):
        return record
    decider = next((b for b, name in zip(builds, built) if name == reviewed), builds[0])
    earlier = by_setting and decider.dispatch_id != builder.dispatch_id
    return {
        **record,
        **({"decided_by": {"dispatch_id": decider.dispatch_id, "builder_model": decider.effective_model}}
           if earlier else {}),
        "rule": "same_model_allowed" if reviewed in built else RULE_MODEL_DIFFERS,
        **({"same_model_gates_source": source} if by_setting else {}),
        "builder_model": builder.effective_model or None,
        "reviewer_model": reviewer_model,
    }


def _model_match_detail(
    gate: str, reviewer_vendor: str, reviewer_model: str, builder: BuilderVendor,
    unresolved: list, served: str,
) -> str:
    head = (
        f"{gate} is a {reviewer_vendor} reviewer on {reviewer_model or '(unknown model)'} and the head was "
        f"built by {builder.provider or '?'}/{builder.effective_model or '(unknown model)'} "
        f"({builder.vendor}, dispatch {builder.dispatch_id}): "
    )
    if unresolved:
        causes = [
            f"the {who} model is unknown" if is_unknown_model(name)
            else f"the {who} model {name!r} does not resolve to a model the registry knows"
            for who, name in unresolved
        ]
        return head + (
            f"{' and '.join(causes)}, so it cannot be shown to differ from the builder's and the reviewer "
            "is passed over"
        )
    return head + f"the registry answers both with {served}, and a reviewer never runs the model that built the head"


def _receipt_model(dispatch_id: str, data_dir: Path) -> str:
    """The model the build of ``dispatch_id`` ran, from its latest receipt in ``data_dir``; "" if none names one.

    The review decision runs in another process than the build, so neither the
    review process's environment nor a lane constant says what the build ran.
    The receipt does: ``model_resolved`` (the id the harness reported) when
    present, else ``model`` (what the provider lanes write).
    """
    ledger = Path(data_dir) / "state" / "t0_receipts.ndjson"
    latest: Optional[Dict[str, Any]] = None
    try:
        with ledger.open("r", encoding="utf-8", errors="replace") as handle:
            for line in handle:
                if dispatch_id not in line:
                    continue
                try:
                    receipt = json.loads(line)
                except ValueError:
                    # vnx-silent-except: a torn ledger line names no model; the builder model stays unknown, which fails closed
                    continue
                if (isinstance(receipt, dict) and receipt.get("dispatch_id") == dispatch_id
                        and not is_review_gate_line(receipt)):
                    latest = receipt
    except OSError:
        # vnx-silent-except: an unreadable ledger leaves the builder model unknown, which fails closed
        return ""
    if latest is None:
        return ""
    if latest.get("event_type") == "dispatch_started" or latest.get("model_source") == "planned":
        return ""  # a planned model is not the model that ran (ADR-119 decision 2)
    return _text(latest.get("model_resolved")) or _text(latest.get("model"))


def builder_model(model: str, dispatch_id: str, data_dir: Path) -> str:
    """The model a build with spec ``model`` ran; "" when it cannot be named.

    A real model in the spec decides. A placeholder (the lane picks its own) is
    read from the build's receipt. An unknown sentinel names nothing.
    """
    if model.lower() in _MODEL_PLACEHOLDERS:
        model = _receipt_model(dispatch_id, data_dir)
    return "" if is_unknown_model(model) else model


def _builder_from_spec_file(dispatch_id: str, spec_path: Path, data_dir: Path) -> BuilderVendor:
    try:
        data = json.loads(spec_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return BuilderVendor(
            dispatch_id, None, f"{spec_path} cannot be read: {exc}", source=str(spec_path), unreadable=True)
    if not isinstance(data, dict):
        return BuilderVendor(
            dispatch_id, None, f"{spec_path} is not a JSON object", source=str(spec_path), unreadable=True)
    provider, model = _text(data.get("provider")), _text(data.get("model"))
    vendor, reason = vendor_from_spec(provider, model)
    return BuilderVendor(
        dispatch_id, vendor, reason, provider=provider, model=model, source=str(spec_path),
        effective_model=builder_model(model, dispatch_id, data_dir),
    )


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""
