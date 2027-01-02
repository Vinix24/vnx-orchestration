#!/usr/bin/env python3
"""VNX CLI — governance-first multi-agent orchestration."""

import argparse
import functools
import os
import runpy
import subprocess
import sys
import time
from pathlib import Path

from vnx_cli import __version__


# Cross-entrance name-drift mapping (OI-1084 / OI-1060). Same shape as the
# tables in scripts/lib/vnx_mode.py (the fabric-side mode gate). vnx_mode is
# the SSOT when importable (it is, via the scripts/lib path injection both
# entrances share); this local copy is the fallback so a pip install with a
# broken path injection still names the working form instead of only
# "invalid choice". Keep these two in sync — vnx_mode.ALIASES/SUB_VERBS is
# authoritative, this mirrors it.
_FALLBACK_ALIASES = {
    "dispatch": "dispatch-agent",
    "dispatch-agent": "dispatch",
}
_FALLBACK_SUB_VERBS = {
    "plan-gate": "horizon",
}

# Help text for `objective link-pr --delivery` (horizon-skill-leveringsregel r5).
# Hoisted out of _register_objective_verbs so that function stops growing; the
# ratchet (check_function_size_ratchet.py) refuses any growth of an
# over-70-line function, and this string was pushing _register_objective_verbs
# past its measured base.
_LINK_PR_DELIVERY_HELP = (
    "delivery_kind for the linked PR(s): 'partial' ships a slice of the "
    "plan, 'complete' ships the whole thing (default: partial). A track "
    "closes only when EVERY linked PR is 'complete' (_delivery_hold in "
    "track_reconciler.py): one explicit 'partial' holds it, so when the "
    "last slice merges, re-link every PR of the track with --delivery "
    "complete. Fail-closed ONLY once migration 0032 (track_pr_delivery) is "
    "applied to this DB; if it is missing, pr_ref is still linked but the "
    "delivery marking is NOT recorded (a loud stderr error and --json "
    "'error' field say so; apply 0032 and re-run to record it)"
)


def _name_drift_tables() -> tuple[dict, dict]:
    """Return (aliases, sub_verbs), preferring vnx_mode (SSOT) when importable."""
    try:
        from vnx_mode import ALIASES, SUB_VERBS  # type: ignore
        if ALIASES and SUB_VERBS is not None:
            return dict(ALIASES), dict(SUB_VERBS)
    except Exception:  # vnx-silent-except: vnx_mode unimportable falls back to the local tables below, by design
        pass
    return dict(_FALLBACK_ALIASES), dict(_FALLBACK_SUB_VERBS)


def _suggest_working_form(command: str) -> str:
    """Return a hint naming the working form of a refused command, or "".
    Mirrors vnx_mode._suggest_working_form so both entrances give the same
    hint for the same name."""
    aliases, sub_verbs = _name_drift_tables()
    if command in sub_verbs:
        parent = sub_verbs[command]
        return (f"'{command}' is a sub-verb of 'vnx {parent}' "
                f"(try: vnx {parent} {command}).")
    if command in aliases:
        return (f"'{command}' is spelled '{aliases[command]}' in the other "
                "VNX entrance (the fabric `bin/vnx` vs the pip `vnx`).")
    return ""


class _SuggestionArgumentParser(argparse.ArgumentParser):
    """ArgumentParser that appends a working-form hint to an invalid-choice
    error when the refused name is a known alias or sub-verb (OI-1060).

    argparse's default message only lists the valid choices; for a name like
    ``plan-gate`` or ``dispatch`` that exists under a different spelling, the
    user is left to guess. This appends ``_suggest_working_form(command)`` to
    the error line so the working form is named in place."""

    def error(self, message: str) -> None:  # type: ignore[override]
        # argparse formats the invalid-choice line as:
        #   argument COMMAND: invalid choice: 'plan-gate' (choose from ...)
        # Augment only that case — leave every other error shape untouched.
        if message.startswith("argument ") and "invalid choice: " in message:
            _, _, rest = message.partition("invalid choice: '")
            cmd, _, _ = rest.partition("'")
            hint = _suggest_working_form(cmd)
            if hint:
                message = f"{message} {hint}"
        super().error(message)


def _register_doctor_subparser(subparsers: argparse.Action) -> None:
    doctor_parser = subparsers.add_parser(
        "doctor",
        help="validate prerequisites and project structure",
    )
    doctor_parser.add_argument(
        "--json",
        action="store_true",
        help="emit results as JSON",
    )
    doctor_parser.add_argument(
        "--strict",
        action="store_true",
        help="fail (exit 1) on any warning or failure, not just failures",
    )
    doctor_parser.add_argument(
        "--project-dir",
        default=".",
        metavar="DIR",
        help="project directory to validate (default: current directory)",
    )


def _register_fabric_audit_subparser(subparsers: argparse.Action) -> None:
    fa_parser = subparsers.add_parser(
        "fabric-audit",
        help="audit the governance fabric: no shared-store fork, per-project ledgers, hash-chain integrity",
    )
    fa_parser.add_argument(
        "--data-home",
        default=None,
        metavar="DIR",
        help="central data-home root (default: $VNX_DATA_HOME or ~/.vnx-data)",
    )
    fa_parser.add_argument(
        "--registry",
        default=None,
        metavar="FILE",
        help="project registry JSON (default: ~/.vnx/projects.json)",
    )
    fa_parser.add_argument(
        "--json",
        action="store_true",
        help="emit results as JSON",
    )


def _register_version_subparser(subparsers: argparse.Action) -> None:
    version_parser = subparsers.add_parser(
        "version",
        help="print VNX version, commit, VNX_HOME, pin, and Python info",
    )
    version_parser.add_argument(
        "--project-dir",
        default=".",
        metavar="DIR",
        help="project directory to check for .vnx-version pin (default: current directory)",
    )


def _register_status_subparser(subparsers: argparse.Action) -> None:
    status_parser = subparsers.add_parser(
        "status",
        help="show current dispatch and agent status",
    )
    status_parser.add_argument(
        "--json",
        action="store_true",
        help="emit results as JSON",
    )
    status_parser.add_argument(
        "--tracks",
        action="store_true",
        help="include a compact feature-tracks table (phase, derived_status, open OI count)",
    )
    status_parser.add_argument(
        "--project-id",
        default=None,
        metavar="PROJECT_ID",
        help="project_id to filter tracks (default: resolved from VNX_PROJECT_ID or git remote)",
    )
    status_parser.add_argument(
        "--project-dir",
        default=".",
        metavar="DIR",
        help="project directory to inspect (default: current directory)",
    )


def _register_subsystems_subparser(subparsers: argparse.Action) -> None:
    subsystems_parser = subparsers.add_parser(
        "subsystems",
        help="render the live subsystem cockpit SSOT (MAP + ON/OFF + HEALTH)",
    )
    subsystems_parser.add_argument(
        "--json",
        action="store_true",
        help="emit results as JSON",
    )
    subsystems_parser.add_argument(
        "--md",
        action="store_true",
        help="emit the docs/core/SUBSYSTEMS.md ledger table verbatim",
    )
    subsystems_parser.add_argument(
        "--probe",
        action="store_true",
        help="run registered effectiveness probes for live health (unknown for unregistered subsystems)",
    )
    subsystems_parser.add_argument(
        "--project-id",
        default=None,
        metavar="PROJECT_ID",
        help="project_id to resolve flag values for (default: registry default / env)",
    )
    subsystems_parser.add_argument(
        "--project-dir",
        default=".",
        metavar="DIR",
        help="project directory to resolve the data root from (default: current directory)",
    )


def _register_init_subparser(subparsers: argparse.Action) -> None:
    init_parser = subparsers.add_parser(
        "init",
        help="scaffold a new VNX project in the current directory",
    )
    init_parser.add_argument(
        "project_path",
        nargs="?",
        default=None,
        metavar="PROJECT_PATH",
        help="target directory (default: current directory; overrides --project-dir)",
    )
    init_parser.add_argument(
        "--project-dir",
        default=".",
        metavar="DIR",
        help="target directory (default: current directory)",
    )
    init_parser.add_argument(
        "--project-id",
        default=None,
        metavar="ID",
        help="explicit project_id (default: derived from the directory name); "
             "must match ^[a-z][a-z0-9-]{1,31}$",
    )
    init_parser.add_argument(
        "--template",
        default="default",
        choices=["default", "minimal"],
        metavar="TEMPLATE",
        help="scaffold template: 'default' (full T0-T3) or 'minimal' (T0 only). Default: default",
    )
    init_parser.add_argument(
        "--non-interactive",
        dest="non_interactive",
        action="store_true",
        help="skip all interactive prompts (for CI / scripted use)",
    )
    init_parser.add_argument(
        "--force",
        action="store_true",
        help="overwrite existing scaffold files (allows reinitialisation); "
             "the .vnx-version pin is operator-owned: --force always preserves it — "
             "to repin an existing project, combine --force with --set-version; "
             "never clobbers an existing .claude/settings.json (project-owned) — "
             "use `vnx regen-settings --merge` to refresh the VNX-owned keys",
    )
    init_parser.add_argument(
        "--set-version",
        dest="set_version",
        default=None,
        metavar="VERSION",
        help="explicitly (re)write the .vnx-version pin to VERSION; must match "
             "[A-Za-z0-9._-]+. On a first init this sets the pin directly. "
             "Repinning an already-initialised project requires --force "
             "--set-version VERSION — --set-version alone still aborts with "
             "exit 1 when a pin already exists. The central-install pip CLI "
             "honors the pin by re-exec'ing the pinned version at startup "
             "(vnx_cli/_reexec.py)",
    )


def _register_pool_subparser(subparsers: argparse.Action) -> None:
    pool_parser = subparsers.add_parser(
        "pool",
        help="manage elastic worker pools (status/scale/config/reap)",
    )
    pool_parser.add_argument(
        "pool_args",
        nargs=argparse.REMAINDER,
        help="pool subcommand and arguments",
    )


def _register_role_subparser(subparsers: argparse.Action) -> None:
    role_parser = subparsers.add_parser(
        "role",
        help="sync the canonical, fleet-wide T0 orchestrator role (Claude/Codex/Kimi)",
    )
    role_parser.add_argument(
        "--project-dir",
        default=".",
        metavar="DIR",
        help="target repo directory (default: current directory's git root)",
    )
    role_subs = role_parser.add_subparsers(dest="role_subcommand", metavar="SUBCOMMAND")

    rs_parser = role_subs.add_parser(
        "sync",
        help="refresh role-orchestrator.md + AGENTS.md/GEMINI.md role block from canonical VNX",
    )
    rs_parser.add_argument(
        "--project-dir",
        default=".",
        metavar="DIR",
        help="target repo directory (default: current directory's git root)",
    )
    rs_apply_group = rs_parser.add_mutually_exclusive_group()
    rs_apply_group.add_argument(
        "--apply", action="store_true", dest="apply",
        help="write changes, with a timestamped backup first (default: dry-run preview)",
    )
    rs_apply_group.add_argument(
        "--dry-run", action="store_false", dest="apply",
        help="preview only, no writes (default)",
    )
    rs_parser.set_defaults(apply=False)


