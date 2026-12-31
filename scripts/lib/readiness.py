"""How far a project is (ADR-131 decision 3): four stages, each after the one before it. Reads only; starts no model.
What could not be measured is ``unknown``, and that is not reached. ``missing`` holds names of checks of `vnx doctor` and
codes of ADR-131, with the place behind a colon, never a value."""
from __future__ import annotations

import json
import platform
import re
import subprocess
import sys
from collections import namedtuple
from datetime import datetime, timedelta
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

import project_contract

REACHED = "reached"
PROBES = "provider_probes.ndjson"
PROBE_MAX_AGE = timedelta(hours=168)  # ADR-131 decision 9: an older probe counts as not measured
BUILDER = ("anthropic", "sonnet")  # the T1 pin of dispatch_cli: the model that builds when a brief names none
STAGE_CHECKS = {  # the checks of `vnx doctor` per stage; every other check is for a maintainer
    "installed": ("tool:python3", "tool:git", "install:mode", "install:dual"),
    "project-ready": ("dir:.vnx", "dir:data-root", "state:location", "schema:*", "skills:coverage", "hooks:path-resolution"),
    "plan-ready": ("tool:worker-cli", "claude:login"), "dispatch-ready": ("project:git", "worktrees:roots"),
}
_SENTENCES = {
    "installed": "VNX is not complete on this computer.", "project-ready": "This project has no goal yet.",
    "plan-ready": "No model can read your plan yet.", "dispatch-ready": "Planning works. Building does not yet.",
}
_EMBEDDED = Path(".claude", "vnx-system")  # the old copy of VNX inside a project
_COMMANDS = {  # what is missing -> the command that goes on; what is absent here has none in this version
    "tool:python3": "xcode-select --install", "tool:git": "xcode-select --install", "platform_not_supported": "wsl --install",
    "install:mode": "pip install --force-reinstall vnx-orchestration", "schema": "vnx migrate", "dir:data-root": "vnx migrate",
    "install:dual": f"mv {_EMBEDDED} {_EMBEDDED}.old", "dir:.vnx": "vnx init", "contract_missing": "vnx init",
    "contract": "${EDITOR:-vi} .vnx/project.yml", "hooks:path-resolution": "${EDITOR:-vi} .claude/settings.json",
    "tool:worker-cli": "npm install -g @anthropic-ai/claude-code", "claude:login": "claude auth login",
    "origin_missing:repository": "git init -b main",
    "origin_missing:commit": "git add .gitignore .vnx/project.yml && git commit -m 'first commit'", "project:git": "git push -u origin HEAD:main",
    "origin_missing": "gh repo create --private --source . --remote origin --push", "gh_not_logged_in": "gh auth login",
}
Stage = namedtuple("Stage", "name state missing")
Route = namedtuple("Route", "name offered reason")
_Item = namedtuple("_Item", "name measured", defaults=(True,))  # what holds a stage back; False: nobody could look


def measure(project_dir, data_root: Path, *, now: datetime) -> Tuple[Stage, ...]:
    """The four stages, in order. ``now`` is an aware datetime."""
    sys.path.append(str(Path(__file__).resolve().parents[2]))  # a checkout: the package stands beside `scripts/`
    from vnx_cli.commands import doctor
    return stages(root := Path(project_dir).resolve(), data_root, doctor.stage_checks(root, Path(data_root)), now=now)


def stages(project_dir: Path, data_root: Path, checks: Sequence, *, now: datetime) -> Tuple[Stage, ...]:
    """``measure`` over checks that `vnx doctor` already ran."""
    from vnx_cli import _engine
    project_id, state_dir = _engine.derive_project_id(project_dir), Path(data_root) / "state"
    seats = lambda work: lambda: _seats(project_dir, project_id, state_dir, now, work)  # noqa: E731
    looks = {  # per stage what no check of doctor says, with the code for a look that fails
        "installed": {"platform_not_supported": _platform},
        "project-ready": {"contract_unreadable": lambda: _contract(project_dir),
                          "t0_folder_missing": lambda: [] if (
                              project_dir / ".claude/terminals/T0/CLAUDE.md").is_file() else [_Item("t0_folder_missing")]},
        "plan-ready": {"seat_unmeasured": seats("plan"), "box_not_ready": lambda: _box(project_id, state_dir)},
        "dispatch-ready": {"origin_missing": lambda: _origin(project_dir), "builder_unmeasured": seats("build"),
                           "ci_workflow_missing": lambda: _ci_workflow(project_dir), "seat_unmeasured": seats("review")},
    }
    found: List[Stage] = []
    for name, patterns in STAGE_CHECKS.items():
        items = _held_back(patterns, checks)
        for code, look in looks[name].items():
            try:
                items += look()
            except Exception:  # vnx-silent-except: not silent, a look that fails is returned as unknown under its code
                items.append(_Item(code, False))
        held = (found and found[-1].state != REACHED) or any(item.measured for item in items)
        state = "not reached" if held else "unknown" if items else REACHED
        found.append(Stage(name, state, tuple(dict.fromkeys(item.name for item in items))))
    return tuple(found)


