"""Class and mechanism of one review finding, from two ordered rule tables.

Track ``leerlus-leest-reviewbevindingen``. No model call and no state: the answer
is recomputed from the raw finding on every call, so editing a table row also
re-classifies history. A finding no row matches is ``unclassified``; a finding no
mechanism of its class matches is ``generic``.

All regexes run on lower-cased text with its whitespace collapsed.
"""
from __future__ import annotations

import re
from fnmatch import fnmatchcase
from typing import NamedTuple, Optional, Tuple

from review_finding_source import Finding

CLASSES = ("KC", "NSF", "NSL", "EI", "TP", "RACE", "OTHER")
UNCLASSIFIED = "unclassified"
GENERIC = "generic"

# The rubric classes that point at one finding class. The others (T7 among them)
# span several classes and so break no tie.
TAG_CLASSES = {"T1": "RACE", "T6": "NSF", "T8": "NSL"}
_TAG_RE = re.compile(r"missing_risk_class:\s*(T\d+)")
_TAG_PREFIX_RE = re.compile(r"^\s*missing_risk_class:\s*t\d+\b\s*[—–:-]*\s*")


class ClassRule(NamedTuple):
    cls: str
    pattern: str
    file_glob: str = ""


class Mechanism(NamedTuple):
    name: str
    cls: str
    match: Tuple[str, ...]
    covered_by: Tuple[str, ...]
    suggested_rule: str


# Ordered: the first matching row wins, unless the rubric tag names another matching row's class.
CLASS_RULES: Tuple[ClassRule, ...] = (
    ClassRule("NSL", r"\b(leak\w*|expos\w+|logs?|logged)\b.{0,80}\b(token|secret|password|api key)\b"),
    ClassRule("NSL", r"\b(token|secret|password|api key)\b.{0,80}\b(leak\w*|expos\w+|logged)\b"),
    ClassRule("TP", r"\bas (proof|evidence)\b|keyword co-occurrence|\bsuccess whenever\b"),
    ClassRule("TP", r"without (an )?actual\b|\bpass without\b"),
    ClassRule("KC", r"contradicts|\bclaim\b", "*.md"),
    ClassRule("RACE", r"\bconcurren\w+|\brace\b|\binterleav\w+|compare-and-set|\btoctou\b"),
    ClassRule("RACE", r"\b(different|earlier|obsolete) (snapshot|inode)\b|stale contents"),
    ClassRule("RACE", r"\b(is|while|are) (still )?(pending|running)\b|\bduring (ci\b|the request|an? [\w ]{0,20}(send|save|write|run)\b)"),
    ClassRule("RACE", r"commits before|crash\w* after|undo crashes|before commit\b|\bimmutable\b"),
    ClassRule("NSF", r"\bsilent\w*|\bswallow\w*|read failures?|\|\| true"),
    ClassRule("NSF", r"only (remaining |live )?copy|\bdefaulting\b|does not convert"),
    ClassRule("NSF", r"missing, .{0,40}status|before .{0,20}\bsend succeeds"),
    ClassRule("EI", r"symlink|traversal|'\.\.'|absolute path|path join|path boundar|filesystem boundary"),
    ClassRule("EI", r"\btorn\b|unterminated|trailing newline|\bmalformed\b|typeerror"),
    ClassRule("EI", r"\bbypass\w*|\bmisses\b|\brecogni[sz]e\b|\bterminator\b"),
    ClassRule("EI", r"accepts? .{0,60}\b(only|containing)\b|without (checking|validating)|\bunvalidated\b"),
    ClassRule("EI", r"falsely pass|without an exit code"),
    ClassRule("KC", r"contradicts|\bcontract\b|\bignores (that|the)\b|\bomits\b"),
    ClassRule("KC", r"\b(these|other|existing) callers\b|\bcallers? (skip|still|never)"),
    ClassRule("KC", r"does not enforce|without applying|\badvertised\b|leaves .{0,40}incomplete"),
)