def _register_guard_subparser(subparsers: argparse.Action) -> None:
    guard_parser = subparsers.add_parser(
        "guard",
        help="install and check the user-level T0 context guard",
    )
    guard_subs = guard_parser.add_subparsers(dest="guard_command", metavar="SUBCOMMAND")
    install_parser = guard_subs.add_parser(
        "install",
        help="register the guard in the Claude Code settings of every account",
    )
    install_parser.add_argument(
        "--dry-run", action="store_true",
        help="list the accounts and print the diff per file; write nothing",
    )
    install_parser.add_argument("--bell", choices=("on", "off"), help="also register the doorbell hooks (on) or only remove them (off)")
    check_parser = guard_subs.add_parser(
        "check",
        help="report, per account and per VNX project, where the guard runs",
    )
    check_parser.add_argument(
        "--scan-root", action="append", default=[], metavar="DIR",
        help="also inventory every .vnx-project-id and T0 folder under DIR (depth 3); repeatable",
    )
    check_parser.add_argument(
        "--require-user", action="store_true",
        help="every project that passes rule 1 must be covered at user level on every account; "
             "a project-level registration alone fails",
    )
    for sub in (install_parser, check_parser):
        sub.add_argument(
            "--config-dir", action="append", default=[], metavar="DIR",
            help="a Claude config directory instead of discovery; repeatable",
        )
    # No prefix character: every word after ``role`` goes on as it is to the parser of scripts/vnx_guard.py.
    role_parser = guard_subs.add_parser("role", add_help=False, prefix_chars="\0", help="keep the list of folders without a T0")
    role_parser.add_argument("role_args", nargs="*")


def _register_update_subparser(subparsers: argparse.Action) -> None:
    update_parser = subparsers.add_parser(
        "update",
        help="flip active VNX version in central install (pre-central-install scaffolding)",
    )
    update_parser.add_argument(
        "--to",
        dest="to_version",
        metavar="VERSION",
        help="target version (e.g. '1.0.0' or 'edge')",
    )
    update_parser.add_argument(
        "--keep-last",
        type=int,
        default=3,
        metavar="N",
        help="number of old versions to retain (default: 3)",
    )
    update_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="print planned actions without making filesystem changes",
    )
    update_parser.add_argument(
        "--rollback",
        action="store_true",
        help="revert current symlink to the previous version",
    )
    update_parser.add_argument(
        "--protect-pins",
        dest="protect_pins",
        default=None,
        metavar="V,V,...",
        help="comma-separated versions to protect from GC prune, in addition to "
             "fleet .vnx-version pins (from ~/.vnx/projects.json) and the "
             "<root>/protected-versions file",
    )
    update_parser.add_argument(
        "--cutover-reason",
        dest="cutover_reason",
        default=None,
        metavar="TEXT",
        help="explicit reason required to cut over to a target measured more "
             "than VNX_CUTOVER_MAX_BEHIND_COMMITS commits behind main "
             "(OI-1718); an empty reason is refused",
    )


def _register_release_subparser(subparsers: argparse.Action) -> None:
    release_parser = subparsers.add_parser(
        "release",
        help="release management (publish immutable central versions from git tags)",
    )
    release_subs = release_parser.add_subparsers(
        dest="release_subcommand", metavar="SUBCOMMAND"
    )

    publish_parser = release_subs.add_parser(
        "publish",
        help="materialize a git tag into the central version store (immutable)",
    )
    publish_parser.add_argument(
        "--tag",
        required=True,
        metavar="vX.Y.Z",
        help="git tag to publish (must exist and match the version alphabet)",
    )
    publish_parser.add_argument(
        "--repo",
        default=None,
        metavar="PATH_OR_URL",
        help="git repo containing the tag (default: current repo, else the VNX remote)",
    )
    publish_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="print planned actions without making filesystem changes",
    )
    publish_parser.add_argument(
        "--set-current",
        dest="set_current",
        action="store_true",
        help="also flip current -> <tag> (default OFF: publish without cutover)",
    )
    publish_parser.add_argument(
        "--replace-canary",
        action="store_true",
        help="stage the tag in the place of the launcher candidate that waits now (ADR-111)",
    )
    publish_parser.add_argument(
        "--cutover-reason",
        dest="cutover_reason",
        default=None,
        metavar="TEXT",
        help="explicit reason required for --set-current when the tag measures "
             "more than VNX_CUTOVER_MAX_BEHIND_COMMITS commits behind main "
             "(OI-1718); an empty reason is refused",
    )
    publish_parser.add_argument(
        "--allow-unmerged-tag",
        dest="allow_unmerged_tag",
        default=None,
        metavar="REASON",
        help="publish a tag whose commit is NOT an ancestor of the default branch "
             "(refused by default); requires a non-empty reason, named in the warning",
    )

    verify_parser = release_subs.add_parser(
        "verify", help="verify an installed version dir is still the tree of its tag"
    )
    verify_parser.add_argument(
        "version", metavar="VERSION", help="published version (<root>/versions/<VERSION>)"
    )


def _register_preflight_subparser(subparsers: argparse.Action) -> None:
    """`vnx preflight` — read-only rollout readiness across the fleet."""
    preflight_parser = subparsers.add_parser(
        "preflight",
        help="measure whether the pinned release can be rolled out (changes nothing)",
    )
    preflight_parser.add_argument(
        "--project",
        action="append",
        default=[],
        metavar="ID",
        help="only this project (repeatable); an unknown id exits 2",
    )
    preflight_parser.add_argument(
        "--json",
        action="store_true",
        help="emit the report as JSON",
    )
    # The module binds its own handler (the pool.py pattern), so the command
    # runs through set_defaults instead of growing the dispatch elif chain.
    from vnx_cli.commands.preflight import vnx_preflight

    preflight_parser.set_defaults(func=vnx_preflight)


def _add_fix_forward_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--dispatch-id", default=None, dest="dispatch_id", metavar="ID",
        help="fire under this id (e.g. a granted cap round); refused when it has a bundle, row or receipt",
    )
    parser.add_argument(
        "--pr-id",
        default=None,
        dest="pr_id",
        metavar="PR_ID",
        help=(
            "existing PR this dispatch's fix-forward belongs to, so pr "
            "enforcement never opens a second PR (default: unset)"
        ),
    )


def _register_dispatch_agent_subparser(subparsers: argparse.Action) -> None:
    dispatch_parser = subparsers.add_parser(
        "dispatch-agent",
        help="dispatch a task to a named agent",
    )
    dispatch_parser.add_argument(
        "--agent",
        required=True,
        metavar="NAME",
        help="agent name (must have agents/<NAME>/CLAUDE.md)",
    )
    dispatch_parser.add_argument(
        "--instruction",
        required=False,
        default=None,
        metavar="TEXT",
        help="instruction text to send to the agent (optional for agents with default_instruction in config.yaml)",
    )
    dispatch_parser.add_argument(
        "--model",
        default=None,
        metavar="MODEL",
        help="model to use (default: sonnet, or the agent's config.yaml model)",
    )
    dispatch_parser.add_argument(
        "--project-dir",
        default=".",
        metavar="DIR",
        help="project directory (default: current directory)",
    )
    dispatch_parser.add_argument(
        "--deadline-seconds",
        type=int,
        default=None,
        dest="deadline_seconds",
        metavar="SECONDS",
        help=(
            "dispatch deadline in seconds, must be 300-14400 (default: unset, "
            "which keeps 3600); at the deadline a Claude builder gets a warning and goes on"
        ),
    )
    dispatch_parser.add_argument(
        "--allow-headless",
        action="store_true",
        default=False,
        dest="allow_headless",
        help=(
            "explicitly opt into the claude_headless lane (claude -p) — redundant "
            "with the default since A2 (2026-08-26), kept for an explicit "
            "audit-trail statement. Requires --headless-reason and a claude "
            "provider. The lane runs on the subscription unless an own "
            "ANTHROPIC_API_KEY / ANTHROPIC_BASE_URL is present."
        ),
    )
    dispatch_parser.add_argument(
        "--headless-reason",
        default=None,
        dest="headless_reason",
        metavar="REASON",
        help="required human-readable justification when --allow-headless is set",
    )
    dispatch_parser.add_argument(
        "--base-ref",
        default=None,
        dest="base_ref",
        metavar="REF",
        help=(
            "git ref the dispatch worktree branches from (default: the head "
            "branch of --work-ref, else of PR --pr-id, which is then the --work-ref too, else origin/main)"
        ),
    )
    dispatch_parser.add_argument(
        "--work-ref",
        default=None,
        dest="work_ref",
        metavar="REF",
        help=(
            "existing branch to push a fix-forward onto, instead of opening a "
            "fresh dispatch/<id> branch (default: unset, which preserves the "
            "lane's current new-branch behavior)"
        ),
    )
    _add_fix_forward_args(dispatch_parser)


def _register_track_subparser(subparsers: argparse.Action) -> None:
    track_parser = subparsers.add_parser(
        "track",
        help="manage feature-tracks (new/activate/park/unpark/done/oi-close/dispatch/set-goal/list/show)",
    )
    track_parser.add_argument(
        "--project-dir",
        default=".",
        metavar="DIR",
        help="project directory (default: current directory)",
    )
    track_subs = track_parser.add_subparsers(dest="track_subcommand", metavar="SUBCOMMAND")

    tn_parser = track_subs.add_parser("new", help="create a new track")
    tn_parser.add_argument("track_id", metavar="TRACK_ID")
    tn_parser.add_argument("--project-id", required=True, metavar="PROJECT_ID",
                           help="project_id for this track (required; ADR-007)")
    tn_parser.add_argument("--title", required=True, metavar="TITLE")
    tn_parser.add_argument("--goal", required=True, metavar="GOAL")
    tn_parser.add_argument("--priority", choices=["high", "medium", "low"], metavar="PRIORITY")
    tn_parser.add_argument("--project-dir", default=".", metavar="DIR")

    ta_parser = track_subs.add_parser("activate", help="activate a queued track")
    ta_parser.add_argument("track_id", metavar="TRACK_ID")
    ta_parser.add_argument("--project-id", required=True, metavar="PROJECT_ID",
                           help="project_id for this track (required)")
    ta_parser.add_argument("--reason", metavar="REASON")
    ta_parser.add_argument("--project-dir", default=".", metavar="DIR")

    tp_parser = track_subs.add_parser("park", help="park an active track")
    tp_parser.add_argument("track_id", metavar="TRACK_ID")
    tp_parser.add_argument("--project-id", required=True, metavar="PROJECT_ID",
                           help="project_id for this track (required)")
    tp_parser.add_argument("--reason", required=True, metavar="REASON")
    tp_parser.add_argument("--project-dir", default=".", metavar="DIR")

    tu_parser = track_subs.add_parser("unpark", help="unpark a parked track to queued")
    tu_parser.add_argument("track_id", metavar="TRACK_ID")
    tu_parser.add_argument("--project-id", required=True, metavar="PROJECT_ID",
                           help="project_id for this track (required)")
    tu_parser.add_argument("--reason", metavar="REASON")
    tu_parser.add_argument("--project-dir", default=".", metavar="DIR")

    td_parser = track_subs.add_parser("dispatch", help="create a dispatch for a track")
    td_parser.add_argument("track_id", metavar="TRACK_ID")
    td_parser.add_argument("--project-id", required=True, metavar="PROJECT_ID",
                           help="project_id for this track (required)")
    td_parser.add_argument("--pr", required=True, metavar="PR-ID")
    td_parser.add_argument("--terminal", required=True, choices=["T1", "T2", "T3"], metavar="TERMINAL")
    td_parser.add_argument("--instruction-file", metavar="PATH")
    td_parser.add_argument("--project-dir", default=".", metavar="DIR")

    tl_parser = track_subs.add_parser("list", help="list tracks")
    tl_parser.add_argument("--phase", choices=["queued", "active", "parked", "done"], metavar="PHASE")
    tl_parser.add_argument("--project-id", default=None, metavar="PROJECT_ID",
                           help="filter by project_id (default: resolved from git remote / VNX_PROJECT_ID)")
    tl_parser.add_argument("--all-projects", action="store_true",
                           help="show tracks across all projects (central operator view)")
    tl_parser.add_argument("--project-dir", default=".", metavar="DIR")

    ts_parser = track_subs.add_parser("show", help="show track detail")
    ts_parser.add_argument("track_id", metavar="TRACK_ID")
    ts_parser.add_argument("--project-id", default=None, metavar="PROJECT_ID",
                           help="project_id (default: resolved from git remote / VNX_PROJECT_ID)")
    ts_parser.add_argument("--project-dir", default=".", metavar="DIR")

    tdone_parser = track_subs.add_parser("done", help="close a track; asks for the close evidence of `objective close`")
    tdone_parser.add_argument("track_id", metavar="TRACK_ID")
    tdone_parser.add_argument("--project-id", required=True, metavar="PROJECT_ID",
                              help="project_id for this track (required; ADR-007)")
    tdone_parser.add_argument("--reason", required=True, metavar="REASON",
                              help="closure reason (required; recorded in phase history)")
    tdone_parser.add_argument("--project-dir", default=".", metavar="DIR")

    toic_parser = track_subs.add_parser("oi-close", help="non-destructively close a track open-item")
    toic_parser.add_argument("track_id", metavar="TRACK_ID")
    toic_parser.add_argument("oi_id", metavar="OI_ID")
    toic_parser.add_argument("--project-id", required=True, metavar="PROJECT_ID",
                             help="project_id for this track (required; ADR-007)")
    toic_parser.add_argument("--link-type", required=True,
                             choices=["blocks", "warns", "related"], metavar="LINK_TYPE",
                             help="link_type of the OI to close (blocks/warns/related)")
    toic_parser.add_argument("--reason", required=True, metavar="REASON",
                             help="resolution reason (required; recorded in audit trail)")
    toic_parser.add_argument("--project-dir", default=".", metavar="DIR")

    tsg_parser = track_subs.add_parser(
        "set-goal", help="set a track's goal_state (repair a too-thin goal)")
    tsg_parser.add_argument("track_id", metavar="TRACK_ID")
    tsg_parser.add_argument("goal", metavar="GOAL",
                            help="what 'done' looks like (>= goal_min_chars meaningful chars)")
    tsg_parser.add_argument("--project-id", required=True, metavar="PROJECT_ID",
                            help="project_id for this track (required; ADR-007)")
    tsg_parser.add_argument("--project-dir", default=".", metavar="DIR")


