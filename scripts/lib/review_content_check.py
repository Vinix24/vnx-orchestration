"""Content check before a review gate, plan gate or panel seat starts (ADR-117 decision 3): the rules of ``content_class.work_refusal``."""
import sys
from pathlib import Path
from typing import Callable, Optional

import client_name_check as names
import content_class as cc
import provider_switch as ps
from content_observed import record_content_observed
from review_read_deny import REASON as _READ_DENY, ReadDenyUnavailable, checked_boundary
from vnx_paths import project_id_from_state_dir, resolve_paths

REASON = "content_class_provider"
DIFF = "diff"  # the text holds a diff of the project: a path it names is not its content, a client domain is. Any other kind is strict.
REJECT_CODE = f"REJECT [{REASON}]"  # in the refusal line of a ``provider_dispatch`` child, which its parent reads back
_ADVICE = "use a Claude or local seat; for a client project the operator chooses the reviewer"

class ContentRefused(ps.ProviderDisabledError):
    """The seat may not start. By type a switch refusal and its own decision, so every route books it as one, under ``REASON``."""
    refusal_reason = REASON

    def __init__(self, reason: str) -> None:
        RuntimeError.__init__(self, reason)
        self.decision = self

    def detail(self) -> str:
        return str(self)

def is_inside(provider: object) -> bool:
    """Claude or a local model. Every other family, and an identifier nobody knows, is an outside provider."""
    return cc._family(provider) in (ps.CLAUDE, ps.LOCAL)

def _boundary() -> cc.Boundary:
    """The boundary, good or absent; ``ReadDenyUnavailable`` names what is wrong with a file that is there."""
    data, boundary = checked_boundary(absent_ok=True)[0] or {}, cc.load_boundary()
    if data.get("client_project_ids", []) != [] and not cc._is_string_list(data["client_project_ids"]):
        raise ReadDenyUnavailable("client_project_ids is not a list of non-empty strings")
    if boundary.file_state != "good" and (data or boundary.file_state != "missing"):
        raise ReadDenyUnavailable(cc._rule_rows(data, "provider_work_rules", cc._provider_work_row)[1] or "it changed or is no file")
    return boundary

def _client_domain_refusal(provider: str, text: str, project_id: Optional[str], boundary: cc.Boundary) -> Optional[str]:
    """Why the full text, a diff too, may not leave: it holds a client domain, or a list cannot be used. Never names a domain."""
    problem = boundary.client_name_lists_error
    if not problem and boundary.client_name_lists is None:
        return names.notice_absent()
    try:
        found = 0 if problem else names.client_places(text, names.load_names(boundary.client_name_lists))
    except names.NameListUnusable as exc:
        problem = str(exc)
    if problem:
        return cc._content_line(cc.UNKNOWN, provider, project_id, "client_name_list_unusable",
                                f"a list of client_name_lists cannot be used ({problem}); the operator repairs it; until then use a Claude or local seat")
    return cc._content_line(cc.CLIENT, provider, project_id, "client_domain_in_text", f"places={found}") if found else None

def review_refusal(provider: str, *, text: str, project_id: Optional[str], project_root: Optional[Path], kind: Optional[str] = None,
                   boundary: Optional[cc.Boundary] = None, observed: Optional[Callable[[str, str], None]] = None) -> Optional[str]:
    """Why ``provider`` may not start on ``text`` (masked; never the text or a path), or None. Never raises: an exception refuses.
    ``project_root`` None is the project of this process. ``work_refusal`` holds the rules; ``observed`` is passed on to it."""
    try:
        if is_inside(provider) or cc._family(provider) == ps.TOOLING: return None
        boundary = boundary or _boundary()
        if boundary.file_state == "missing":
            if not cc._unconfigured_notice_given:
                print("warning: the content boundary is not configured; no review start is stopped", file=sys.stderr)
            cc._unconfigured_notice_given = True
            return None
        if boundary.file_state != "good": raise ReadDenyUnavailable("a malformed key")
        project_root = project_root or Path(resolve_paths()["PROJECT_ROOT"])
        if not isinstance(text, str): raise TypeError("no text")
        if refusal := _client_domain_refusal(provider, text, project_id, boundary): return refusal
        if kind == DIFF and not (boundary.canary_token and boundary.canary_token in text): text = ""
        return cc.work_refusal(provider, text=text, project_id=project_id, project_root=project_root, boundary=boundary, observed=observed)
    except ReadDenyUnavailable as exc:
        cls, source, problem = cc.UNKNOWN, "boundary_file_unusable", str(exc).removeprefix(f"{_READ_DENY}: ")
        advice = f"the content boundary file exists but cannot be used ({problem}); the operator repairs it; until then use a Claude or local seat"
    except Exception as exc:  # fail closed: a check that cannot decide refuses
        cls, source, advice = cc.UNKNOWN, f"check_failed:{type(exc).__name__}", f"the content could not be checked; {_ADVICE}"
    return cc._content_line(cls, provider, project_id, source, advice)

def require(provider: str, text: str, *, state_dir: Path, project_root: Optional[Path] = None, kind: Optional[str] = None,
            start_id: Optional[str] = None) -> None:
    """Right before a start: raise ``ContentRefused`` when ``provider`` may not get ``text``. ``state_dir`` names the project.
    ``start_id``: this is the last check before the start, so work that ``observe`` lets through gets its ledger line."""
    project_id, seen = project_id_from_state_dir(state_dir), []
    reason = review_refusal(provider, text=text, project_id=project_id, project_root=project_root, kind=kind, observed=lambda *found: seen.append(found))
    if reason: raise ContentRefused(reason)
    for cls, source in seen if start_id else ():
        record_content_observed(state_dir, dispatch_id=start_id, project_id=project_id, provider=provider, cls=cls, source=source)