def _held_back(patterns: Sequence[str], checks: Sequence) -> List[_Item]:
    # A name without a check is unknown: a renamed check is never a pass.
    items = [_Item(pattern, False) for pattern in patterns if not any(fnmatchcase(c.name, pattern) for c in checks)]
    for check in checks:
        if any(fnmatchcase(check.name, pattern) for pattern in patterns) and check.status != "PASS":
            holds = check.status == "FAIL" or (check.status == "WARN" and check.stage == "holds")
            if holds or check.status != "WARN" or check.stage:
                items.append(_Item(check.name, holds))
    return items


def _platform() -> List[_Item]:
    system = platform.system()  # the kernel of WSL1 ends on "-Microsoft", that of WSL2 does not
    good = system == "Darwin" or (system == "Linux" and not platform.release().endswith("Microsoft"))
    return [] if good else [_Item("platform_not_supported", bool(system))]


def _contract(project_dir: Path) -> List[_Item]:
    try:
        project_contract.read(project_dir)
    except project_contract.ContractRefused as exc:
        return [_Item(f"{exc.code}:{exc.field}" if exc.field else exc.code, exc.code != "contract_unreadable")]
    return []


def _single_vendor(project_id: str, state_dir: Path) -> Optional[str]:
    """The one vendor of ``VNX_VENDORS`` = single, or None with multi. ValueError when the rows say neither."""
    from config_store_db import read_approved
    mode, vendor = (read_approved(state_dir, project_id, key) for key in ("VNX_VENDORS", "VNX_SINGLE_VENDOR"))
    if mode in (None, "multi"):
        return None
    if mode != "single" or vendor not in ("anthropic", "openai"):
        raise ValueError("the rows name no mode, or single without a vendor")
    return vendor


def _seats(project_dir: Path, project_id: str, state_dir: Path, now: datetime, work: str) -> List[_Item]:
    """The seats of ``work`` (plan, build or review) without a fresh probe that answered."""
    try:
        only = _single_vendor(project_id, state_dir)
    except Exception:  # vnx-silent-except: not silent, the stage names it and is not reached
        return [_Item("vendors_unreadable", False)]
    if only and work == "build" and only != BUILDER[0]:
        return [_Item(f"not_built:{only}")]
    items = []
    for vendor, model in [(only, None)] if only else _needed(project_dir, project_id, state_dir, work):
        result = _answer(state_dir / PROBES, project_id, vendor, model, now)
        if result != "answered":
            code = "builder_unmeasured" if work == "build" else "seat_unmeasured"
            items.append(_Item(f"{code}:{vendor or 'unnamed'}" + (f"/{model}" if model else ""), result == "refused"))
    return items


def _needed(project_dir: Path, project_id: str, state_dir: Path, work: str) -> List[tuple]:
    """The vendor and the model of each seat, with ``multi``."""
    import gate_profile
    from config_store_db import make_db_resolver
    from gate_lane_contract import gate_model
    from plan_gate_panel import compose_panel
    from review_vendor import gate_vendor, vendor_of
    if work == "build":
        return [BUILDER]
    if work == "plan":
        panel = compose_panel()
        return [(vendor_of(seat["provider"]), seat["model_arg"]) for seat in (*panel.seats, panel.escalation) if seat]
    gates, _ = gate_profile.required_stack(
        project_id, resolver=make_db_resolver(lambda _: state_dir, raise_on_error=True),
        config_path=gate_profile.enforcement_config_path(str(project_dir)))
    return [(gate_vendor(gate), gate_model(gate)) for gate in gates if gate_vendor(gate)]  # ci_gate calls no model


def _answer(path: Path, project_id: str, vendor: Optional[str], model: Optional[str], now: datetime) -> str:
    """``answered``, ``refused`` or ``unmeasured`` for a model, or for any model of the vendor without one. The newest
    line of a model decides. An unreadable line could be newer than every line in front of it: it takes them away."""
    from providers.model_normalizer import comparable_model_name
    newest: Dict[str, dict] = {}
    for line in path.read_bytes().splitlines() if path.exists() else ():
        try:
            row = json.loads(line)
            if datetime.fromisoformat(row["ts"]).tzinfo is None or row["schema"] != "provider_probe/1" or not all(
                    isinstance(row[key], str) for key in ("project_id", "vendor", "model", "result")):
                raise ValueError("no probe line")
        except (ValueError, TypeError, KeyError, RecursionError):
            newest.clear()
            continue
        name = comparable_model_name(row["model"]) or row["model"]
        if (row["project_id"], row["vendor"]) == (project_id, vendor) and (
                model is None or name == (comparable_model_name(model) or model)):
            newest[name] = row
    results = {row["result"] for row in newest.values()
               if timedelta(0) <= now - datetime.fromisoformat(row["ts"]) <= PROBE_MAX_AGE}
    return next((result for result in ("answered", "refused") if result in results), "unmeasured")