_HORIZON_CHOICES = ("now", "next", "later")
_PHASE_CHOICES = ("queued", "active", "parked", "done")
_OUTPUT_KIND_CHOICES = ("pr", "post", "deal", "doc")
_LANE_HINT_CHOICES = ("direct", "governed", "unset")
_PLAN_SCOPE_CHOICES = ("architecture", "light")
_SYNC_ROADMAP_HELP = (
    "REQUIRED: the ROADMAP-shaped file to import. Nothing is derived for you "
    "(ADR-047: the tracks DB is the plan source)"
)


def _common_horizon_args(p: argparse.ArgumentParser) -> None:
    p.add_argument(
        "--project-id",
        default=None,
        metavar="PROJECT_ID",
        help="project_id (default: resolved from VNX_PROJECT_ID / .vnx-project-id / "
             "git remote; never silently 'vnx-dev' — ADR-007)",
    )
    p.add_argument("--project-dir", default=".", metavar="DIR")
    p.add_argument("--json", action="store_true", help="emit JSON instead of a table")


def _register_objective_list_verb(subs: argparse.Action) -> None:
    """`list`: the horizon table, plus the repeatable blocked-track count.

    A separate registrar because ``_register_objective_verbs`` is already over
    the 70-executable-line ratchet limit: a new flag added inline would grow it.
    Flags mirror ``planning_cli``'s ``objective list`` parser exactly (enforced
    by tests/test_horizon_parity.py).
    """
    p_list = subs.add_parser("list", help="list objectives grouped by horizon")
    _common_horizon_args(p_list)
    p_list.add_argument("--horizon", choices=_HORIZON_CHOICES, default=None)
    p_list.add_argument("--phase", choices=_PHASE_CHOICES, default=None)
    p_list.add_argument("--all", action="store_true",
                        help="include done tracks (hidden by default)")
    p_list.add_argument(
        "--count-blocked", action="store_true", dest="count_blocked",
        help="print one repeatable count of blocked tracks: every track whose stored "
             "derived_status is 'blocked', over ALL tracks — the same definition as "
             "the 14-08 baseline of 76 — split plan-gate > dependency > other, each "
             "track counted once; --json lists every reason per track",
    )
    _register_closeout_verb(subs)


def _register_closeout_verb(subs: argparse.Action) -> None:
    p_closeout = subs.add_parser(
        "closeout",
        help="read-only: is the track complete? PRs, CI on main, open items, delivered work (exit 0|1|2|3)",
    )
    _common_horizon_args(p_closeout)
    p_closeout.add_argument("track_id", metavar="TRACK_ID")
    p_closeout.add_argument(
        "--repo-root", default="", dest="repo_root", metavar="PATH",
        help="git repo root for the gh lookups (default: resolved --project-dir)",
    )
    p_closeout.add_argument("--run-commands", action="store_true", dest="run_commands", help="run the declared check: commands on current origin/main")
    p_closeout.add_argument("--stage-review", action="store_true", dest="stage_review", help="stage (never fire) one review over the whole track when it needs one")


def _register_objective_verbs(subs: argparse.Action) -> None:
    """Register the objective-domain verbs shared by `vnx horizon` and the
    `vnx objective` backward-compat alias — same flags, same handlers."""
    _register_objective_add(subs)
    _register_objective_list_verb(subs)

    p_show = subs.add_parser("show", help="show one objective")
    _common_horizon_args(p_show)
    p_show.add_argument("track_id", metavar="TRACK_ID")

    p_sync = subs.add_parser(
        "sync", help="import one named ROADMAP file -> tracks (CHECK by default; --apply to write)"
    )
    _common_horizon_args(p_sync)
    p_sync.add_argument("--apply", action="store_true",
                        help="apply the idempotent projection (default: dry-run check)")
    p_sync.add_argument("--roadmap", default=None, metavar="FILE", help=_SYNC_ROADMAP_HELP)

    p_drift = subs.add_parser(
        "drift",
        help="advisory drift-gate: report declared-vs-derived divergence (exit 0)",
    )
    _common_horizon_args(p_drift)
    p_drift.add_argument(
        "--repo-root", default="", dest="repo_root", metavar="PATH",
        help="project repo root for the gh merge-state lookups "
             "(default: resolved --project-dir)",
    )

    p_reconcile = subs.add_parser(
        "reconcile",
        help="batch git-grounded auto-close: verify PR merge state via gh and close done tracks",
    )
    _common_horizon_args(p_reconcile)
    p_reconcile.add_argument(
        "--apply", action="store_true",
        help="close CONFIRMED tracks (default: check only — no phase writes)",
    )
    p_reconcile.add_argument(
        "--allow-closed-siblings", action="store_true", dest="allow_closed_siblings",
        help="CONFIRMED if >=1 PR merged even when siblings are CLOSED-unmerged",
    )
    p_reconcile.add_argument(
        "--max-gh-calls", type=int, default=50, dest="max_gh_calls", metavar="N",
        help="cap live gh pr view calls per run (default 50; excess -> deferred). "
             "Bounds ONLY gh pr view calls — other git calls (the single batched "
             "ls-remote dispatch-branch probe, OI-1078) are not counted",
    )
    p_reconcile.add_argument(
        "--repo-root", default="", dest="repo_root", metavar="PATH",
        help="git repo root for gh calls (default: resolved --project-dir)",
    )

    p_rec_review = subs.add_parser(
        "reconcile-review",
        help="record an operator review of a reconcile run (ok or false-candidate)",
    )
    _common_horizon_args(p_rec_review)
    p_rec_review.add_argument("run_id", help="run_id from reconcile_history.ndjson")
    p_rec_review.add_argument("--reviewer", required=True, help="reviewer name or id")
    p_rec_review.add_argument(
        "--verdict", required=True, choices=["ok", "false-candidate"],
        help="ok = candidate is correct; false-candidate = reconcile over-nominated this track",
    )
    p_rec_review.add_argument("--note", default="", help="optional review note")

    p_rec_streak = subs.add_parser(
        "reconcile-streak",
        help="compute the consecutive clean-run streak for the VNX_AUTO_CLOSE flip decision",
    )
    _common_horizon_args(p_rec_streak)

    p_close = subs.add_parser(
        "close",
        help="close-the-loop: advance declared phase to a terminal derived_status (human-gated)",
    )
    _common_horizon_args(p_close)
    p_close.add_argument("track_id")
    p_close.add_argument("--apply", action="store_true", help="write the transition (default: dry-run check)")
    p_close.add_argument("--approval-id", default="", help="operator approval token (REQUIRED with --apply)")
    p_close.add_argument("--run-commands", action="store_true", dest="run_commands",
                         help="let the closeout gate run the declared check: commands on current origin/main")
    p_close.add_argument("--include-parked", action="store_true",
                         help="allow closing a PARKED track (un-parks it; off by default)")
    p_close.add_argument(
        "--repo-root", default="", dest="repo_root", metavar="PATH",
        help="project repo root for the gh merge-state lookups "
             "(default: resolved --project-dir)",
    )
    p_close.add_argument(
        "--attest", default=None, metavar="REASON",
        help="operator attestation for ops-tracks with no PR evidence (requires --apply "
             "--approval-id). Appends the real PR via --pr when given, else fails open by "
             "appending ops-attest:<date>; refs already on the track are kept",
    )
    p_close.add_argument(
        "--pr", action="append", default=None, metavar="NNN",
        help="delivering PR ref(s) as #NNN or NNN, comma-separated or repeated. Only valid "
             "with --attest: APPENDS the real PR to the track's existing pr_ref (deduplicated, "
             "order kept, nothing replaced) instead of ops-attest:<date>. "
             "Without --attest, use `vnx objective link-pr` instead.",
    )
    p_close.add_argument(
        "--max-gh-calls", type=int, default=50, dest="max_gh_calls", metavar="N",
        help="cap live gh pr view calls for the track's pr_ref (default 50; a single "
             "close handles one track so the cap is rarely reached). Bounds the "
             "evidence gather so it is explicit rather than unbounded.",
    )

    p_reopen = subs.add_parser(
        "reopen", help="reopen a done track: done -> active (operator-gated, audited)",
    )
    _common_horizon_args(p_reopen)
    p_reopen.add_argument("track_id")
    p_reopen.add_argument("--approval-id", default="", dest="approval_id",
                          help="operator approval token (REQUIRED)")
    p_reopen.add_argument("--reason", default="",
                          help="reason for reopening (REQUIRED)")

    p_link_pr = subs.add_parser(
        "link-pr",
        help="manually link PR ref(s) to a track (retroactive/override; audited)",
    )
    _common_horizon_args(p_link_pr)
    p_link_pr.add_argument("track_id", metavar="TRACK_ID")
    p_link_pr.add_argument(
        "pr", nargs="+", metavar="PR",
        help="PR reference(s) as #NNN or NNN; comma-separated or repeated",
    )
    p_link_pr.add_argument(
        "--delivery", choices=("partial", "complete"), default="partial",
        help=_LINK_PR_DELIVERY_HELP,
    )

    p_unlink_pr = subs.add_parser(
        "unlink-pr",
        help="manually unlink PR ref(s) from a track (operator-gated inverse of "
             "link-pr; audited); also removes their delivery markers",
    )
    _common_horizon_args(p_unlink_pr)
    p_unlink_pr.add_argument("track_id", metavar="TRACK_ID")
    p_unlink_pr.add_argument(
        "pr", nargs="+", metavar="PR",
        help="PR reference(s) as #NNN or NNN; comma-separated or repeated",
    )
    p_unlink_pr.add_argument(
        "--reason", default="",
        help="REQUIRED, non-empty: why this PR reference is being removed "
             "(audited; no silent bypass — an empty reason is refused)",
    )

    p_remove_dep = subs.add_parser(
        "remove-dependency",
        help="remove one dependency edge from a track, by its full key "
             "(operator-gated; audited)",
    )
    _common_horizon_args(p_remove_dep)
    p_remove_dep.add_argument("track_id", metavar="TRACK_ID", help="the dependent (from) track")
    p_remove_dep.add_argument("to_track_id", metavar="TO_TRACK_ID", help="the track it depends on")
    p_remove_dep.add_argument(
        "--to-project-id", default="", dest="to_project_id",
        help="project of the to-track (default: --project-id)",
    )
    p_remove_dep.add_argument(
        "--reason", default="",
        help="REQUIRED, non-empty: why this edge is being removed "
             "(audited; no silent bypass — an empty reason is refused)",
    )

    p_unmark_delivery = subs.add_parser(
        "unmark-delivery",
        help="remove the delivery marker (partial|complete) of PR(s) on a track, "
             "returning them to unmarked; pr_ref is left alone (operator-gated; audited)",
    )
    _common_horizon_args(p_unmark_delivery)
    p_unmark_delivery.add_argument("track_id", metavar="TRACK_ID")
    p_unmark_delivery.add_argument(
        "pr", nargs="+", metavar="PR",
        help="PR reference(s) as #NNN or NNN; comma-separated or repeated",
    )
    p_unmark_delivery.add_argument(
        "--reason", default="",
        help="REQUIRED, non-empty: why this delivery marker is being removed "
             "(audited; no silent bypass — an empty reason is refused)",
    )

    _register_objective_finding_and_set_verbs(subs)


