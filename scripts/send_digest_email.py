#!/usr/bin/env python3
"""
VNX Nightly Digest — Email Sender.

Reads t0_session_brief.json and pending_edits.json, formats a digest email,
and sends via SMTP (default: Gmail).

Configuration via vnx config (password stays in env/keychain):
  VNX_DIGEST_EMAIL  — recipient email address (required)
  VNX_SMTP_PASS     — SMTP password / Gmail App Password (falls back to the
                      macOS keychain item "vnx-smtp-pass" when unset)
  VNX_SMTP_HOST     — SMTP server (default: smtp.gmail.com)
  SMTP uses port 587 and the recipient as username.

Usage:
  python3 scripts/send_digest_email.py           # send digest
  python3 scripts/send_digest_email.py --dry-run  # print without sending
"""

import json
import os
import smtplib
import sqlite3
import subprocess
import sys
from datetime import datetime, timezone
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path

_UTC = timezone.utc

SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR / "lib"))
try:
    from vnx_paths import ensure_env
except Exception as exc:
    raise SystemExit(f"Failed to load vnx_paths: {exc}")

from digest_text import smart_truncate, decision_grade
from permission_chain import digest_section as _permission_section
from vnx_paths import project_id_from_state_dir

PATHS = ensure_env()
STATE_DIR = Path(PATHS["VNX_STATE_DIR"])
BRIEF_PATH = STATE_DIR / "t0_session_brief.json"
PENDING_PATH = STATE_DIR / "pending_edits.json"
LOG_PATH = STATE_DIR / "conversation_analyzer.log"
DB_PATH = STATE_DIR / "quality_intelligence.db"
# The nightly runner names the failed step from the exit status.
EXIT_BY_STEP = {"": 0, "settings": 2, "connect": 3, "login": 4, "send": 5}


def _load_json(path: Path) -> dict:
    """Load JSON file, return empty dict on failure."""
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {}


def _format_model_performance(perf: dict) -> str:
    """Format model_performance into readable text."""
    if not perf:
        return "Geen model data beschikbaar.\n"

    lines = []
    for model, data in sorted(perf.items()):
        sessions = data.get("sessions_7d", 0)
        avg_tok = data.get("avg_tokens_per_session", 0)
        avg_k = round(avg_tok / 1000) if avg_tok else 0
        err_rate = data.get("error_recovery_rate", 0)
        cache = data.get("cache_hit_ratio", 0)
        dur = data.get("avg_duration_minutes", 0)

        activities = data.get("primary_activities", {})
        top_activities = sorted(activities.items(), key=lambda x: x[1], reverse=True)[:3]
        act_str = ", ".join(f"{a} ({c})" for a, c in top_activities) if top_activities else "-"

        lines.append(
            f"  {model}: {sessions} sessies | {avg_k}K tok/sess | "
            f"err={err_rate:.0%} | cache={cache:.0%} | {dur:.0f}min\n"
            f"    Top activiteiten: {act_str}"
        )

    return "\n".join(lines) + "\n"


def _format_routing_hints(hints: list) -> str:
    """Format routing hints into readable text."""
    if not hints:
        return "Geen routing hints (onvoldoende data).\n"

    lines = []
    for h in hints:
        task = h.get("task_type", "?")
        model = h.get("recommended_model", "?")
        conf = h.get("confidence", 0)
        evidence = h.get("evidence", "")
        lines.append(f"  {task} → {model} (confidence: {conf:.0%})\n    {evidence}")

    return "\n".join(lines) + "\n"


def _format_concerns(concerns: list) -> str:
    """Format active concerns into readable text."""
    if not concerns:
        return "Geen actieve waarschuwingen.\n"

    lines = []
    for c in concerns:
        model = c.get("model", "?")
        concern = c.get("concern", "")
        rec = c.get("recommendation", "")
        lines.append(f"  ⚠ {model}: {concern}\n    → {rec}")

    return "\n".join(lines) + "\n"


