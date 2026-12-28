#!/usr/bin/env python3
"""CI check: every entry in scripts/ci/test_exclusions.txt carries a reason and an end.

The full-suite CI sweep (profile-a in .github/workflows/vnx-ci.yml) excludes a
set of test files that are red on main; the explicit list lives in
scripts/ci/test_exclusions.txt. The file's own header promises "nothing is
excluded silently", but a path on its own does not say WHY it is excluded.

This gate enforces the invariant: every entry must carry an inline ``#
<reason>`` comment, the file and the name must still exist, no row may be
listed twice, and every row ends: ``oi=`` with ``until=`` at most 60 days
ahead, or ``runs-in=`` a step of the required check that runs the file.

An expired row is printed, never red. Exit 0 when clean, exit 1 with violation
details, exit 2 on an unusable ``--today``.
"""

from __future__ import annotations

import ast
import re
import shlex
import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import exclusion_list  # noqa: E402

EXCLUSIONS_REL = Path("scripts/ci/test_exclusions.txt")
WORKFLOW_REL = Path(".github/workflows/vnx-ci.yml")
ARGS_SCRIPT_REL = Path("scripts/ci/profile_a_pytest_args.sh")
SERIAL_TESTS_REL = Path("scripts/ci/serial_tests.txt")
REQUIRED_CHECK = "Profile A (doctor + core tests)"
MAX_DAYS = 60
TEST_DEF_RE = re.compile(r"^\s*(async )?def test_", re.MULTILINE)
PYTEST_CMD_RE = re.compile(r"(?<![\w./-])pytest(?![\w.-])")
COMMAND_END_RE = re.compile(r"&&|\|\||[;|]")


def _defines(path: Path, names: list[str]) -> bool:
    body = ast.parse(path.read_text(encoding="utf-8")).body
    for index, name in enumerate(names):
        kinds = (ast.ClassDef,) if index < len(names) - 1 else (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)
        node = next((n for n in body if isinstance(n, kinds) and n.name == name), None)
        if node is None:
            return False
        body = node.body
    return True


def _target_violations(row: exclusion_list.Row, repo_root: Path) -> list[str]:
    if not (repo_root / row.path).is_file():
        return ["path does not exist in the repo (stale exclusion — the test file is gone or was renamed)"]
    if not row.names:
        return []
    try:
        found = _defines(repo_root / row.path, row.names)
    except (OSError, SyntaxError, ValueError) as exc:
        return [f"cannot read the file to find the name: {exc}"]
    return [] if found else ["the test or class name does not exist in the file (stale exclusion)"]


def _runs_file(run: str, path: str) -> bool:
    """True when *run* has a plain pytest command whose failure fails the step and that runs all of *path*."""
    code = "\n".join(line for line in run.splitlines() if not line.lstrip().startswith("#"))
    if "set +e" in code:
        return False
    for line in code.replace("\\\n", " ").splitlines():
        try:
            words = shlex.split(line)
        except ValueError:
            continue
        if words[:1] != ["pytest"] or re.search(r"[|;&]", line):
            continue
        if any(w.split("=")[0] in ("-k", "-m", "--deselect", "--ignore", "--collect-only", "--co") for w in words):
            continue
        if path in (re.sub(r"^\$\{?(GITHUB_WORKSPACE|VNX_HOME)\}?/", "", w) for w in words):
            return True
    return False


def _required_steps(root: Path, name: str) -> list[tuple[dict, dict]]:
    """``(job, step)`` for every step called *name* in the required check or a job it needs."""
    import yaml  # only a runs-in row needs it

    jobs = yaml.safe_load((root / WORKFLOW_REL).read_text(encoding="utf-8"))["jobs"]
    required = [job for job in jobs.values() if job.get("name") == REQUIRED_CHECK]
    if len(required) != 1:
        raise ValueError(f"{len(required)} jobs are named {REQUIRED_CHECK!r}")
    needs = required[0].get("needs") or []
    members = required + [jobs[key] for key in ([needs] if isinstance(needs, str) else needs)]
    return [(job, step) for job in members for step in job.get("steps") or [] if step.get("name") == name]


def _runs_in_violations(row: exclusion_list.Row, value: str, root: Path) -> list[str]:
    workflow, _, name = value.partition(":")
    if row.names:
        return ["runs-in= is only for a whole file"]
    if workflow != WORKFLOW_REL.as_posix():
        return [f"runs-in= names {workflow!r}: only a step of {WORKFLOW_REL} is in the required check"]
    try:
        matches = _required_steps(root, name)
        if len(matches) != 1:
            return [f"runs-in= step {name!r} occurs {len(matches)} times in the required check, not once"]
        job, step = matches[0]
        found = []
        for owner in (job, step):
            if owner.get("continue-on-error") is not None and owner.get("continue-on-error") is not False:
                found.append(f"runs-in= step {name!r} has continue-on-error")
        if "if" in step or (job.get("name") != REQUIRED_CHECK and "if" in job):
            found.append(f"runs-in= step {name!r} has a condition, so it can be skipped")
        if not _runs_file(str(step.get("run") or ""), row.path):
            found.append(f"runs-in= step {name!r} does not run {row.path}")
        return found
    except Exception as exc:  # whatever cannot be read proves nothing: a violation
        return [f"runs-in= cannot be proven: {type(exc).__name__}: {exc}"]


