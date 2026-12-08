#!/usr/bin/env python3
"""vnx attest {write,verify} — in-repo attestation record (D2)."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path

from vnx_cli import _engine


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _git_add(path: Path, repo_root: Path) -> None:
    subprocess.run(
        ["git", "add", str(path.relative_to(repo_root))],
        cwd=str(repo_root), check=True, capture_output=True,
    )


def _try_signed_commit(msg: str, repo_root: Path, key_path: Path) -> bool:
    """Attempt `git commit -S` with the SSH key; return True on success."""
    result = subprocess.run(
        [
            "git",
            "-c", "gpg.format=ssh",
            "-c", f"gpg.ssh.signingKey={key_path}",
            "commit", "-S", "-m", msg,
        ],
        cwd=str(repo_root), capture_output=True, text=True,
    )
    return result.returncode == 0


def _plain_commit(msg: str, repo_root: Path) -> bool:
    result = subprocess.run(
        ["git", "commit", "-m", msg],
        cwd=str(repo_root), capture_output=True, text=True,
    )
    if result.returncode != 0:
        print(result.stderr, file=sys.stderr)
    return result.returncode == 0


def vnx_attest_write(args) -> int:
    """Write an in-repo attest record for the current branch."""
    repo_root = Path(getattr(args, "project_dir", ".")).resolve()
    key_path_str = getattr(args, "key", None)
    key_path = Path(key_path_str) if key_path_str else None

    dispatch_id = args.dispatch_id
    deliverable_id = args.deliverable
    track_id = args.track
    plan_gate_ref = getattr(args, "gate_ref", "no-gate-ref")
    signer_identity = getattr(args, "signer", "vnx@local")
    base_ref = getattr(args, "base_ref", "origin/main")
    no_commit = getattr(args, "no_commit", False)

    _engine.ensure_engine_on_path()
    import attest_record as _ar

    try:
        rec = _ar.write_attest_record(
            dispatch_id=dispatch_id,
            deliverable_id=deliverable_id,
            track_id=track_id,
            plan_gate_ref=plan_gate_ref,
            signer_identity=signer_identity,
            timestamp=_utc_now(),
            key_path=key_path,
            repo_root=repo_root,
            base_ref=base_ref,
        )
    except RuntimeError as e:
        print(f"attest write failed: {e}", file=sys.stderr)
        return 1

    signed_str = (
        "yes (detached SSH signature)" if rec.manifest.get("signature")
        else "no (unsigned — advisory phase)"
    )
    print(f"  content-key: {rec.content_key}")
    print(f"  record:      {rec.record_path}")
    print(f"  signed:      {signed_str}")

    if no_commit:
        print("  committed:   skipped (--no-commit)")
        return 0

    try:
        _git_add(rec.record_path, repo_root)
    except subprocess.CalledProcessError as e:
        print(f"  git add failed: {e}", file=sys.stderr)
        return 1

    commit_msg = f"chore(gov): attest record [{dispatch_id}]"
    git_signed = False
    if key_path and key_path.exists():
        git_signed = _try_signed_commit(commit_msg, repo_root, key_path)

    if not git_signed:
        ok = _plain_commit(commit_msg, repo_root)
        if not ok:
            print("  Warning: git commit failed — record staged but not committed.", file=sys.stderr)
            return 1

    print(f"  committed:   {'SSH-signed' if git_signed else 'unsigned'}")
    return 0


def vnx_attest_verify(args) -> int:
    """Verify the attest record for the current branch."""
    repo_root = Path(getattr(args, "project_dir", ".")).resolve()
    allowed_signers_str = getattr(args, "allowed_signers", None)
    base_ref = getattr(args, "base_ref", "origin/main")

    _engine.ensure_engine_on_path()
    import attest_record as _ar

    is_override = bool(allowed_signers_str)
    tmp_path = None

    if is_override:
        # Opt-in explicit override — warn: caller must ensure the path is protected
        print(
            f"  [warn] --allowed-signers override: {allowed_signers_str!r} "
            "(skipping base-branch resolution; ensure this path is CODEOWNERS-protected)",
            file=sys.stderr,
        )
    else:
        # Default: read from base branch — NEVER from the PR working tree.
        # A PR can write .vnx-attest/allowed_signers, so trusting the working-tree
        # copy allows a rogue key to self-verify.
        content = _ar.read_allowed_signers_from_base(repo_root, base_ref)
        if content is not None:
            fd, tmp_path = tempfile.mkstemp(suffix=".allowed_signers")
            try:
                os.write(fd, content)
            finally:
                os.close(fd)
            allowed_signers_str = tmp_path
        else:
            print(
                f"Error: allowed_signers not found in base branch {base_ref!r}. "
                "Add .vnx-attest/allowed_signers at base branch, or pass --allowed-signers.",
                file=sys.stderr,
            )
            return 1

    try:
        ok, reason = _ar.verify_attest_record(
            allowed_signers=allowed_signers_str,
            repo_root=repo_root,
            base_ref=base_ref,
        )
    finally:
        if tmp_path:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass

    if ok:
        print(f"  PASS: {reason}")
        return 0
    else:
        print(f"  FAIL: {reason}", file=sys.stderr)
        return 1


def vnx_attest(args) -> int:
    subcommand = getattr(args, "attest_subcommand", None)
    if subcommand == "write":
        return vnx_attest_write(args)
    elif subcommand == "verify":
        return vnx_attest_verify(args)
    elif subcommand == "verify-pr":
        return vnx_attest_verify_pr(args)
    elif subcommand == "override":
        return vnx_attest_override(args)
    elif subcommand == "mandate":
        return vnx_attest_mandate(args)
    else:
        print("  Usage: vnx attest {write,verify,verify-pr,override,mandate}", file=sys.stderr)
        return 1


def vnx_attest_verify_pr(args) -> int:
    """Verify attestation for a PR — used by the D3 GitHub Action gate."""
    repo_root = Path(getattr(args, "project_dir", ".")).resolve()
    base_ref = getattr(args, "base_ref", "origin/main")
    head_ref = getattr(args, "head_ref", "HEAD")
    allowed_signers_override = getattr(args, "allowed_signers", None)
    verbose = getattr(args, "verbose", False)

    _engine.ensure_engine_on_path()
    import verify_pr as _vpr

    exit_code, message = _vpr.verify_pr(
        repo_root=repo_root,
        base_ref=base_ref,
        head_ref=head_ref,
        allowed_signers_override=allowed_signers_override or None,
        verbose=verbose,
    )

    if exit_code == 0:
        print(f"  {message}")
    elif exit_code == 2:
        print(f"  {message}", file=sys.stderr)
    else:
        print(f"  {message}", file=sys.stderr)

    return exit_code

def vnx_attest_override(args) -> int:
    """Record a signed, budgeted gate override for the current branch (D4).

    Writes:
      .vnx-attest/override-<content-key>.json  — signed override record
      .vnx-attest/override-trail.ndjson         — append-only audit trail

    The override is diff-bound (content-keyed) and signer-pinned to
    base-branch allowed_signers.  Budget is enforced per rolling 30-day window
    via the append-only trail.
    """
    repo_root = Path(getattr(args, "project_dir", ".")).resolve()
    key_path_str = getattr(args, "key", None)
    if not key_path_str:
        print("  Error: --key is required for override", file=sys.stderr)
        return 1
    key_path = Path(key_path_str)
    if not key_path.exists():
        print(f"  Error: key not found: {key_path}", file=sys.stderr)
        return 1

    reason = getattr(args, "reason", "")
    if not reason or not reason.strip():
        print("  Error: --reason is required and must be non-empty", file=sys.stderr)
        return 1

    dispatch_id = getattr(args, "dispatch_id", "override")
    signer_identity = getattr(args, "signer", "vnx@local")
    base_ref = getattr(args, "base_ref", "origin/main")
    head_ref = getattr(args, "head_ref", "HEAD")
    no_commit = getattr(args, "no_commit", False)

    _engine.ensure_engine_on_path()
    import attest_override as _ao
    import attest_record as _ar
    import content_key as _ck

    # Resolve allowed_signers from the BASE branch (never the PR working tree) so
    # the budget count verifies each trail entry's signature against a protected
    # key set — a rogue key added in the PR cannot self-authorize or deflate the
    # budget. An explicit --allowed-signers is an opt-in, CODEOWNERS-trust override.
    allowed_signers_str = getattr(args, "allowed_signers", None)
    _as_tmp = None
    if not allowed_signers_str:
        content = _ar.read_allowed_signers_from_base(repo_root, base_ref)
        if content is None:
            print(
                f"  REFUSED: allowed_signers not found in base branch {base_ref!r}. "
                "Add .vnx-attest/allowed_signers at base, or pass --allowed-signers.",
                file=sys.stderr,
            )
            return 1
        fd, _as_tmp = tempfile.mkstemp(suffix=".allowed_signers")
        try:
            os.write(fd, content)
        finally:
            os.close(fd)
        allowed_signers_str = _as_tmp

    try:
        # Compute content-key for this branch
        try:
            ck = _ck.compute_diff_hash(
                repo_root=repo_root, base_ref=base_ref, head_ref=head_ref
            )
        except RuntimeError as e:
            print(f"  Error computing content-key: {e}", file=sys.stderr)
            return 1

        # Budget check BEFORE accepting — derived from the append-only trail with
        # chain-integrity + signature verification (a forged entry cannot count).
        budget = _ao.get_override_budget()
        trail_path = repo_root / _ao.ATTEST_DIR / _ao.OVERRIDE_TRAIL_FILE
        try:
            used = _ao.count_overrides_in_window(
                trail_path, allowed_signers=allowed_signers_str
            )
        except ValueError as e:
            print(f"  REFUSED: {e}", file=sys.stderr)
            return 1
        if used >= budget:
            print(
                f"  REFUSED: override budget exhausted "
                f"({used}/{budget} used in last {_ao.OVERRIDE_WINDOW_DAYS} days). "
                "Wait for the oldest override to leave the window.",
                file=sys.stderr,
            )
            return 1

        # Write override record + trail entry (write_override_record re-checks the
        # budget itself as defense in depth).
        try:
            rec = _ao.write_override_record(
                content_key=ck,
                reason=reason,
                dispatch_id=dispatch_id,
                signer_identity=signer_identity,
                timestamp=_utc_now(),
                key_path=key_path,
                repo_root=repo_root,
                allowed_signers=allowed_signers_str,
            )
        except (ValueError, RuntimeError) as e:
            print(f"  override write failed: {e}", file=sys.stderr)
            return 1
    finally:
        if _as_tmp:
            try:
                os.unlink(_as_tmp)
            except OSError:
                pass

    remaining_after = budget - (used + 1)
    print(f"  content-key:   {rec.content_key[:12]}\u2026")
    print(f"  record:        {rec.record_path}")
    print(f"  trail:         {rec.trail_path}")
    print(f"  reason:        {rec.manifest['reason']!r}")
    print(
        f"  budget:        {used + 1}/{budget} used in last {_ao.OVERRIDE_WINDOW_DAYS} days "
        f"({remaining_after} remaining)"
    )
    print(f"  ** OVERRIDE RECORDED — this deviation is permanent in the audit trail **")

    if no_commit:
        print("  committed:     skipped (--no-commit)")
        return 0

    try:
        _git_add(rec.record_path, repo_root)
        _git_add(rec.trail_path, repo_root)
    except subprocess.CalledProcessError as e:
        print(f"  git add failed: {e}", file=sys.stderr)
        return 1

    reason_short = reason.strip()[:60]
    commit_msg = f"chore(gov): attest override [{dispatch_id}] — {reason_short}"
    git_signed = False
    if key_path.exists():
        git_signed = _try_signed_commit(commit_msg, repo_root, key_path)

    if not git_signed:
        ok = _plain_commit(commit_msg, repo_root)
        if not ok:
            print(
                "  Warning: git commit failed — records staged but not committed.",
                file=sys.stderr,
            )
            return 1

    print(f"  committed:     {'SSH-signed' if git_signed else 'unsigned'}")
    return 0


# ---------------------------------------------------------------------------
# Signed delegation mandate (vnx attest mandate issue|revoke)
# ---------------------------------------------------------------------------

def vnx_attest_mandate(args) -> int:
    """Dispatch ``vnx attest mandate {issue,revoke}``."""
    subcommand = getattr(args, "mandate_subcommand", None)
    if subcommand == "issue":
        return vnx_attest_mandate_issue(args)
    if subcommand == "revoke":
        return vnx_attest_mandate_revoke(args)
    print("  Usage: vnx attest mandate {issue,revoke}", file=sys.stderr)
    return 1


def vnx_attest_mandate_issue(args) -> int:
    """Issue a signed delegation mandate and append it to the ledger."""
    repo_root = Path(getattr(args, "project_dir", ".")).resolve()
    key_path_str = getattr(args, "key", None)
    if not key_path_str:
        print("  Error: --key is required to sign a mandate", file=sys.stderr)
        return 1
    key_path = Path(key_path_str)
    if not key_path.exists():
        print(f"  Error: key not found: {key_path}", file=sys.stderr)
        return 1

    signer_identity = getattr(args, "signer", "vnx@local")
    mandate_id = getattr(args, "mandate_id", None) or f"mandate-{uuid.uuid4().hex[:12]}"
    project_id = getattr(args, "project_id", None) or os.environ.get("VNX_PROJECT_ID")
    if not project_id:
        print(
            "  Error: --project-id (or VNX_PROJECT_ID) is required: a mandate binds one project",
            file=sys.stderr,
        )
        return 1
    expires_at = getattr(args, "expires_at", None)
    if not expires_at:
        print("  Error: --expires-at is required (mandates MUST expire)", file=sys.stderr)
        return 1

    scope: dict[str, object] = {}
    if getattr(args, "session_id", None):
        scope["session_id"] = args.session_id
    if getattr(args, "task_class", None):
        scope["allowed_task_classes"] = [tc.strip() for tc in args.task_class.split(",") if tc.strip()]
    if getattr(args, "dispatch_id_glob", None):
        scope["dispatch_id_glob"] = args.dispatch_id_glob
    if not scope:
        print(
            "  Error: at least one scope constraint is required "
            "(--session-id, --task-class, or --dispatch-id-glob)",
            file=sys.stderr,
        )
        return 1

    _engine.ensure_engine_on_path()
    import delegation_mandate as _dm

    manifest = _dm.mandate_manifest(
        mandate_id=mandate_id,
        project_id=project_id,
        scope=scope,
        issued_at=_utc_now(),
        expires_at=expires_at,
        signer_identity=signer_identity,
    )
    try:
        rec = _dm.emit_mandate(manifest, key_path, repo_root=repo_root)
    except RuntimeError as e:
        print(f"  mandate issue failed: {e}", file=sys.stderr)
        return 1

    print(f"  mandate-id:  {rec.mandate_id}")
    print(f"  project:     {rec.project_id}")
    print(f"  scope:       {rec.scope}")
    print(f"  expires:     {rec.expires_at}")
    print(f"  ledger:      {rec.ledger_path}")
    print(f"  ** MANDATE ISSUED — append-only ledger updated **")
    return 0


def vnx_attest_mandate_revoke(args) -> int:
    """Sign and append a revocation record for a mandate."""
    repo_root = Path(getattr(args, "project_dir", ".")).resolve()
    key_path_str = getattr(args, "key", None)
    if not key_path_str:
        print("  Error: --key is required to sign a revocation", file=sys.stderr)
        return 1
    key_path = Path(key_path_str)
    if not key_path.exists():
        print(f"  Error: key not found: {key_path}", file=sys.stderr)
        return 1

    mandate_id = getattr(args, "mandate_id", None)
    if not mandate_id:
        print("  Error: --mandate-id is required", file=sys.stderr)
        return 1

    signer_identity = getattr(args, "signer", "vnx@local")

    _engine.ensure_engine_on_path()
    import delegation_mandate as _dm

    try:
        signed = _dm.emit_mandate_revocation(
            mandate_id=mandate_id,
            signer_identity=signer_identity,
            timestamp=_utc_now(),
            key_path=key_path,
            repo_root=repo_root,
        )
    except RuntimeError as e:
        print(f"  mandate revoke failed: {e}", file=sys.stderr)
        return 1

    print(f"  mandate-id:  {mandate_id}")
    print(f"  revoked-at:  {signed['revoked_at']}")
    print(f"  ** MANDATE REVOKED — append-only ledger updated **")
    return 0