MECHANISMS: Tuple[Mechanism, ...] = (
    Mechanism(
        "commit_before_audit_event", "RACE",
        (r"commits before .{0,60}(event|record|audit)", r"(event|audit) insert fails"),
        (r"(event|audit record) .{0,60}same transaction", r"commit .{0,40}atomically with .{0,20}(event|audit)"),
        "Write a state change and its audit event atomically; prove it with a test where the event write fails.",
    ),
    Mechanism(
        "pending_ui_state_overwrite", "RACE",
        (r"while .{0,40}(save|request) .{0,30}pending", r"\b(edits?|changes?|input) (made|typed|entered) while\b"),
        (r"while (a |the )?(request|save) is (pending|in flight)",),
        "Apply a response only to the state it was sent for; prove it with an edit made while it is pending.",
    ),
    Mechanism(
        "stale_snapshot_write_back", "RACE",
        (r"(earlier|stale|obsolete|different) (snapshot|inode|contents)", r"stale contents"),
        (r"snapshot read outside the lock", r"stale snapshot"),
        "Never write back a snapshot read outside the lock; prove it with a test of the lock scope.",
    ),
    Mechanism(
        "unlocked_read_check_write", "RACE",
        (r"\bconcurren\w+", r"compare-and-set", r"\binterleav\w+", r"read-check-write", r"without synchroni"),
        (r"check and the write .{0,40}under one lock", r"read-modify-write"),
        "Run a check and the write it guards under one lock; prove the read-modify-write is atomic.",
    ),
    Mechanism(
        "swallowed_exception", "NSF",
        (r"\bswallow\w*", r"silently (discards|swallows)", r"catch \(\w*\) \{ return", r"does not convert"),
        (r"failure stays visible", r"\bswallow\w*"),
        "Keep every caught failure visible to the caller; prove it with a test where the call raises.",
    ),
    Mechanism(
        "read_failure_as_empty", "NSF",
        (r"read failures?\b", r"\|\| true", r"as an empty"),
        (r"never return .{0,80}empty result for a failure", r"a read that fails"),
        "Never read a failed read as empty; prove it with a test where the read fails visibly.",
    ),
    Mechanism(
        "delete_without_surviving_copy", "NSF",
        (r"only (remaining )?copy", r"deletes? .{0,60}(last|only) "),
        (r"delete .{0,60}only after .{0,40}(copy|restore) .{0,20}verified",),
        "Delete a copy only after the other copy is verified; prove it with a test where the restore fails.",
    ),
    Mechanism(
        "symlink_or_dotdot_path", "EI",
        (r"symlink", r"traversal", r"'\.\.'", r"path join", r"filesystem boundary"),
        (r"symlink", r"path join"),
        "Validate an id or path before use; prove `..`, an absolute path and a symlink are refused.",
    ),
    Mechanism(
        "torn_ledger_tail", "EI",
        (r"\btorn\b", r"unterminated", r"trailing newline"),
        (r"\btorn\b", r"unterminated", r"short write"),
        "Check the ledger tail before appending; prove it with an unterminated last line.",
    ),
    Mechanism(
        "unchecked_value_type", "EI",
        (r"typeerror", r"malformed enum", r"non-string"),
        (r"validate .{0,20}types? before", r"wrong[- ]typed? (value|input)"),
        "Check the type of an external value before using it; prove it with a list where a string belongs.",
    ),
    Mechanism(
        "command_form_not_matched", "EI",
        (r"option terminator", r"shell (quoting|executes)", r"invocations", r"hard-stop bypass"),
        (r"quoted, path-qualified", r"every (command|invocation) form"),
        "Tokenise a command before matching it; prove quoted, path-qualified and `--` forms are caught.",
    ),
    Mechanism(
        "doc_contradicts_behaviour", "KC",
        (r"contradicts", r"documented .{0,60}(but|although)"),
        (r"doc\w* .{0,60}match\w* the (code|behaviour)", r"updates that document"),
        "Check every documented claim against the code path; prove each claim with the line or test behind it.",
    ),
    Mechanism(
        "contract_field_not_enforced", "KC",
        (r"pinned (contract|schema)", r"schema requires", r"(promised|advertised) .{0,30}contract"),
        (r"every (required )?field of the (contract|schema)",),
        "Enforce every field of a pinned contract; prove it with one rejected case per field.",
    ),
    Mechanism(
        "caller_not_updated", "KC",
        (r"\b(these|other|existing) callers\b", r"\bcallers? (skip|still|never)", r"enforce the new guarantee"),
        (r"handled by every caller", r"caller list"),
        "Carry a changed guarantee to every caller and reader; prove it with the `rg` list.",
    ),
    Mechanism(
        "proof_is_keyword_cooccurrence", "TP",
        (r"keyword co-occurrence", r"accepted as proof", r"success whenever", r"without validating the reported"),
        (r"positive evidence of the (action|attempt)", r"co-occurrence"),
        "Accept proof only from evidence of the action itself; prove that look-alike text is refused.",
    ),
    Mechanism(
        "secret_in_output", "NSL",
        (r"(leak|expos)\w* .{0,40}(token|secret|password)", r"(token|secret|password) .{0,60}(leak|expos)"),
        (r"scrub .{0,20}before truncat", r"mask .{0,30}before (logging|truncat)"),
        "Scrub secrets from the full text before truncating or logging; prove it at the cut boundary.",
    ),
)


def _normalised(text: object) -> str:
    """Lower-cased text without the rubric prefix; ``""`` (matches no row) when it is not a string."""
    if not isinstance(text, str):
        return ""
    return _TAG_PREFIX_RE.sub("", " ".join(text.split()).lower())


def _finding_class(text: str, file_path: str, rubric_tag: str) -> str:
    matched = [
        rule.cls for rule in CLASS_RULES
        if (not rule.file_glob or fnmatchcase(file_path, rule.file_glob)) and re.search(rule.pattern, text)
    ]
    if not matched:
        return UNCLASSIFIED
    tag = _TAG_RE.match(rubric_tag)
    preferred = TAG_CLASSES.get(tag.group(1)) if tag else None
    return preferred if preferred in matched else matched[0]


def classify(finding: Finding) -> Tuple[str, str]:
    """``(class, mechanism)``; the mechanism is always one of the class's rows or ``generic``."""
    text = _normalised(finding.text)
    cls = _finding_class(text, finding.file_path, finding.rubric_tag)
    for mechanism in MECHANISMS:
        if mechanism.cls == cls and any(re.search(pattern, text) for pattern in mechanism.match):
            return cls, mechanism.name
    return cls, GENERIC


def pattern_key(finding: Finding) -> Optional[Tuple[str, str]]:
    """What two findings must share to be the same pattern; ``None`` for ``generic``, which equals nothing."""
    cls, mechanism = classify(finding)
    return None if mechanism == GENERIC else (cls, mechanism)
