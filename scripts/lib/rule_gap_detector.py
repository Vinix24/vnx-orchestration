"""Review patterns that recur across PRs and that nobody told the builder.

Track ``leerlus-leest-reviewbevindingen``. Read-only and fleet-wide: several
``(project_id, data_dir)`` stores in, one :class:`RuleGaps` out. A gap is a claim
that the builder was not told, so whatever cannot show that (no instruction, no
role file, no footer, an unreadable store) yields no gap and is counted.
"""
from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Dict, List, Mapping, Optional, Sequence, Set, Tuple

import review_rounds
from finding_pattern_class import MECHANISMS, pattern_key
from review_finding_source import COUNT_NAMES, Finding, builder_dispatch_dir, read_review_findings

MIN_PRS = 2
WINDOW_DAYS = 28
PLANTED_DISPATCH_GLOBS = ("*planted-bugs*",)
FOOTER_PATH = Path("scripts") / "lib" / "prompts" / "worker_footer.md"
GAP_COUNT_NAMES = (
    "coverage_unverified", "instruction_covered", "role_file_missing", "footer_unreadable",
    "project_unreadable", "stale_or_undated", "planted_bugs_skipped",
)
_BRANCH_PREFIX = "dispatch/"
_ROLE_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*")
_COVERED, _UNVERIFIED, _UNTOLD = "covered", "unverified", "untold"

PR = Tuple[str, int]
Key = Tuple[str, str, str]  # (role, class, mechanism)
Store = Tuple[str, Optional[Path]]


@dataclass(frozen=True)
class Pattern:
    role: str
    cls: str
    mechanism: str
    prs: Tuple[PR, ...]
    finding_ids: Tuple[str, ...]


@dataclass(frozen=True)
class RuleGaps:
    gaps: Tuple[Pattern, ...]
    recurs_despite_rule: Tuple[Pattern, ...]
    role_file_missing: Tuple[str, ...]
    project_unreadable: Tuple[str, ...]
    stores_read: int
    counts: Mapping[str, int]


def _read_text(path: Path) -> Optional[str]:
    """The text, whitespace collapsed and lower-cased as the rules expect; ``None`` when unreadable or blank."""
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):  # vnx-silent-except: every caller counts None as unverified or missing
        return None
    return " ".join(text.split()).lower() or None


def _covers(mechanism: str, text: str) -> bool:
    row = next(m for m in MECHANISMS if m.name == mechanism)
    return any(re.search(pattern, text) for pattern in row.covered_by)


def _dispatch_id(finding: Finding) -> str:
    branch = finding.branch
    return branch[len(_BRANCH_PREFIX):] if branch.startswith(_BRANCH_PREFIX) else ""


def _instruction_status(data_dir: Path, finding: Finding, mechanism: str) -> str:
    try:
        folder = builder_dispatch_dir(data_dir, _dispatch_id(finding))
        path = (folder / "instruction.md").resolve() if folder else None
    except OSError:  # vnx-silent-except: unverified is counted by the caller
        return _UNVERIFIED
    text = _read_text(path) if path and path.is_relative_to(folder) else None
    if text is None:
        return _UNVERIFIED
    return _COVERED if _covers(mechanism, text) else _UNTOLD


def _in_window(recorded_at: str, now: datetime) -> bool:
    try:
        recorded = datetime.fromisoformat(recorded_at.replace("Z", "+00:00"))
    except ValueError:  # vnx-silent-except: the caller counts stale_or_undated
        return False
    return recorded.tzinfo is not None and now - recorded <= timedelta(days=WINDOW_DAYS)