def _parse_day(text: str | None) -> date | None:
    try:
        return date.fromisoformat(text) if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text or "") else None
    except ValueError:
        return None


def _end_violations(row: exclusion_list.Row, root: Path, today: date) -> list[str]:
    found, problems = exclusion_list.fields(row)
    if problems:
        return problems
    if ("until" in found) == ("runs-in" in found):
        return ["a row needs exactly one of until= or runs-in="]
    if "oi" in found and not re.fullmatch(r"OI-\d{4,}", found["oi"]):
        return [f"oi={found['oi']!r} is not OI-nnnn"]
    if "runs-in" in found:
        return _runs_in_violations(row, found["runs-in"], root)
    if "oi" not in found:
        return ["missing oi=OI-nnnn"]
    until = _parse_day(found["until"])
    if until is None:
        return [f"until={found['until']!r} is not a date (YYYY-MM-DD)"]
    if (until - today).days > MAX_DAYS:
        return [f"until={found['until']} is more than {MAX_DAYS} days ahead of {today}"]
    return []


def typed_selections(root: Path) -> list[str]:
    """Every -k or --deselect text typed in the args script instead of built from the list."""
    try:
        script = (root / ARGS_SCRIPT_REL).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return [f"cannot read {ARGS_SCRIPT_REL}: {exc}"]
    code = "\n".join(line for line in script.splitlines() if not line.lstrip().startswith("#"))
    typed = [f"{flag} {value}" for flag, value in re.findall(
        r"""(?<![\w-])(-k|--deselect)(?:=|[ \t]*)("[^"]*"|'[^']*'|[^\s)]+)""", code) if "$" not in value]
    typed += [f"QUARANTINE_K={value}" for value in re.findall(r"\bQUARANTINE_K\+?=(.*)", code)
              if re.search(r"\bnot +\w", value) or ("$" not in value and value.strip() != '""')]
    return [f"{ARGS_SCRIPT_REL}: typed selection {text!r}; name the test in {EXCLUSIONS_REL}" for text in typed]


def check_file(exclusions_path: Path, repo_root: Path, today: date) -> list[str]:
    """Return violation strings for *exclusions_path* (empty when clean)."""
    try:
        rows = exclusion_list.parse_rows(exclusions_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError) as exc:
        return [f"{exclusions_path}: cannot read file: {exc}"]

    violations = typed_selections(repo_root)
    seen: set[str] = set()
    whole = {row.path for row in rows if not row.names}
    for row in rows:
        found = ["duplicate entry"] if row.target in seen else []
        seen.add(row.target)
        if not row.reason:
            found.append("missing exclusion reason (append '# <reason>' to the entry)")
        if row.names and row.path in whole:
            found.append("names a test in a file that is left out as a whole")
        found += _target_violations(row, repo_root) + _end_violations(row, repo_root, today)
        violations += [f"{exclusions_path}:{row.lineno}: {row.target}: {text}" for text in found]
    return violations


def end_lines(rows: list[exclusion_list.Row], today: date) -> list[str]:
    """One line per row with its end; the expired ones (and those without an end) first."""
    first, rest = [], []
    for row in rows:
        found, _ = exclusion_list.fields(row)
        until, oi = _parse_day(found.get("until")), found.get("oi", "no open item")
        if "runs-in" in found and "until" not in found:
            rest.append(f"  {row.target}: runs in the required check ({found['runs-in']})")
        elif until is None:
            first.append(f"  NO END {row.target}: {oi}")
        elif today > until:
            first.append(f"  EXPIRED {row.target}: {oi}, ended {until}, {(today - until).days} day(s) ago")
        else:
            rest.append(f"  {row.target}: until {until} ({oi})")
    return first + rest


def profile_a_job(text: str) -> str:
    """The ``profile-a`` job block of a workflow, or "" when it has none."""
    lines = text.splitlines()
    start = next((i for i, line in enumerate(lines) if re.match(r"^  profile-a:\s*$", line)), None)
    if start is None:
        return ""
    end = next((i for i in range(start + 1, len(lines)) if re.match(r"^  [\w-]+:\s*$", lines[i])), len(lines))
    return "\n".join(lines[start:end])


def pytest_commands(job: str) -> list[str]:
    """The argument tail of every pytest command in *job*, continuations joined."""
    commands: list[str] = []
    lines, index = job.splitlines(), 0
    while index < len(lines):
        logical = lines[index]
        while logical.rstrip().endswith("\\") and index + 1 < len(lines):
            index += 1
            logical = logical.rstrip()[:-1] + " " + lines[index].strip()
        commands.extend(
            COMMAND_END_RE.split(logical[match.end():], maxsplit=1)[0]
            for match in PYTEST_CMD_RE.finditer(logical)
        )
        index += 1
    return commands