def _register_objective_finding_and_set_verbs(subs: argparse.Action) -> None:
    """`resolve-finding` (clear a phantom_guard block on a merged PR), then the `set-*` verbs."""
    p_finding = subs.add_parser(
        "resolve-finding", help="close a phantom_guard block on a merged PR or a report-only run (audited)")
    _common_horizon_args(p_finding)
    p_finding.add_argument("track_id", metavar="TRACK_ID")
    p_finding.add_argument("--finding", required=True, help="gate:phantom_guard:<dispatch-id>")
    proof = p_finding.add_mutually_exclusive_group(required=True)
    proof.add_argument("--pr", type=int, help="number of the merged PR")
    proof.add_argument("--report-only", action="store_true", help="the dispatch could only write its report")
    p_finding.add_argument("--reason", default="", help="REQUIRED, non-empty: why the finding is closed")
    _register_objective_set_verbs(subs)


_PLAN_QUESTION_HELP = "REQUIRED with architecture: the open design question, in one sentence"


def _register_objective_add(subs: argparse.Action) -> None:
    """`add`: an ad-hoc objective/track, born with its plan scope (P1)."""
    p_add = subs.add_parser("add", help="add an ad-hoc objective/track (no ROADMAP edit)")
    _common_horizon_args(p_add)
    p_add.add_argument("track_id", metavar="TRACK_ID")
    p_add.add_argument("title", metavar="TITLE")
    p_add.add_argument("goal_state", metavar="GOAL_STATE", help="what 'done' looks like")
    p_add.add_argument("--horizon", choices=_HORIZON_CHOICES, default=None)
    p_add.add_argument("--priority", default=None)
    p_add.add_argument(
        "--lane-hint", choices=_LANE_HINT_CHOICES, default=None, dest="lane_hint",
        metavar="LANE_HINT",
        help="descriptive dispatch-routing hint (governed|direct|unset); default unset",
    )
    p_add.add_argument(
        "--plan-scope", choices=_PLAN_SCOPE_CHOICES, default=None, dest="plan_scope",
        metavar="PLAN_SCOPE",
        help="REQUIRED for a new track: architecture (OI-PLAN-<track> is seeded, the "
             "plan-gate runs) or light (no plan-gate)",
    )
    p_add.add_argument("--plan-question", default=None, dest="plan_question", help=_PLAN_QUESTION_HELP)


def _register_objective_queue_verb(subs: argparse.Action) -> None:
    """`queue` (C1): the read-only "what is queued" overview (engine: `queue`).

    Registered by each objective entry point (`vnx horizon`, `vnx objective`)
    rather than by ``_register_objective_verbs``: that function is already over
    the function-size limit, so any line added to it is a ratchet violation.
    Flags mirror ``planning_cli``'s ``objective queue`` parser exactly. The
    one-line help says "queued work" because `vnx objective --help` must not
    name a deliverable verb (the deliverable plane is its own surface) — a
    "deliverables" mention defeats test_horizon_cli's alias-split assertion.
    """
    p_queue = subs.add_parser(
        "queue",
        help="queued work per track: state, delivering PR, dependencies",
    )
    _common_horizon_args(p_queue)
    p_queue.add_argument(
        "--objective", default=None, metavar="TRACK_ID",
        help="only show the deliverables of this track",
    )
    p_queue.add_argument(
        "--all", action="store_true",
        help="also show closed/done/cancelled/withdrawn deliverables (hidden by default)",
    )


def _register_objective_set_verbs(subs: argparse.Action) -> None:
    """The `set-*` verbs that patch one field of an existing track."""
    p_lane_hint = subs.add_parser(
        "set-lane-hint",
        help="set the descriptive dispatch lane_hint (governed|direct|unset) on a track",
    )
    _common_horizon_args(p_lane_hint)
    p_lane_hint.add_argument("track_id", metavar="TRACK_ID")
    p_lane_hint.add_argument(
        "lane_hint", choices=_LANE_HINT_CHOICES, metavar="LANE_HINT",
        help="descriptive dispatch-routing hint (governed|direct|unset)",
    )

    p_set_horizon = subs.add_parser(
        "set-horizon", help="move an existing track to now|next|later (audited)")
    _common_horizon_args(p_set_horizon)
    p_set_horizon.add_argument("track_id", metavar="TRACK_ID")
    p_set_horizon.add_argument("horizon", choices=_HORIZON_CHOICES, metavar="HORIZON",
                               help="now, next or later")

    p_plan_scope = subs.add_parser(
        "set-plan-scope",
        help="set a track's plan_scope by hand; --reason required, and --plan-question for architecture",
    )
    _common_horizon_args(p_plan_scope)
    p_plan_scope.add_argument("track_id", metavar="TRACK_ID")
    p_plan_scope.add_argument(
        "plan_scope", choices=_PLAN_SCOPE_CHOICES, metavar="PLAN_SCOPE",
        help="architecture or light",
    )
    p_plan_scope.add_argument("--reason", default="", help="REQUIRED: why the scope changes")
    p_plan_scope.add_argument("--plan-question", default=None, dest="plan_question", help=_PLAN_QUESTION_HELP)

    p_set_goal = subs.add_parser(
        "set-goal",
        help="repair a too-thin track goal (validated against the "
             "goal_min_chars threshold)",
    )
    _common_horizon_args(p_set_goal)
    p_set_goal.add_argument("track_id", metavar="TRACK_ID")
    p_set_goal.add_argument(
        "goal", metavar="GOAL",
        help="what 'done' looks like (>= goal_min_chars meaningful chars)",
    )

    p_autonomous = subs.add_parser(
        "set-autonomous-promotion",
        help="set the track opt-in autonomous_promotion_eligible (true|false); default false",
    )
    _common_horizon_args(p_autonomous)
    p_autonomous.add_argument("track_id", metavar="TRACK_ID")
    p_autonomous.add_argument("eligible", choices=("true", "false"), metavar="ELIGIBLE")


def _register_deliverable_add_verb(subs: argparse.Action) -> None:
    """`deliverable add`: plan a deliverable, optionally with its hard dependencies."""
    p_dadd = subs.add_parser("add", help="plan a deliverable (proposed dispatch)")
    _common_horizon_args(p_dadd)
    p_dadd.add_argument("--objective", required=True, metavar="TRACK_ID",
                        help="track/objective this deliverable belongs to")
    p_dadd.add_argument("--output-kind", required=True, choices=_OUTPUT_KIND_CHOICES,
                        metavar="KIND", dest="output_kind")
    p_dadd.add_argument("--title", required=True)
    p_dadd.add_argument(
        "--task-class", dest="task_class", default=None, metavar="CLASS",
        help="optional task class from the smart-router closed set "
             "(01_code_generation .. 07_translation) — the same rubric axis "
             "the plan-gate reads. Unknown values are refused.",
    )
    p_dadd.add_argument(
        "--routing-floor", dest="routing_floor", default=None, metavar="FLOOR",
        help="optional model-routing quality floor for this deliverable "
             "(free text, e.g. a model name) — the plan-gate's rubric axis 5.",
    )
    p_dadd.add_argument(
        "--dispatch-paths", dest="dispatch_paths", default=None, metavar="P1,P2",
        help="optional comma-separated repo paths this deliverable will touch; a "
             "plan-gate run without --dispatch-paths reads them",
    )
    p_dadd.add_argument("--depends-on", dest="depends_on", default=None, metavar="DLV1,DLV2",
                        help="comma-separated deliverables this one depends on (hard); an unknown id "
                             "or a cycle refuses the whole add (ADR-096)")


def _register_deliverable_verbs(subs: argparse.Action) -> None:
    """Register the deliverable-domain verbs shared by `vnx horizon deliverable`
    and the top-level `vnx deliverable` backward-compat alias."""
    _register_deliverable_add_verb(subs)

    _register_deliverable_list_verb(subs)

    p_dpromote = subs.add_parser(
        "promote", help="human gate: promote deliverable from proposed -> ready",
    )
    _common_horizon_args(p_dpromote)
    target = p_dpromote.add_mutually_exclusive_group(required=True)
    target.add_argument("dispatch_id", nargs="?")
    target.add_argument("--track", metavar="TRACK_ID", help="operator only: every proposed deliverable of the track")

    p_dclose = subs.add_parser(
        "close",
        help="afboeken (done): close a ready deliverable -> completed "
             "(operator-attested PR evidence)",
    )
    _common_horizon_args(p_dclose)
    p_dclose.add_argument("dispatch_id")
    p_dclose.add_argument(
        "--evidence", required=True, metavar="PR",
        help="delivering PR as #NNN or NNN (REQUIRED). Records an operator "
             "attestation of what delivered the work; VNX does not verify the "
             "merge state at close time.",
    )

    p_dset = subs.add_parser(
        "set",
        help="tag an EXISTING deliverable with task_class/routing_floor "
             "(the rubric fields the plan-gate reads)",
    )
    _common_horizon_args(p_dset)
    p_dset.add_argument("dispatch_id")
    p_dset.add_argument(
        "--task-class", dest="task_class", default=None, metavar="CLASS",
        help="task class from the smart-router closed set (01_code_generation "
             ".. 07_translation). Unknown values are refused. At least one of "
             "--task-class/--routing-floor/--dispatch-paths is required.",
    )
    p_dset.add_argument(
        "--routing-floor", dest="routing_floor", default=None, metavar="FLOOR",
        help="model-routing quality floor for this deliverable (free text, "
             "e.g. a model name). At least one of "
             "--task-class/--routing-floor/--dispatch-paths is required.",
    )
    p_dset.add_argument(
        "--dispatch-paths", dest="dispatch_paths", default=None, metavar="P1,P2",
        help="comma-separated repo paths this deliverable will touch (replaces "
             "the stored list)",
    )
    _register_deliverable_retarget_verb(subs)