class _Collector:
    """The findings of all stores, grouped per pattern and PR with what their instructions said."""

    def __init__(self, now: datetime) -> None:
        self.now = now
        self.counts: Counter = Counter({name: 0 for name in COUNT_NAMES + GAP_COUNT_NAMES})
        self.groups: Dict[Key, Dict[PR, List[Tuple[str, str]]]] = {}  # (status, finding_id)
        self.unreadable: Set[str] = set()
        self.planted: Set[PR] = set()
        self.stores_read = 0

    def read_store(self, project_id: str, data_dir: Optional[Path]) -> None:
        try:
            if data_dir is None or not Path(data_dir).is_dir():
                self.unreadable.add(project_id)
                return
            source = read_review_findings(project_id, data_dir=data_dir)
        except (OSError, review_rounds.StoreConflict):  # vnx-silent-except: reported as project_unreadable
            self.unreadable.add(project_id)
            return
        self.stores_read += 1
        self.counts.update(source.counts)
        planted = {(f.project_id, f.pr_number) for f in source.findings
                   if any(fnmatchcase(_dispatch_id(f), glob) for glob in PLANTED_DISPATCH_GLOBS)}
        self.planted |= planted
        for finding in source.findings:
            if (finding.project_id, finding.pr_number) not in planted:
                self._add(Path(data_dir), finding)

    def _add(self, data_dir: Path, finding: Finding) -> None:
        key = pattern_key(finding)
        if key is None or finding.role is None:
            return
        if not _in_window(finding.recorded_at, self.now):
            self.counts["stale_or_undated"] += 1
            return
        status = _instruction_status(data_dir, finding, key[1])
        prs = self.groups.setdefault((finding.role, *key), {})
        prs.setdefault((finding.project_id, finding.pr_number), []).append((status, finding.finding_id))

    def candidates(self) -> List[Pattern]:
        """The patterns with ``MIN_PRS`` PRs whose builder was verifiably not told, sorted."""
        found, covered, unverified = [], set(), set()
        for key in sorted(self.groups):
            untold: Dict[PR, List[str]] = {}
            for pr, seen in self.groups[key].items():
                statuses = {status for status, _ in seen}
                if _COVERED in statuses:
                    covered.add(pr)
                elif _UNVERIFIED in statuses:
                    unverified.add(pr)
                else:
                    untold[pr] = [finding_id for _, finding_id in seen]
            if len(untold) >= MIN_PRS:
                ids = sorted({i for per_pr in untold.values() for i in per_pr})
                found.append(Pattern(*key, prs=tuple(sorted(untold)), finding_ids=tuple(ids)))
        self.counts["instruction_covered"] = len(covered)
        self.counts["coverage_unverified"] = len(unverified)
        return found


def detect_rule_gaps(stores: Sequence[Store], *, repo_root: Path, now: datetime) -> RuleGaps:
    """The rule gaps over ``stores``; ``now`` is timezone-aware, a ``None`` data dir is an unreadable store."""
    collector = _Collector(now)
    for project_id, data_dir in stores:
        collector.read_store(project_id, data_dir)
    footer = _read_text(Path(repo_root) / FOOTER_PATH)
    gaps: List[Pattern] = []
    recurs: List[Pattern] = []
    missing: Set[str] = set()
    counts = collector.counts
    for pattern in collector.candidates():
        role_file = Path(repo_root) / "agents" / pattern.role / "CLAUDE.md"
        rules = _read_text(role_file) if _ROLE_RE.fullmatch(pattern.role) else None
        if rules is None:
            missing.add(pattern.role)
        elif _covers(pattern.mechanism, rules) or (footer and _covers(pattern.mechanism, footer)):
            recurs.append(pattern)
        elif footer is None:
            counts["footer_unreadable"] = 1
        else:
            gaps.append(pattern)
    counts["role_file_missing"] = len(missing)
    counts["project_unreadable"] = len(collector.unreadable)
    counts["planted_bugs_skipped"] = len(collector.planted)
    return RuleGaps(
        gaps=tuple(gaps), recurs_despite_rule=tuple(recurs), role_file_missing=tuple(sorted(missing)),
        project_unreadable=tuple(sorted(collector.unreadable)), stores_read=collector.stores_read,
        counts=dict(counts))