def _format_pending_edits(edits_data: dict) -> str:
    """Format pending edits into readable text."""
    edits = edits_data.get("edits", [])
    pending = [e for e in edits if e.get("status") == "pending"]

    if not pending:
        return "Geen pending suggesties.\n"

    # Decision-grade: dedup near-identical suggestions and drop raw internal dumps.
    pending = decision_grade(pending)
    if not pending:
        return "Geen pending suggesties.\n"

    cat_labels = {
        "memory": "MEMORY",
        "rule": "RULE",
        "claude_md": "CLAUDE.MD",
        "skill": "SKILL",
        "hook": "HOOK",
    }

    lines = [f"{len(pending)} pending suggesties:\n"]
    for edit in pending:
        eid = edit.get("id", "?")
        cat = cat_labels.get(edit.get("category", ""), edit.get("category", "").upper())
        target = Path(edit.get("target", "")).name
        content = smart_truncate(edit.get("content", "").split("\n")[0], 80)
        confidence = edit.get("confidence", 0)
        evidence = edit.get("evidence", "")
        action = edit.get("action", "append")
        action_label = "Toevoegen" if action in ("append", "append_section") else "Wijzigen"

        lines.append(
            f"  #{eid} [{cat}] {target}\n"
            f"    {action_label}: {content}\n"
            f"    Confidence: {confidence:.2f} | Bewijs: {evidence}"
        )

    lines.append(
        "\nReview: vnx suggest review\n"
        "Accept: vnx suggest accept <ids>\n"
        "Reject: vnx suggest reject <ids>\n"
        "Accept: vnx suggest accept <ids> (stages a dispatch the T0 fires)"
    )

    return "\n".join(lines) + "\n"


def _get_log_tail(max_lines: int = 15) -> str:
    """Get last N lines of the analyzer log."""
    if not LOG_PATH.exists():
        return "Geen analyzer log beschikbaar.\n"
    try:
        lines = LOG_PATH.read_text(encoding="utf-8").strip().splitlines()
        tail = lines[-max_lines:] if len(lines) > max_lines else lines
        return "\n".join(f"  {line}" for line in tail) + "\n"
    except OSError:
        return "Log niet leesbaar.\n"


def _waiting_section() -> list[str]:
    """The lines on sessions that keep waiting; a count that fails says so."""
    from conversation_analyzer.runner import _get_claude_projects_dir
    from conversation_analyzer.waiting import count_waiting_too_long, waiting_lines
    from project_scope import resolve_stamp_project_id
    try:
        conn = sqlite3.connect(f"{DB_PATH.as_uri()}?mode=ro", uri=True)
        try:
            counts = count_waiting_too_long(
                conn, resolve_stamp_project_id(db_path=str(DB_PATH)), _get_claude_projects_dir())
        finally:
            conn.close()
    except (sqlite3.Error, OSError, RuntimeError) as exc:
        return [f"- **Sessions waiting too long**: not counted ({type(exc).__name__})", ""]
    lines = waiting_lines(counts)
    return [*lines, ""] if lines else []


def build_digest() -> tuple[str, str]:
    """Build the digest email subject and body.

    Returns:
        (subject, body) tuple.
    """
    now = datetime.now(tz=_UTC)
    date_str = now.strftime("%Y-%m-%d")

    brief = _load_json(BRIEF_PATH)
    edits_data = _load_json(PENDING_PATH)

    model_perf = brief.get("model_performance", {})
    hints = brief.get("model_routing_hints", [])
    concerns = brief.get("active_concerns", [])
    volume = brief.get("session_volume", {})
    total_sessions = volume.get("total_7d", 0)
    lookback = brief.get("lookback_days", 7)

    pending_count = len([e for e in edits_data.get("edits", []) if e.get("status") == "pending"])

    # Subject
    model_count = len(model_perf)
    concern_icon = " ⚠" if concerns else ""
    subject = (
        f"VNX Digest {date_str} — "
        f"{total_sessions} sessies, {model_count} models, "
        f"{pending_count} suggesties{concern_icon}"
    )

    # Body
    sections = [
        *_waiting_section(),
        f"VNX Nightly Digest — {date_str}",
        f"{'=' * 50}",
        "",
        f"Periode: afgelopen {lookback} dagen | {total_sessions} sessies geanalyseerd",
        "",
        "─── Model Performance ───",
        "",
        _format_model_performance(model_perf),
        "─── Routing Hints ───",
        "",
        _format_routing_hints(hints),
        "─── Waarschuwingen ───",
        "",
        _format_concerns(concerns),
        "─── Voorgestelde Wijzigingen ───",
        "",
        _format_pending_edits(edits_data),
        _permission_section(STATE_DIR, project_id_from_state_dir(STATE_DIR) or None),
        "─── Analyzer Log (laatste regels) ───",
        "",
        _get_log_tail(),
        "─────────────────────────────",
        f"Gegenereerd: {now.isoformat().replace('+00:00', 'Z')}",
        "VNX Orchestration System",
    ]

    body = "\n".join(sections)
    return subject, body