def _register_deliverable_list_verb(subs: argparse.Action) -> None:
    """`deliverable list`: grouped by objective, withdrawn ones only with --all."""
    p_dlist = subs.add_parser("list", help="list deliverables grouped by objective")
    _common_horizon_args(p_dlist)
    p_dlist.add_argument("--objective", default=None, metavar="TRACK_ID")
    p_dlist.add_argument("--all", action="store_true", help="also show withdrawn deliverables (hidden by default)")


def _register_deliverable_retarget_verb(subs: argparse.Action) -> None:
    """`deliverable retarget`, `withdraw` and `end-attempt`: move or end, without delivery."""
    p = subs.add_parser("retarget", help="move a proposed/ready deliverable to another track")
    _common_horizon_args(p)
    p.add_argument("dispatch_id")
    p.add_argument("--objective", required=True, metavar="TRACK_ID", help="the track to move it to")
    p.add_argument("--reason", required=True, help="why it moves (REQUIRED, in the audit event)")
    p.add_argument("--include-parked", action="store_true", dest="include_parked", help="allow a parked target")
    p = subs.add_parser("withdraw", help="end a proposed/ready/failed_delivery/timed_out deliverable")
    _common_horizon_args(p)
    p.add_argument("dispatch_id")
    p.add_argument("--reason", required=True, help="why it is not built (REQUIRED, in the audit event)")
    p = subs.add_parser("end-attempt", help="end a failed_delivery/timed_out round (not a deliverable)")
    _common_horizon_args(p)
    p.add_argument("dispatch_id")
    p.add_argument("--reason", required=True, help="why the round is ended (REQUIRED, in the audit event)")
    p.add_argument("--replaced-by", dest="replaced_by", metavar="DISPATCH_ID", help="completed successor round")
    _register_deliverable_dependency_verbs(subs)


def _register_deliverable_dependency_verbs(subs: argparse.Action) -> None:
    """`deliverable depend`, `undepend` and `deps`: order between deliverables (ADR-096)."""
    p = subs.add_parser("depend", help="record that a deliverable depends on another (a cycle is refused)")
    _common_horizon_args(p)
    p.add_argument("dispatch_id")
    p.add_argument("--on", required=True, metavar="DLV", help="the deliverable it depends on")
    p.add_argument("--kind", choices=("hard", "soft"), default="hard", help="hard (default) or soft")
    p = subs.add_parser("undepend", help="remove a dependency; the row stays with the reason")
    _common_horizon_args(p)
    p.add_argument("dispatch_id")
    p.add_argument("--on", required=True, metavar="DLV", help="the deliverable it no longer depends on")
    p.add_argument("--reason", required=True, help="why it is removed (REQUIRED, may not be empty)")
    p = subs.add_parser("deps", help="dependencies of a deliverable, both directions, active and removed")
    _common_horizon_args(p)
    p.add_argument("dispatch_id")
    p = subs.add_parser(
        "fireable",
        help="the ready deliverables a T0 can fire together now: no open predecessor, no overlap "
             "(all tracks of the project by default; --horizon narrows to one band)",
    )
    _common_horizon_args(p)
    p.add_argument("--horizon", choices=_HORIZON_CHOICES, default=None,
                   help="limit to deliverables on tracks in that horizon band (default: all tracks)")
    p.add_argument("--repo-root", default="", dest="repo_root", metavar="PATH",
                   help="git repo root for the open-PR and directory lookups (default: --project-dir)")


def _register_plan_gate_sign_verb(subs: argparse.Action) -> None:
    """`plan-gate sign`: the operator signs the latest plan-gate pass of a track (OI-2849)."""
    p_psign = subs.add_parser("sign", help="operator only: sign the latest plan-gate pass so a T0 may promote (ADR-056)")
    _common_horizon_args(p_psign)
    p_psign.add_argument("track_id")
    p_psign.add_argument("--key", required=True, help="the operator's SSH private key path")
    p_psign.add_argument("--identity", required=True, help="signer identity, as in allowed_signers")


def _register_plan_gate_verbs(subs: argparse.Action) -> None:
    """Register the plan-gate-domain verbs under `vnx horizon plan-gate`."""
    p_pseed = subs.add_parser(
        "seed", help="seed the OI-PLAN blocker (track stays blocked until the gate passes)",
    )
    _common_horizon_args(p_pseed)
    p_pseed.add_argument("track_id")

    p_prun = subs.add_parser(
        "run", help="run the panel over a plan doc; on PASS, resolve the blocker",
    )
    _common_horizon_args(p_prun)
    p_prun.add_argument("track_id")
    p_prun.add_argument(
        "--doc", default=None,
        help="path to the plan doc under review. Optional: when omitted, the "
             "track's goal_state is the plan (it must carry at least "
             "goal_min_chars meaningful characters from configs/plan_gate_panel.yaml).",
    )
    p_prun.add_argument(
        "--panel-seats",
        dest="panel_seats",
        default="",
        help="comma-separated seat labels to run instead of the default seat; "
             "logged as an override, unknown labels fail loud. Default: default_seat.",
    )
    p_prun.add_argument(
        "--seat-timeout",
        dest="seat_timeout",
        type=int,
        default=None,
        help="per-seat deadline in seconds before a panelist times out and books a "
             "fabricated abstention (OI-1068). Defaults to 900.",
    )
    p_prun.add_argument(
        "--dispatch-paths",
        dest="dispatch_paths",
        default=None,
        help="comma-separated repo paths the plan touches; they derive the governance "
             "weight (variant) in the trace. The seat count does not follow it: one "
             "default seat, a second on BLOCK.",
    )
    p_prun.add_argument(
        "--task-class",
        dest="task_class",
        default=None,
        help="task class for the plan from the smart-router closed set; it feeds "
             "the governance weight in the trace. A new feature no longer gets "
             "more seats.",
    )
    p_prun.add_argument(
        "--irreversible",
        dest="irreversible",
        action="store_true",
        help="declare the change irreversible (deletion/rename/big architecture "
             "refactor); forces coding-strict in the trace, not more seats.",
    )

    p_pstat = subs.add_parser(
        "status", help="show a track's plan-gate state + derived_status",
    )
    _common_horizon_args(p_pstat)
    p_pstat.add_argument("track_id")

    p_patt = subs.add_parser(
        "attest",
        help="operator escape-hatch: attest the plan gate as passed without re-running the panel",
    )
    _common_horizon_args(p_patt)
    p_patt.add_argument("track_id")
    p_patt.add_argument("--reason", default=None,
                        help="operator attestation reason (REQUIRED)")
    p_patt.add_argument("--approval-id", dest="approval_id", default=None,
                        help="operator approval token (REQUIRED)")

    p_pmiss = subs.add_parser(
        "missing-reasons",
        help="list resolved plan-gate blockers with no resolution_reason (read-only)",
    )
    _common_horizon_args(p_pmiss)

    p_pbackfill = subs.add_parser(
        "backfill-reason",
        help="record the missing resolution_reason on an already-resolved plan-gate blocker",
    )
    _common_horizon_args(p_pbackfill)
    p_pbackfill.add_argument("track_id")
    p_pbackfill.add_argument("--reason", default=None, help="operator reason (REQUIRED)")
    p_pbackfill.add_argument("--approval-id", dest="approval_id", default=None,
                             help="operator approval token (REQUIRED)")

    p_preblock = subs.add_parser(
        "reblock",
        help="put back a wrongly-lifted plan-gate blocker (track is blocked again)",
    )
    _common_horizon_args(p_preblock)
    p_preblock.add_argument("track_id")
    p_preblock.add_argument("--reason", default=None, help="operator reason (REQUIRED)")
    p_preblock.add_argument("--approval-id", dest="approval_id", default=None,
                            help="operator approval token (REQUIRED)")

    p_pbatch = subs.add_parser(
        "batch",
        help="run the gate over a set of OI-PLAN-blocked tracks (resumeable; "
             "--dry-run first shows the class + seat count WITHOUT calling a model)",
    )
    _common_horizon_args(p_pbatch)
    p_pbatch.add_argument(
        "--track", action="append", default=None, metavar="TRACK_ID",
        help="explicit track id(s) to gate (repeatable); unknown ids fail loud. "
             "Default: every track with an open OI-PLAN blocker.",
    )
    p_pbatch.add_argument(
        "--limit", type=int, default=None, metavar="N",
        help="cap the number of tracks processed; composes with --track (not "
             "mutually exclusive).",
    )
    p_pbatch.add_argument(
        "--restart", action="store_true",
        help="re-run all selected tracks, ignoring the resume store.",
    )
    p_pbatch.add_argument(
        "--dry-run", action="store_true",
        help="show each track's gate class + seat count without calling any "
             "model. Standard first step before a real batch.",
    )
    p_pbatch.add_argument(
        "--panel-seats",
        dest="panel_seats",
        default="",
        help="comma-separated seat labels to run instead of the default seat; "
             "logged as an override, unknown labels fail loud. Default: default_seat.",
    )
    p_pbatch.add_argument(
        "--seat-timeout",
        dest="seat_timeout",
        type=int,
        default=None,
        help="per-seat deadline in seconds before a panelist times out and books a "
             "fabricated abstention (OI-1068). Defaults to 900.",
    )
    p_pbatch.add_argument(
        "--dispatch-paths",
        dest="dispatch_paths",
        default=None,
        help="comma-separated repo paths the plan touches; they derive the governance "
             "weight (variant) in the trace, not the seat count.",
    )
    p_pbatch.add_argument(
        "--task-class",
        dest="task_class",
        default=None,
        help="task class for the plan from the smart-router closed set; it feeds "
             "the governance weight in the trace. A new feature no longer gets "
             "more seats.",
    )
    p_pbatch.add_argument(
        "--irreversible",
        dest="irreversible",
        action="store_true",
        help="declare the change irreversible (deletion/rename/big architecture "
             "refactor); forces coding-strict in the trace, not more seats.",
    )


