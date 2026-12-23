"""Content check before a review gate, plan gate or panel seat starts (ADR-117 decision 3): classes ``client`` and ``personal``."""
import os
import sys
from pathlib import Path
from typing import Optional

import content_class as cc
import provider_switch as ps
from review_read_deny import REASON as _READ_DENY, ReadDenyUnavailable, checked_boundary
from vnx_paths import project_id_from_state_dir, resolve_paths

REASON = "content_class_provider"
DIFF = "diff"  # the text holds a diff of the project: a path it names is not its content. Any other kind is strict.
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


def _closed(provider: str, text: str, kind: Optional[str], project_id: Optional[str], root: Path, boundary: cc.Boundary) -> Optional[tuple]:
    """(class, source) of what closes this provider, or None. Raises on an input that cannot be read or resolved."""
    if not isinstance(text, str): raise TypeError("no text")
    if boundary.canary_token and boundary.canary_token in text:
        return cc.PERSONAL, cc.SRC_CANARY
    places = [cc._folded(place) for place in (Path(os.path.abspath(root)), Path(root).resolve(strict=True))]
    roots = [*((cc.PERSONAL, r) for r in boundary.personal_roots), *((cc.CLIENT, r) for r in boundary.client_roots), *boundary.written_roots]
    under = {cls for cls, r in roots if any(cc._under(place, cc._folded(r)) for place in places)}
    if cc.PERSONAL in under:
        return cc.PERSONAL, cc.SRC_PERSONAL_ROOT
    ids = {project_id, cc.classify_path(root, boundary, quiet=True).project_id} - {None, ""}
    if not ids: raise LookupError("no project id")
    for pid in ids:  # an exception opens exactly its own project id
        client = cc._folded(Path(pid)) in {cc._folded(Path(item)) for item in boundary.client_project_ids}
        opened = {cc._family(name) for name in cc.allowed_exception_providers(pid, boundary)} - {None}
        if (client or cc.CLIENT in under) and cc._family(provider) not in opened:
            return cc.CLIENT, cc.SRC_CLIENT_PROJECT_ID if client else cc.SRC_CLIENT_ROOT
    named = None if kind == DIFF else next(cc._text_origins(text, boundary), None)
    return named and (named.cls, named.source)


def review_refusal(provider: str, *, text: str, project_id: Optional[str], project_root: Optional[Path], kind: Optional[str] = None,
                   boundary: Optional[cc.Boundary] = None) -> Optional[str]:
    """Why ``provider`` may not start on ``text`` (masked; never the text or a path), or None. Never raises: an exception refuses.
    ``project_root`` None is the project of this process. AO-1b replaces this body by a call to ``work_refusal``."""
    try:
        if is_inside(provider): return None
        boundary = boundary or _boundary()
        if boundary.file_state == "missing":
            if not cc._unconfigured_notice_given:
                print("warning: the content boundary is not configured; no review start is stopped", file=sys.stderr)
            cc._unconfigured_notice_given = True
            return None
        if boundary.file_state != "good": raise ReadDenyUnavailable("a malformed key")
        project_root = project_root or Path(resolve_paths()["PROJECT_ROOT"])
        cls, source, advice = *(_closed(provider, text, kind, project_id, project_root, boundary) or (None, None)), _ADVICE
    except ReadDenyUnavailable as exc:
        cls, source, problem = cc.UNKNOWN, "boundary_file_unusable", str(exc).removeprefix(f"{_READ_DENY}: ")
        advice = f"the content boundary file exists but cannot be used ({problem}); the operator repairs it; until then use a Claude or local seat"
    except Exception as exc:  # fail closed: a check that cannot decide refuses
        cls, source, advice = cc.UNKNOWN, f"check_failed:{type(exc).__name__}", f"the content could not be checked; {_ADVICE}"
    return cc._content_line(cls, provider, project_id, source, advice) if cls else None


def require(provider: str, text: str, *, state_dir: Path, project_root: Optional[Path] = None, kind: Optional[str] = None) -> None:
    """Right before a start: raise ``ContentRefused`` when ``provider`` may not get ``text``. ``state_dir`` names the project."""
    reason = review_refusal(provider, text=text, project_id=project_id_from_state_dir(state_dir), project_root=project_root, kind=kind)
    if reason: raise ContentRefused(reason)