def _read_smtp_pass_from_keychain() -> str:
    """Read the SMTP password from the macOS keychain item "vnx-smtp-pass".

    Never raises: returns "" when `security` is unavailable, the item is
    missing, or the host isn't macOS.
    """
    try:
        result = subprocess.run(
            [
                "security",
                "find-generic-password",
                "-s",
                "vnx-smtp-pass",
                "-a",
                os.environ.get("USER", ""),
                "-w",
            ],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    if result.returncode != 0:
        return ""
    return result.stdout.strip()


def _record_mail(step: str = "", error: str = "") -> str:
    """Write the ``digest_email`` beacon and give back the failed step ("" for none)."""
    from health_beacon import HealthBeacon
    try:
        HealthBeacon(Path(PATHS["VNX_DATA_DIR"]), "digest_email", expected_interval_seconds=86400).heartbeat_strict(
            status="fail" if step else "ok", details={"step": step, "error": error} if step else {})
    except OSError as exc:
        print(f"WARNING: digest_email beacon not written ({type(exc).__name__})", file=sys.stderr)
    return step


def send_email(subject: str, body: str, dry_run: bool = False) -> bool:
    """True when the digest went out (or the dry run printed it)."""
    return not deliver(subject, body, dry_run=dry_run)


def deliver(subject: str, body: str, dry_run: bool = False) -> str:
    """Send the digest email via SMTP.

    Returns:
        "" on success, else the step that failed (a key of EXIT_BY_STEP).
    """
    import config_runtime
    recipient = config_runtime.get("VNX_DIGEST_EMAIL")
    smtp_pass = os.environ.get("VNX_SMTP_PASS", "") or _read_smtp_pass_from_keychain()
    smtp_user = recipient
    smtp_host = config_runtime.get("VNX_SMTP_HOST")
    smtp_port = 587

    if not recipient:
        print("ERROR: VNX_DIGEST_EMAIL not set", file=sys.stderr)
        return "settings" if dry_run else _record_mail("settings", "recipient_missing")
    if not smtp_pass and not dry_run:
        print("ERROR: VNX_SMTP_PASS not set", file=sys.stderr)
        return _record_mail("settings", "password_missing")

    if dry_run:
        print(f"=== DRY RUN ===")
        print(f"To: {recipient}")
        print(f"From: {smtp_user}")
        print(f"Subject: {subject}")
        print(f"Host: {smtp_host}:{smtp_port}")
        print(f"{'=' * 50}")
        print(body)
        return ""

    msg = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"] = f"VNX Orchestration <{smtp_user}>"
    msg["To"] = recipient

    # Plain text version
    msg.attach(MIMEText(body, "plain", "utf-8"))

    # HTML version (monospace for alignment)
    html_body = (
        "<html><body>"
        '<pre style="font-family: Menlo, Monaco, monospace; font-size: 13px; '
        'line-height: 1.5; color: #333; background: #f8f9fa; padding: 20px; '
        'border-radius: 8px;">'
        f"{body}"
        "</pre></body></html>"
    )
    msg.attach(MIMEText(html_body, "html", "utf-8"))

    step = "connect"
    try:
        with smtplib.SMTP(smtp_host, smtp_port, timeout=30) as server:
            server.ehlo()
            server.starttls()
            server.ehlo()
            step = "login"
            server.login(smtp_user, smtp_pass)
            step = "send"
            server.send_message(msg)
            step = ""
    except Exception as exc:
        # An error on QUIT after the mail went out leaves step empty. Only the type is
        # named: the text can hold the address or the answer of the server.
        if step:
            kind = type(exc).__name__
            hint = (" Check VNX_SMTP_PASS (Gmail requires App Password)."
                    if isinstance(exc, smtplib.SMTPAuthenticationError) else "")
            print(f"ERROR: digest email failed at {step} ({kind}).{hint}", file=sys.stderr)
            return _record_mail(step, kind)
    print("Digest sent")
    return _record_mail()


def main():
    dry_run = "--dry-run" in sys.argv

    try:
        subject, body = build_digest()
    except Exception as exc:
        # No mail goes out, so last night's `ok` may not stay.
        if not dry_run:
            _record_mail("build", type(exc).__name__)
        raise
    return EXIT_BY_STEP[deliver(subject, body, dry_run=dry_run)]


if __name__ == "__main__":
    sys.exit(main())