def _register_horizon_subparser(subparsers: argparse.Action) -> None:
    horizon_parser = subparsers.add_parser(
        "horizon",
        help="planning layer: objectives, deliverables, plan-gate (aliases: objective, deliverable)",
    )
    horizon_parser.add_argument("--project-dir", default=".", metavar="DIR")
    horizon_subs = horizon_parser.add_subparsers(dest="horizon_verb", metavar="VERB")
    _register_objective_verbs(horizon_subs)
    _register_objective_queue_verb(horizon_subs)

    dlv_parser = horizon_subs.add_parser(
        "deliverable", help="deliverable plane (proposed dispatches)"
    )
    dlv_parser.add_argument("--project-dir", default=".", metavar="DIR")
    dlv_subs = dlv_parser.add_subparsers(dest="deliverable_verb", metavar="VERB")
    _register_deliverable_verbs(dlv_subs)

    pg_parser = horizon_subs.add_parser(
        "plan-gate", help="plan-first gate: a multi-model panel reviews a plan before any build"
    )
    pg_parser.add_argument("--project-dir", default=".", metavar="DIR")
    pg_subs = pg_parser.add_subparsers(dest="plan_gate_verb", metavar="VERB")
    _register_plan_gate_verbs(pg_subs)
    _register_plan_gate_sign_verb(pg_subs)


def _register_objective_subparser(subparsers: argparse.Action) -> None:
    """Backward-compat alias: `vnx objective <verb>` — same verbs/handlers as
    `vnx horizon <verb>` (bin/vnx parity)."""
    objective_parser = subparsers.add_parser(
        "objective", help="alias for `vnx horizon` (backward compat)",
    )
    objective_parser.add_argument("--project-dir", default=".", metavar="DIR")
    objective_subs = objective_parser.add_subparsers(dest="objective_verb", metavar="VERB")
    _register_objective_verbs(objective_subs)
    _register_objective_queue_verb(objective_subs)


def _register_deliverable_subparser(subparsers: argparse.Action) -> None:
    """Backward-compat alias: `vnx deliverable <verb>` — same handlers as
    `vnx horizon deliverable` (bin/vnx parity)."""
    deliverable_parser = subparsers.add_parser(
        "deliverable", help="alias for `vnx horizon deliverable` (backward compat)",
    )
    deliverable_parser.add_argument("--project-dir", default=".", metavar="DIR")
    deliverable_subs = deliverable_parser.add_subparsers(dest="deliverable_verb", metavar="VERB")
    _register_deliverable_verbs(deliverable_subs)


def _register_handoff_subparser(subparsers: argparse.Action) -> None:
    handoff_parser = subparsers.add_parser(
        "handoff",
        help="print the briefing of a handoff.md (show)",
    )
    handoff_parser.add_argument("--project-dir", default=".", metavar="DIR")
    handoff_parser.add_argument(
        "--project-id",
        default=None,
        metavar="PROJECT_ID",
        help="project_id (default: resolved from VNX_PROJECT_ID / .vnx-project-id / git remote)",
    )
    handoff_subs = handoff_parser.add_subparsers(dest="handoff_subcommand", metavar="SUBCOMMAND")

    show_parser = handoff_subs.add_parser("show", help="print the resume briefing parsed from handoff.md")
    show_parser.add_argument(
        "--logdir",
        default=None,
        metavar="DIR",
        help="directory containing handoff.md (default: the project_id+terminal-scoped rotation dir)",
    )
    show_parser.add_argument("--terminal", default="T0", metavar="TERMINAL")
    # SUPPRESS (not "." / None): the subparsers action parses each subcommand
    # into a FRESH namespace and then copies every attribute from it back
    # onto the parent namespace — including untouched defaults. Without
    # SUPPRESS, that copy silently clobbers a --project-dir/--project-id
    # already set at the parent `handoff` level (e.g. `vnx handoff
    # --project-id foo show`) back to this subparser's own default. SUPPRESS
    # means "don't set this attribute at all unless the user passed it here",
    # so an unset flag on the subcommand never overwrites a value the parent
    # already resolved.
    show_parser.add_argument("--project-dir", default=argparse.SUPPRESS, metavar="DIR")
    show_parser.add_argument("--project-id", default=argparse.SUPPRESS, metavar="PROJECT_ID")


def _register_migrate_subparser(subparsers: argparse.Action) -> None:
    migrate_parser = subparsers.add_parser(
        "migrate",
        help="apply runtime DB migrations (tracks, pool, dispatch tables)",
    )
    migrate_parser.add_argument(
        "--project-dir",
        default=".",
        metavar="DIR",
        help="project directory to resolve data root from (default: current directory)",
    )
    migrate_parser.add_argument(
        "--relocate-legacy",
        action="store_true",
        help="copy a pre-#1437 XDG store into the central store (deletes nothing)",
    )
    migrate_parser.add_argument(
        "--legacy-path",
        default=None,
        metavar="DIR",
        help="legacy store to relocate (required with --relocate-legacy; no auto-discovery)",
    )
    migrate_parser.add_argument(
        "--project-id",
        default=None,
        metavar="PROJECT_ID",
        help="tenant of the relocated store (required with --relocate-legacy)",
    )
    migrate_parser.add_argument(
        "--assume-owner",
        default=None,
        metavar="REASON",
        help="record why an unstamped (schema-v14) store belongs to --project-id",
    )


def _register_learning_decide_rule(learning_subs: argparse.Action) -> None:
    lr_decide = learning_subs.add_parser(
        "decide-rule",
        help=(
            "record an operator decision on queued prevention rules as one bundle "
            "(approved|rejected); writes a record with a minted approval_id"
        ),
    )
    lr_decide.add_argument("--project-dir", default=".", metavar="DIR")
    lr_decide.add_argument(
        "--rule-id", dest="rule_ids", action="append", required=True, metavar="ID",
        help="queued rule id (repeat for one bundle)",
    )
    lr_decide.add_argument(
        "--decision", dest="decision", required=True, choices=["approved", "rejected"],
        help="the decision to record",
    )
    lr_decide.add_argument("--reason", dest="reason", required=True, help="non-empty rationale")
    lr_decide.add_argument("--by", dest="by", required=True, help="who decides")
    lr_decide.add_argument(
        "--effect-criterion", dest="effect_criterion", default=None,
        help="how the effect is measured (REQUIRED with --decision approved)",
    )
    lr_decide.add_argument(
        "--stop-condition", dest="stop_condition", default=None,
        help="when the rule is switched off again (REQUIRED with --decision approved)",
    )


def _register_learning_operator_tier(learning_subs: argparse.Action) -> None:
    _register_learning_decide_rule(learning_subs)
    _register_learning_steering(learning_subs)
    _register_learning_decide_steering(learning_subs)


def _register_learning_decide_steering(learning_subs: argparse.Action) -> None:
    lr_ds = learning_subs.add_parser(
        "decide-steering",
        help="record an operator decision on a steering proposal (approve|reject|apply); approve changes nothing by itself",
        epilog="exit codes: 0 recorded, 1 unknown proposal id, 2 usage error or decision refused, 3 unreadable store",
    )
    lr_ds.add_argument("proposal_id", metavar="PROPOSAL_ID", help="id from `vnx learning steering proposals`")
    lr_ds.add_argument("action", choices=["approve", "reject", "apply"])
    lr_ds.add_argument("--project-dir", default=".", metavar="DIR")
    lr_ds.add_argument("--approval-id", dest="approval_id", required=True, help="operator approval token (REQUIRED)")
    lr_ds.add_argument("--reason", dest="reason", required=True, help="non-empty rationale (REQUIRED)")
    lr_ds.add_argument("--applied-ref", dest="applied_ref", default="", help="PR number or commit (REQUIRED with apply)")


def _register_learning_steering(learning_subs: argparse.Action) -> None:
    lr_steer = learning_subs.add_parser(
        "steering",
        help="operator steering (ADR-072): `report`, `show --case` and `proposals [--status S] [--json]`",
    )
    lr_steer.add_argument("steering_args", nargs=argparse.REMAINDER, metavar="ARGS")


def _register_learning_subparser(subparsers: argparse.Action) -> None:
    learning_parser = subparsers.add_parser(
        "learning",
        help="operator-gated proposal tier for the intelligence self-learning loop",
    )
    learning_parser.add_argument(
        "--project-dir",
        default=".",
        metavar="DIR",
        help="project directory (default: current directory)",
    )
    learning_subs = learning_parser.add_subparsers(
        dest="learning_subcommand", metavar="SUBCOMMAND"
    )

    lr_run = learning_subs.add_parser(
        "run",
        help="run the daily learning cycle and queue proposals for operator review",
    )
    lr_run.add_argument("--project-dir", default=".", metavar="DIR")
    lr_run.add_argument(
        "--from-history",
        dest="from_history",
        action="store_true",
        help="mine full receipt history (all-time window) instead of the default 24h window",
    )

    lr_status = learning_subs.add_parser("status", help="show pending proposal counts")
    lr_status.add_argument("--project-dir", default=".", metavar="DIR")

    lr_review = learning_subs.add_parser(
        "review", help="show pending proposals for operator review"
    )
    lr_review.add_argument("--project-dir", default=".", metavar="DIR")
    lr_review.add_argument(
        "--mode",
        default="all",
        choices=["all", "rules", "archival"],
        help="which proposals to show: rules, archival, or all (default: all)",
    )

    lr_ab = learning_subs.add_parser(
        "tagger-ab",
        help=(
            "read-only A/B: tag-overlap precision WITH tagger (LLM) vs WITHOUT "
            "(deterministic derive_tags). Reports rescue-rate + cost. "
            "Does NOT set VNX_TAGGER_ENABLED."
        ),
    )
    lr_ab.add_argument("--project-dir", default=".", metavar="DIR")
    lr_ab.add_argument(
        "--sample",
        type=int,
        default=20,
        metavar="N",
        help="number of patterns to sample (default: 20; keep small — each makes one LLM call)",
    )
    lr_ab.add_argument(
        "--seed",
        type=int,
        default=42,
        metavar="SEED",
        help="random seed for deterministic sampling (default: 42)",
    )

    lr_gs = learning_subs.add_parser(
        "grounding-shadow",
        help="compare V1 (substring-join) vs V2 (junction) confidence grounding — read-only",
    )
    lr_gs.add_argument("--project-dir", default=".", metavar="DIR")
    lr_gs.add_argument(
        "--limit",
        type=int,
        default=50,
        metavar="N",
        help="max recent dispatches to analyse (default: 50)",
    )

    lr_sr = learning_subs.add_parser(
        "skill-refine",
        help=(
            "generate operator-gated skill-refinement proposals from rework attribution. "
            "Read-only w.r.t. skill files; writes pending_skill_refinements.json for review."
        ),
    )
    lr_sr.add_argument("--project-dir", default=".", metavar="DIR")
    lr_sr.add_argument(
        "--threshold",
        type=float,
        default=0.3,
        metavar="RATE",
        help="rework-rate threshold above which a role is considered rework-prone (default: 0.3)",
    )

    lr_srw = learning_subs.add_parser(
        "skill-review",
        help="show pending skill-refinement proposals for operator review",
    )
    lr_srw.add_argument("--project-dir", default=".", metavar="DIR")
    lr_srw.add_argument(
        "--show-diff",
        dest="show_diff",
        action="store_true",
        help="display the full unified diff for each proposal",
    )

    # Operator disposition verbs (OI-1076 / OI-1038): the consumer the proposal
    # tier was missing. Form mirrors horizon close / objective reopen —
    # --approval-id is the gate token, --reason is mandatory.
    lr_approve = learning_subs.add_parser(
        "approve",
        help=(
            "approve a pending_archival/supersede candidate (operator-gated). "
            "supersede → sets valid_until on the DB row; archive → removes the "
            "pattern_usage row."
        ),
    )
    lr_approve.add_argument("pattern_id", metavar="PATTERN_ID",
                            help="candidate pattern_id from `vnx learning review`")
    lr_approve.add_argument("--project-dir", default=".", metavar="DIR")
    lr_approve.add_argument(
        "--approval-id",
        dest="approval_id",
        default="",
        required=True,
        help="operator approval token (REQUIRED — the human gate)",
    )
    lr_approve.add_argument(
        "--reason",
        dest="reason",
        default="",
        required=True,
        help="non-empty rationale for the approval (REQUIRED)",
    )
    lr_approve.add_argument(
        "--source-table",
        dest="source_table",
        default=None,
        choices=["success_patterns", "prevention_rules"],
        help="disambiguate when the same id appears in two tables",
    )

    lr_dismiss = learning_subs.add_parser(
        "dismiss",
        help=(
            "dismiss a pending_archival/supersede candidate (operator-gated). "
            "Removes the candidate from the queue without a DB mutation."
        ),
    )
    lr_dismiss.add_argument("pattern_id", metavar="PATTERN_ID",
                            help="candidate pattern_id from `vnx learning review`")
    lr_dismiss.add_argument("--project-dir", default=".", metavar="DIR")
    lr_dismiss.add_argument(
        "--approval-id",
        dest="approval_id",
        default="",
        required=True,
        help="operator approval token (REQUIRED — the human gate)",
    )
    lr_dismiss.add_argument(
        "--reason",
        dest="reason",
        default="", required=True,
        help="non-empty rationale for the dismissal (REQUIRED)",
    )
    lr_dismiss.add_argument(
        "--source-table",
        dest="source_table",
        default=None,
        choices=["success_patterns", "prevention_rules"],
        help="disambiguate when the same id appears in two tables",
    )
    _register_learning_operator_tier(learning_subs)