def other_deselections(root: Path) -> list[str]:
    try:
        job = profile_a_job((root / WORKFLOW_REL).read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError):
        return []
    job = "\n".join(line for line in job.splitlines() if not line.lstrip().startswith("#"))
    notes: list[str] = []
    if re.search(r'CI_PROFILE[^\n]*light', job):
        notes.append("also not swept when CI_PROFILE=light: the docs-only profile runs a fixed file list, not the tree")
    notes.extend(
        f"also not swept: {flag} {raw} deselects tests"
        for command in pytest_commands(job)
        for flag, raw in re.findall(r'(?<![\w-])(--deselect|--ignore|-m)[=\s]+("[^"]*"|\'[^\']*\'|\S+)', command)
    )
    return notes


def args_deselections(root: Path, expr: str) -> tuple[list[str], str | None]:
    """The -k of the list and the extra --ignore/--deselect the Profile A args script builds."""
    try:
        script = (root / ARGS_SCRIPT_REL).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return [], f"cannot read {ARGS_SCRIPT_REL}: {getattr(exc, 'strerror', None) or exc}"
    code = "\n".join(line for line in script.splitlines() if not line.lstrip().startswith("#"))
    notes = [f"also not swept: -k {expr} deselects tests"] if expr else []
    for flag, raw in re.findall(r'(?<![\w-])(--deselect|--ignore)(?:=|\s+)("[^"]*"|\'[^\']*\'|\S+)', code):
        value = raw.strip("\"'")
        note = f"also not swept: {flag} {value} deselects tests"
        if "$" not in value and note not in notes:
            notes.append(note)
    if (serial := root / SERIAL_TESTS_REL).exists():
        try:
            lines = serial.read_text(encoding="utf-8").splitlines()
        except (OSError, UnicodeDecodeError) as exc:
            return [], f"cannot read {SERIAL_TESTS_REL}: {getattr(exc, 'strerror', None) or exc}"
        for line in lines:
            entry = re.sub(r"(^|\s+)#.*$", "", line.lstrip()).strip()
            flag = "--deselect" if "::" in entry else "--ignore"
            note = f"also not swept: {flag} {entry} deselects tests"
            if entry and note not in notes:
                notes.append(note)
    return notes, None


def summarize(root: Path, today: date) -> list[str]:
    exclusions = root / EXCLUSIONS_REL
    try:
        if not exclusions.is_file():
            raise FileNotFoundError(EXCLUSIONS_REL)
        text = exclusions.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return [f"test exclusions: unmeasured ({getattr(exc, 'strerror', None) or exc})"]
    functions = 0
    files = exclusion_list.excluded_files(text)
    for path in files:
        try:
            functions += len(TEST_DEF_RE.findall((root / path).read_text(encoding="utf-8")))
        except (OSError, UnicodeDecodeError) as exc:
            return [f"test exclusions: unmeasured (cannot read {path}: {getattr(exc, 'strerror', None) or exc})"]
    notes, error = args_deselections(root, exclusion_list.quarantine_expression(text))
    if error:
        return [f"test exclusions: unmeasured ({error})"]
    return [f"test exclusions: {len(files)} files, {functions} test functions outside the Profile A sweep ({EXCLUSIONS_REL})"] + notes + other_deselections(root) + end_lines(exclusion_list.parse_rows(text), today)


def main(argv: list[str] | None = None) -> int:
    args = list(argv if argv is not None else sys.argv[1:])
    today = date.today()
    if "--today" in args:
        index = args.index("--today")
        today = _parse_day("".join(args[index + 1:index + 2]))
        if today is None:
            print("[test-exclusion-reason] --today needs a date (YYYY-MM-DD)", file=sys.stderr)
            return 2
        del args[index:index + 2]
    summary = "--summary" in args
    root = Path(next((arg for arg in args if arg != "--summary"), ".")).resolve()
    if summary:
        print("\n".join(summarize(root, today)))
        return 0

    exclusions = root / EXCLUSIONS_REL
    if not exclusions.is_file():
        print(f"[test-exclusion-reason] skip — {EXCLUSIONS_REL} not present")
        return 0

    violations = check_file(exclusions, root, today)

    if not violations:
        rows = exclusion_list.parse_rows(exclusions.read_text(encoding="utf-8"))
        for line in end_lines(rows, today):
            if line.lstrip().startswith("EXPIRED"):
                print(line)
        print(
            "[test-exclusion-reason] PASS — every exclusion carries a reason and an end, "
            "paths resolve, no duplicates."
        )
        return 0

    print(f"[test-exclusion-reason] FAIL — {len(violations)} finding(s):")
    for violation in violations:
        print(f"  {violation}")
    return 1


if __name__ == "__main__":
    sys.exit(main())