def _box(project_id: str, state_dir: Path) -> List[_Item]:
    import action_settings
    from content_class import load_boundary
    settings, boundary = action_settings.read(project_id, state_dir), load_boundary().file_state
    ready = settings.mode != "off" and settings.content_dir and Path(settings.content_dir).is_dir()
    return ([] if ready else [_Item("box_not_ready")]) + (
        [] if boundary == "good" else [_Item("boundary_missing", boundary == "missing")])


def _origin(project_dir: Path) -> List[_Item]:
    """``origin`` on GitHub, and then the login of ``gh``: without such an origin nothing asks for that login."""
    from vnx_cli import git_readiness
    remote = git_readiness._git(project_dir, "remote", "get-url", "origin")
    if remote is None or remote.returncode == 128:
        return [_Item("origin_missing:repository", False) if remote is None else _Item("origin_missing:repository")]
    head = git_readiness._git(project_dir, "rev-parse", "--verify", "--quiet", "HEAD")
    if head is None or head.returncode != 0:  # without a commit no push can work, with or without an origin
        return [_Item("origin_missing:commit", head is not None)]
    github = r"(https://([^/@]+@)?|ssh://git@|git@)github\.com[:/][^/]+/[^/]+"
    if remote.returncode != 0 or not re.fullmatch(github, remote.stdout.strip()):
        return [_Item("origin_missing")]
    try:
        login = subprocess.run(["gh", "auth", "status", "--hostname", "github.com"], capture_output=True,
                               stdin=subprocess.DEVNULL, timeout=10, check=False)
        return [] if login.returncode == 0 else [_Item("gh_not_logged_in")]
    except (OSError, subprocess.SubprocessError) as exc:
        return [_Item("gh_not_logged_in", isinstance(exc, FileNotFoundError))]  # without gh there is no login


def _ci_workflow(project_dir: Path) -> List[_Item]:
    """A workflow file with the name that the merge door looks for: ``ci_workflow`` of the project, else its default."""
    import forge_protection_drift as protection
    import yaml
    from merge_preflight_ci_check import DEFAULT_CI_WORKFLOW_NAME
    declared = protection.find_local_protection_yaml(project_dir)
    wanted = protection.parse_protection_config(declared.read_text(encoding="utf-8")).ci_workflow if declared else None
    names, unread = set(), False
    for path in (project_dir / ".github" / "workflows").glob("*.y*ml"):
        try:
            names.add((yaml.safe_load(path.read_text(encoding="utf-8")) or {}).get("name"))
        except (OSError, ValueError, TypeError, AttributeError, yaml.YAMLError):
            unread = True  # this one may be the file: then the answer is unknown, not absent
    return [] if (wanted or DEFAULT_CI_WORKFLOW_NAME) in names else [_Item("ci_workflow_missing", not unread)]


def sentence(stage: Stage, before: Optional[Stage] = None) -> str:
    """What the user reads. ``before`` is the stage in front of it: "planning works" is only said when it does."""
    if stage.state == REACHED:
        return ""
    if before and before.state != REACHED and (not stage.missing or stage.name == "dispatch-ready"):
        return f"Comes after {before.name}."
    first = stage.missing[0]
    if stage.name != "project-ready" or "contract_missing" in stage.missing or first in (
            "contract_bad_value:goal", "contract_key_missing:goal"):
        return _SENTENCES[stage.name]
    if first.startswith("contract_"):
        return f"{first.partition(':')[2] or 'The text'} is wrong in {project_contract.FILE}."
    return f"This project is not set up yet: {first}."


def command(stage: Stage) -> Optional[str]:
    """The one command that goes on, or None when this version has none."""
    for name in stage.missing:
        if name == "project:git" and any(other.startswith("origin_missing") for other in stage.missing):
            continue
        found = _COMMANDS.get(name) or _COMMANDS.get(name.partition(":")[0]) or _COMMANDS.get(name.partition("_")[0])
        if found:
            return "sudo apt install python3 git" if found.startswith("xcode") and platform.system() == "Linux" else found
    return None


def routes(project_dir, data_root: Path) -> Tuple[Route, ...]:
    """The routes of ADR-131 decision 3 that are not built: they are never offered."""
    return tuple(Route(name, False, "not_built") for name in "without_github single_vendor_not_claude in_one_go".split())


def shown_differences(project_dir, data_root: Path) -> Tuple[str, ...]:
    """The fields under ``shown`` that the configuration, which wins, does not confirm; also when nobody can read it."""
    import gate_profile
    from config_store_db import make_db_resolver
    from vnx_cli import _engine
    if _contract(project_dir):
        return ()  # the stage project-ready names what is wrong
    project_id, state_dir = _engine.derive_project_id(project_dir), Path(data_root) / "state"
    try:
        only, resolver = _single_vendor(project_id, state_dir), make_db_resolver(lambda _: state_dir, raise_on_error=True)
        real = {"vendors": "single" if only else "multi", "single_vendor": only,
                "governance_profile": gate_profile.resolve(project_id, resolver=resolver).profile}
    except Exception:  # vnx-silent-except: not silent, a configuration nobody can read confirms no field
        real = {}
    return tuple(name for name, value in project_contract.read(project_dir).shown.items() if value != real.get(name))