def _register_dream_subparser(subparsers: argparse.Action) -> None:
    dream_parser = subparsers.add_parser(
        "dream",
        help="auto-dream memory consolidation (ADR-019)",
    )
    dream_subs = dream_parser.add_subparsers(dest="dream_subcommand", metavar="SUBCOMMAND")

    dream_run_p = dream_subs.add_parser("run", help="run a consolidation cycle")
    dream_run_p.add_argument("--project-id", default=None, metavar="ID")
    dream_run_p.add_argument("--project-dir", dest="project_dir", default=".", metavar="DIR")
    dream_run_p.add_argument("--dry-run", action="store_true", help="emit events but skip DB writes")

    dream_status_p = dream_subs.add_parser("status", help="show latest cycle results")
    dream_status_p.add_argument("--project-id", default=None, metavar="ID")
    dream_status_p.add_argument("--project-dir", dest="project_dir", default=".", metavar="DIR")

    dream_review_p = dream_subs.add_parser("review", help="approve or reject a pending cycle")
    dream_review_p.add_argument("cycle_id", metavar="CYCLE_ID")
    dream_review_p.add_argument("--project-id", default=None, metavar="ID")
    dream_review_p.add_argument("--project-dir", dest="project_dir", default=".", metavar="DIR")
    dream_review_p.add_argument("--approve", action="store_true", help="approve without prompting")
    dream_review_p.add_argument("--reject", action="store_true", help="reject without prompting")
    dream_review_p.add_argument("--reason", default="operator rejected", metavar="REASON")

    dream_history_p = dream_subs.add_parser("history", help="show recent cycles")
    dream_history_p.add_argument("--project-id", default=None, metavar="ID")
    dream_history_p.add_argument("--project-dir", dest="project_dir", default=".", metavar="DIR")
    dream_history_p.add_argument("--limit", type=int, default=10, metavar="N")

    dream_install_p = dream_subs.add_parser(
        "install-scheduler", help="install nightly auto-dream scheduler (macOS/Linux)"
    )
    dream_install_p.add_argument("--project-id", default=None, metavar="ID")
    dream_install_p.add_argument("--project-dir", dest="project_dir", default=".", metavar="DIR")

    dream_subs.add_parser(
        "uninstall-scheduler", help="remove nightly auto-dream scheduler"
    )


def _register_daily_metrics_subparser(subparsers: argparse.Action) -> None:
    """``vnx daily-metrics``: install the job, pass every other verb through.

    Removal of the job follows as its own verb in a later change (PR-13b); this
    text names no command that does not exist yet.

    The handler is bound with ``set_defaults(func=...)`` instead of growing the
    ``elif`` chain in ``_dispatch_command``: that function is already at the
    70-line ratchet limit (``scripts/ci/check_function_size_ratchet.py``), and
    ``main()`` runs a bound handler before the chain — the same route
    ``pool`` takes.
    """
    daily_metrics_parser = subparsers.add_parser(
        "daily-metrics",
        help=(
            "daily metrics: install the required per-project 04:10 job, every other "
            "verb passes through to scripts/daily_metrics.py"
        ),
        description=(
            "Daily metrics. `install --project-id ID` installs the job required per project "
            "(ADR-063 amendment 2026-11-25, 04:10 local). Removal of that job follows "
            "as a verb in a later change. Every other verb (collect, daily, "
            "propose, approve, verdict, report) is passed to "
            "scripts/daily_metrics.py unchanged."
        ),
    )
    daily_metrics_parser.add_argument(
        "daily_metrics_args",
        nargs=argparse.REMAINDER,
        metavar="ARGS",
        help="verb and its arguments, passed through unchanged",
    )
    daily_metrics_parser.set_defaults(func=_run_daily_metrics_command)


def _run_daily_metrics_command(args: argparse.Namespace) -> int:
    from vnx_cli.commands.daily_metrics import vnx_daily_metrics

    return vnx_daily_metrics(args)


def _register_attest_subparser(subparsers: argparse.Action) -> None:
    attest_parser = subparsers.add_parser(
        "attest",
        help="write and verify in-repo attestation records (governance D2)",
    )
    attest_subs = attest_parser.add_subparsers(dest="attest_subcommand", metavar="SUBCOMMAND")

    aw = attest_subs.add_parser("write", help="write attest record for the current branch")
    aw.add_argument("--dispatch-id", required=True, dest="dispatch_id", metavar="DISPATCH_ID",
                    help="Dispatch-ID of the governed build")
    aw.add_argument("--deliverable", required=True, metavar="DELIVERABLE",
                    help="deliverable being attested (e.g. D2)")
    aw.add_argument("--track", required=True, metavar="TRACK_ID",
                    help="track/objective ID")
    aw.add_argument("--gate-ref", dest="gate_ref", default="no-gate-ref", metavar="REF",
                    help="plan-gate pass reference")
    aw.add_argument("--signer", default="vnx@local", metavar="IDENTITY",
                    help="signer identity (must match an allowed_signers entry)")
    aw.add_argument("--key", default=None, metavar="KEY_PATH",
                    help="SSH private key for detached signature (optional; unsigned if omitted)")
    aw.add_argument("--base-ref", dest="base_ref", default="origin/main", metavar="REF",
                    help="base branch for merge-base (default: origin/main)")
    aw.add_argument("--no-commit", dest="no_commit", action="store_true",
                    help="write the record file only; skip git add + commit")
    aw.add_argument("--project-dir", default=".", metavar="DIR",
                    help="repository root (default: current directory)")

    av = attest_subs.add_parser("verify", help="verify a branch attest record")
    av.add_argument("--allowed-signers", dest="allowed_signers", default=None, metavar="PATH",
                    help="path to SSH allowed_signers file (auto-detected if omitted)")
    av.add_argument("--base-ref", dest="base_ref", default="origin/main", metavar="REF",
                    help="base branch for merge-base (default: origin/main)")
    av.add_argument("--project-dir", default=".", metavar="DIR",
                    help="repository root (default: current directory)")

    avp = attest_subs.add_parser(
        "verify-pr",
        help="verify attestation for a PR (D3 gate — used by GitHub Action)",
    )
    avp.add_argument("--base-ref", dest="base_ref", default="origin/main", metavar="REF",
                     help="base branch for merge-base (default: origin/main)")
    avp.add_argument("--head-ref", dest="head_ref", default="HEAD", metavar="REF",
                     help="PR head ref to verify (default: HEAD)")
    avp.add_argument("--allowed-signers", dest="allowed_signers", default=None, metavar="PATH",
                     help="override allowed_signers path (default: resolved from base branch)")
    avp.add_argument("--verbose", action="store_true",
                     help="emit diagnostic lines to stderr")
    avp.add_argument("--project-dir", default=".", metavar="DIR",
                     help="repository root (default: current directory)")

    # D4: signed, budgeted, audited gate override
    aov = attest_subs.add_parser(
        "override",
        help="record a signed, budgeted gate override (D4 — recorded deviation, never silent)",
    )
    aov.add_argument("--reason", required=True, metavar="REASON",
                     help="non-empty justification (permanent audit record)")
    aov.add_argument("--key", required=True, metavar="KEY_PATH",
                     help="SSH private key for signing (must match an allowed_signers entry)")
    aov.add_argument("--signer", default="vnx@local", metavar="IDENTITY",
                     help="signer identity (must match an allowed_signers entry at base branch)")
    aov.add_argument("--dispatch-id", dest="dispatch_id", default="override", metavar="ID",
                     help="dispatch ID or override slug for traceability")
    aov.add_argument("--base-ref", dest="base_ref", default="origin/main", metavar="REF",
                     help="base branch for merge-base (default: origin/main)")
    aov.add_argument("--head-ref", dest="head_ref", default="HEAD", metavar="REF",
                     help="PR head ref (default: HEAD)")
    aov.add_argument("--no-commit", dest="no_commit", action="store_true",
                     help="write record files only; skip git add + commit")
    aov.add_argument("--project-dir", default=".", metavar="DIR",
                     help="repository root (default: current directory)")

    # Signed delegation mandate (issue / revoke)
    am = attest_subs.add_parser(
        "mandate",
        help="issue or revoke a signed delegation mandate for governed dispatches",
    )
    am_subs = am.add_subparsers(dest="mandate_subcommand", metavar="SUBCOMMAND")

    ami = am_subs.add_parser("issue", help="sign and issue a delegation mandate")
    ami.add_argument("--key", required=True, metavar="KEY_PATH",
                     help="SSH private key for signing the mandate")
    ami.add_argument("--signer", default="vnx@local", metavar="IDENTITY",
                     help="signer identity (must match an allowed_signers entry)")
    ami.add_argument("--mandate-id", dest="mandate_id", default=None, metavar="ID",
                     help="stable mandate ID (default: generated)")
    ami.add_argument("--project-id", dest="project_id", default=None, metavar="ID",
                     help="project the mandate is bound to (default: VNX_PROJECT_ID)")
    ami.add_argument("--expires-at", dest="expires_at", required=True, metavar="ISO8601",
                     help="mandatory expiry timestamp, e.g. 2026-07-10T12:00:00Z")
    ami.add_argument("--session-id", dest="session_id", default=None, metavar="ID",
                     help="scope: exact session identifier")
    ami.add_argument("--task-class", dest="task_class", default=None, metavar="CLASS",
                     help="scope: comma-separated allowed task classes")
    ami.add_argument("--dispatch-id-glob", dest="dispatch_id_glob", default=None, metavar="GLOB",
                     help="scope: shell glob matching dispatch IDs")
    ami.add_argument("--project-dir", default=".", metavar="DIR",
                     help="repository root (default: current directory)")

    amr = am_subs.add_parser("revoke", help="revoke a previously issued mandate")
    amr.add_argument("--key", required=True, metavar="KEY_PATH",
                     help="SSH private key for signing the revocation")
    amr.add_argument("--signer", default="vnx@local", metavar="IDENTITY",
                     help="signer identity (must match an allowed_signers entry)")
    amr.add_argument("--mandate-id", dest="mandate_id", required=True, metavar="ID",
                     help="mandate ID to revoke")
    amr.add_argument("--project-dir", default=".", metavar="DIR",
                     help="repository root (default: current directory)")


def _register_gate_check_subparser(subparsers: argparse.Action) -> None:
    """`vnx gate-check` — same machinery as the fabric repo's `bin/vnx
    gate-check` (scripts/pre_merge_gate.py), exposed on the pip CLI so the
    documented invocation works in consumer repos too (OI-1135). Parser
    definition lives in the command module to keep this file thin."""
    from vnx_cli.commands.gate_check import register_gate_check_subparser
    register_gate_check_subparser(subparsers)


def _register_pr_ready_subparser(subparsers: argparse.Action) -> None:
    """`vnx pr-ready` — merge readiness (scripts/pr_ready.py), exposed on the
    pip CLI so a consumer repo without `bin/` gets the same command."""
    from vnx_cli.commands.pr_ready import register_pr_ready_subparser
    register_pr_ready_subparser(subparsers)


def _register_review_subparser(subparsers: argparse.Action) -> None:
    """`vnx review rounds open --pr N --reason` — the round ledger (scripts/review_rounds_cli.py, R1)."""
    from vnx_cli.commands.review import register_review_subparser
    register_review_subparser(subparsers)


def _register_worktree_release_subparser(subparsers: argparse.Action) -> None:
    """`vnx worktree-release` — same engine as the fabric repo's `bin/vnx
    worktree-release` (scripts/lib/worktree_release.py), exposed on the pip
    CLI so consumer repos without `bin/vnx` (Mission Control, SEOcrawler_v2,
    sales-copilot) can release locked worktrees too (OI-1389). Parser
    definition lives in the command module to keep this file thin."""
    from vnx_cli.commands.worktree import register_worktree_release_subparser
    register_worktree_release_subparser(subparsers)


def _register_providers_subparser(subparsers: argparse.Action) -> None:
    """`vnx providers` — the operator's provider switch (scripts/providers_cli.py), the same
    module the fabric's `bin/vnx providers` runs. Parser lives in the command module."""
    from vnx_cli.commands.providers import register_providers_subparser
    register_providers_subparser(subparsers)


def _register_msg_subparser(subparsers: argparse.Action) -> None:
    """`vnx msg` — agent messages (scripts/msg_cli.py), the same script the fabric's
    `bin/vnx msg` runs. Parser lives in the command module."""
    from vnx_cli.commands.msg import register_msg_subparser
    register_msg_subparser(subparsers)
    from vnx_cli.commands.change import register_change_subparser
    register_change_subparser(subparsers)
    from vnx_cli.commands.recall import register_recall_subparser
    register_recall_subparser(subparsers)
    from vnx_cli.commands.state import register_state_subparser
    register_state_subparser(subparsers)


def _register_agents_subparser(subparsers: argparse.Action) -> None:
    """`vnx agents` — the overview of agents (scripts/agents_cli.py). Parser lives in the command module."""
    from vnx_cli.commands.agents import register_agents_subparser
    register_agents_subparser(subparsers)


def _register_action_subparser(subparsers: argparse.Action) -> None:
    from vnx_cli.commands.action import register_action_subparser
    register_action_subparser(subparsers)


def _register_receipt_subparser(subparsers: argparse.Action) -> None:
    """`vnx receipt show` — the receipts of one dispatch, read through scripts/receipt_query.py."""
    from vnx_cli.commands.receipt import register_receipt_subparser
    register_receipt_subparser(subparsers)


def _register_setup_subparser(subparsers: argparse.Action) -> None:
    from vnx_cli.commands.setup_cmd import register_setup_subparser
    register_setup_subparser(subparsers)


def _register_launcher_subparser(subparsers: argparse.Action) -> None:
    from vnx_cli.commands.launcher import register_launcher_subparser
    register_launcher_subparser(subparsers)


def _register_costs_subparser(subparsers: argparse.Action) -> None:
    """`vnx costs replay` — the cost ledger's spool replay (scripts/cost_ledger_replay.py), the same
    script the fabric's `bin/vnx costs replay` runs. Parser lives in the command module."""
    from vnx_cli.commands.costs import register_costs_subparser
    register_costs_subparser(subparsers)


def _dispatch_command(args: argparse.Namespace, parser: argparse.ArgumentParser) -> None:
    if args.command == "init":
        from vnx_cli.commands.init_cmd import vnx_init
        sys.exit(vnx_init(args))

    elif args.command == "doctor":
        from vnx_cli.commands.doctor import vnx_doctor
        sys.exit(vnx_doctor(args))

    elif args.command == "fabric-audit":
        from vnx_cli.commands.fabric_audit import vnx_fabric_audit
        sys.exit(vnx_fabric_audit(args))

    elif args.command == "status":
        from vnx_cli.commands.status import vnx_status
        sys.exit(vnx_status(args))

    elif args.command == "subsystems":
        from vnx_cli.commands.subsystems import vnx_subsystems
        sys.exit(vnx_subsystems(args))

    elif args.command == "dispatch-agent":
        from vnx_cli.commands.dispatch_agent import vnx_dispatch_agent
        sys.exit(vnx_dispatch_agent(args))

    elif args.command == "pool":
        from vnx_cli.commands.pool import main as pool_main
        sys.exit(pool_main(argv=getattr(args, "pool_args", None) or None))

    elif args.command == "role":
        from vnx_cli.commands.role import vnx_role
        sys.exit(vnx_role(args))

    elif args.command == "guard":
        from vnx_cli.commands.guard import vnx_guard
        sys.exit(vnx_guard(args))

    elif args.command == "version":
        from vnx_cli.commands.version import vnx_version
        sys.exit(vnx_version(args))

    elif args.command == "update":
        from vnx_cli.commands.update import vnx_update
        sys.exit(vnx_update(args))

    elif args.command == "release":
        from vnx_cli.commands.release import vnx_release
        sys.exit(vnx_release(args))

    elif args.command == "track":
        from vnx_cli.commands.track import vnx_track
        sys.exit(vnx_track(args))

    elif args.command == "handoff":
        from vnx_cli.commands.handoff import vnx_handoff
        sys.exit(vnx_handoff(args))

    elif args.command == "learning":
        from vnx_cli.commands.learning import vnx_learning
        sys.exit(vnx_learning(args))

    elif args.command == "dream":
        from vnx_cli.commands.dream import vnx_dream
        sys.exit(vnx_dream(args))

    elif args.command == "migrate":
        from vnx_cli.commands.migrate import vnx_migrate
        sys.exit(vnx_migrate(args))

    elif args.command == "attest":
        from vnx_cli.commands.attest import vnx_attest
        sys.exit(vnx_attest(args))

    elif args.command in ("horizon", "objective", "deliverable"):
        from vnx_cli.commands import horizon as horizon_commands
        sys.exit(getattr(horizon_commands, f"vnx_{args.command}")(args))

    elif args.command == "gate-check":
        from vnx_cli.commands.gate_check import vnx_gate_check
        sys.exit(vnx_gate_check(args))
    elif args.command == "pr-ready":
        from vnx_cli.commands.pr_ready import vnx_pr_ready
        sys.exit(vnx_pr_ready(args))

    elif args.command == "worktree-release":
        from vnx_cli.commands.worktree import vnx_worktree_release
        sys.exit(vnx_worktree_release(args))

    else:
        parser.print_help()
        sys.exit(0)


def _recorded(main):
    """CLI ledger B4b (ADR-075 decision 7): ``main`` keeps its body; a finally records the call (see bin/vnx)."""
    @functools.wraps(main)
    def recorded() -> None:
        started, exit_code = time.monotonic(), 1
        try:
            exit_code = main() or 0
        except SystemExit as exc:
            exit_code = exc.code if isinstance(exc.code, int) else int(exc.code is not None)
            raise
        finally:
            try:
                recorder = Path(__file__).resolve().parents[1] / "scripts" / "lib" / "cli_invocations.py"
                if os.environ.get("VNX_CLI_RECORDED") != str(os.getppid()) and recorder.is_file():
                    tty, ms = "1" if sys.stdin and sys.stdin.isatty() else "0", int((time.monotonic() - started) * 1000)
                    subprocess.Popen([sys.executable, str(recorder), "record", str(exit_code), str(ms), tty, "--",
                                      *sys.argv[1:]], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                     stderr=subprocess.DEVNULL, start_new_session=True, close_fds=True)
            except Exception as exc:  # decision 7, recording never changes the command; the failure goes to B4b
                try:
                    runpy.run_path(str(recorder))["note_failure"]("launch", exc)
                except Exception:  # vnx-silent-except: a broken recorder never reaches the command
                    pass
    return recorded


@_recorded
def main() -> None:
    # FIRST: honor a project's .vnx-version pin by re-exec'ing the pinned
    # central install (vnx_cli + engine stay version-consistent). No-op for
    # dev checkouts, matching pins, and any ambiguity (fail-open).
    from vnx_cli._reexec import maybe_reexec_pinned

    maybe_reexec_pinned()

    parser = _SuggestionArgumentParser(
        prog="vnx",
        description="VNX — governance-first multi-agent orchestration for AI CLI workers",
    )
    parser.add_argument(
        "--version", action="version", version=f"vnx {__version__}"
    )

    subparsers = parser.add_subparsers(dest="command", metavar="COMMAND")

    _register_doctor_subparser(subparsers)
    _register_fabric_audit_subparser(subparsers)
    _register_version_subparser(subparsers)
    _register_status_subparser(subparsers)
    _register_subsystems_subparser(subparsers)
    _register_init_subparser(subparsers)
    _register_pool_subparser(subparsers)
    _register_role_subparser(subparsers)
    _register_guard_subparser(subparsers)
    _register_update_subparser(subparsers)
    _register_release_subparser(subparsers)
    _register_preflight_subparser(subparsers)
    _register_dispatch_agent_subparser(subparsers)
    _register_track_subparser(subparsers)
    _register_handoff_subparser(subparsers)
    _register_learning_subparser(subparsers)
    _register_dream_subparser(subparsers)
    _register_daily_metrics_subparser(subparsers)
    _register_migrate_subparser(subparsers)
    _register_attest_subparser(subparsers)
    _register_horizon_subparser(subparsers)
    _register_objective_subparser(subparsers)
    _register_deliverable_subparser(subparsers)
    _register_gate_check_subparser(subparsers)
    _register_pr_ready_subparser(subparsers)
    _register_review_subparser(subparsers)
    _register_worktree_release_subparser(subparsers)
    _register_providers_subparser(subparsers)
    _register_costs_subparser(subparsers)
    _register_msg_subparser(subparsers)
    _register_agents_subparser(subparsers)
    _register_action_subparser(subparsers)
    _register_receipt_subparser(subparsers)
    _register_setup_subparser(subparsers)
    _register_launcher_subparser(subparsers)

    args = parser.parse_args()
    # A command module that binds its own handler (set_defaults(func=...), as pool.py does
    # for its verbs) runs it directly instead of growing the elif chain below.
    if getattr(args, "func", None) is not None:
        sys.exit(args.func(args))
    _dispatch_command(args, parser)


if __name__ == "__main__":
    main()
