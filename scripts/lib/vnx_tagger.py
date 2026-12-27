"""Model-agnostic LLM tagger over the VNX closed tag vocabulary (build-step 3b).

Layers an optional LLM tagging pass on top of the deterministic
vnx_tag_vocabulary.derive_tags() floor. The model is selected via env
(VNX_TAGGER_PROVIDER, default "deepseek" — the cheap key-auth DeepSeek-Flash
harness lane), so the tagging/review model is swappable without code changes.
Output is validated against the closed vocabulary (snap-to-vocab) so an
off-vocabulary value can never enter the matching layer.

Opt-in via VNX_TAGGER_ENABLED=1 (it makes an LLM call). Fail-silent: any error
returns [], so callers degrade to the deterministic floor and never break.

NOTE: this is a CAPABILITY, intentionally NOT wired into the per-dispatch hot
selection path (that would add LLM latency to every dispatch). It is meant for
persist-time pattern tagging or a scout pre-pass, where one call enriches many
later matches.
"""
from __future__ import annotations

import json
import logging
import threading
from typing import List, Optional

try:
    from vnx_tag_vocabulary import (
        VNX_COMPONENTS,
        VNX_DOMAINS,
        VNX_INTENTS,
        derive_tags,
        validate_tags,
    )
except ImportError:  # pragma: no cover - path fallback
    import sys
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from vnx_tag_vocabulary import (
        VNX_COMPONENTS,
        VNX_DOMAINS,
        VNX_INTENTS,
        derive_tags,
        validate_tags,
    )

logger = logging.getLogger(__name__)

ENV_ENABLED = "VNX_TAGGER_ENABLED"
ENV_PROVIDER = "VNX_TAGGER_PROVIDER"
_DEFAULT_PROVIDER = "deepseek"
_MAX_TAGS = 6
_TAGGABLE_TABLES = frozenset({"success_patterns", "antipatterns"})

# Per-action tagging audit trail (observability). One row per pattern the tagger actually tags, so
# the dashboard can show "what did the tagging agent do, and with which model". ADR-007: composite
# UNIQUE over project_id. Lives in the same quality_intelligence.db the tagger already writes.
_TAGGING_EVENTS_SCHEMA = """
CREATE TABLE IF NOT EXISTS tagging_events (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id    TEXT NOT NULL,
    table_name    TEXT NOT NULL,
    pattern_id    INTEGER NOT NULL,
    pattern_title TEXT,
    tags_json     TEXT NOT NULL,
    provider      TEXT,
    tagged_at     TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    UNIQUE (project_id, table_name, pattern_id, tagged_at)
);
CREATE INDEX IF NOT EXISTS idx_tagging_events_recent ON tagging_events(project_id, tagged_at DESC);
"""


# Calls skipped because the operator switched the tagger's provider family off. A run reads the
# delta (``enrich_pattern_tags``) so the skip is counted where the tagger keeps its stats.
_switch_skips = 0
_content_skips = 0
_switch_skips_lock = threading.Lock()


def switch_skip_count() -> int:
    with _switch_skips_lock:
        return _switch_skips


def _record_switch_skip(exc: Exception) -> None:
    global _switch_skips
    with _switch_skips_lock:
        _switch_skips += 1
    logger.warning("vnx_tagger: LLM tagging skipped, provider switched off: %s", exc)


def content_skip_count() -> int:
    with _switch_skips_lock:
        return _content_skips


def _record_content_skip(refusal: str) -> None:
    global _content_skips
    with _switch_skips_lock:
        _content_skips += 1
    logger.warning("vnx_tagger: LLM tagging skipped: %s", refusal)


def is_enabled() -> bool:
    import config_runtime
    return config_runtime.get_bool(ENV_ENABLED)


def get_tagger_provider_name() -> str:
    import config_runtime
    return (config_runtime.get(ENV_PROVIDER) or _DEFAULT_PROVIDER).strip().lower()


def _build_prompt(text: str, paths: Optional[List[str]]) -> str:
    domains = ", ".join(sorted(VNX_DOMAINS))
    intents = ", ".join(sorted(VNX_INTENTS))
    components = ", ".join(sorted(VNX_COMPONENTS))
    paths_str = ", ".join(paths or []) or "(none)"
    return (
        "You are a strict classifier for the VNX Orchestration codebase. Assign "
        "tags to the work described below, choosing ONLY from the closed vocabulary. "
        "Do not invent tags. Pick the most relevant (at most "
        f"{_MAX_TAGS}).\n\n"
        f"DOMAIN (the subsystem): {domains}\n"
        f"INTENT (what the work is): {intents}\n"
        f"COMPONENT (cross-cutting concern): {components}\n\n"
        f"FILES: {paths_str}\n"
        f"WORK: {text}\n\n"
        'Return ONLY a JSON object: {"tags": ["...", "..."]} with values drawn '
        "from the vocabulary above. No prose."
    )


def llm_tags(text: str, paths: Optional[List[str]] = None,
             project_id: Optional[str] = None) -> List[str]:
    """Return validated VNX tags from the configured LLM, or [] on any failure.

    Honours VNX_TAGGER_ENABLED (opt-in), VNX_TAGGER_PROVIDER (model-agnostic) and the
    operator's provider switch (``vnx providers``) for ``project_id``, the project the
    tagged item belongs to (None: the process project).
    """
    if project_id:
        tags, _ = _llm_tags_with_cost(text, paths, enabled_override=False, project_id=project_id)
    else:
        tags, _ = _llm_tags_with_cost(text, paths, enabled_override=False)
    return tags


def _llm_tags_with_cost(
    text: str,
    paths: Optional[List[str]] = None,
    enabled_override: bool = False,
    project_id: Optional[str] = None,
) -> "tuple[List[str], float]":
    """Like llm_tags but returns (tags, cost_usd). For A/B measurement use.

    enabled_override=True bypasses VNX_TAGGER_ENABLED so the caller can run the
    LLM arm regardless of the env flag (the A/B harness controls the flag itself).
    Fail-silent: any error returns ([], 0.0). A provider the operator switched off is skipped:
    one WARNING, the skip is counted (``switch_skip_count``), the result is ([], 0.0).
    """
    if not enabled_override and not is_enabled():
        return [], 0.0
    if not (text or paths):
        return [], 0.0
    import provider_switch
    try:
        from classifier_providers import get_provider
        from classifier_providers.base import prompt_refusal
        name = get_tagger_provider_name()
        provider = get_provider(name, project_id=project_id) if project_id else get_provider(name)
        if not provider.is_available():
            return [], 0.0
        prompt = _build_prompt(text or "", paths)
        own_project = None if project_id == provider_switch.SCOPE_GLOBAL else project_id
        refusal = prompt_refusal(provider, prompt, project_id=own_project, paths=paths or ())
        if refusal is not None:
            _record_content_skip(refusal)
            return [], 0.0
        result = provider.classify(_build_prompt(text or "", paths), _max_tokens=200)
        if result.error:
            return [], 0.0
        data = result.parsed_json
        if data is None and result.raw_response:
            try:
                data = json.loads(result.raw_response)
            except (json.JSONDecodeError, TypeError):
                data = None
        if not isinstance(data, dict):
            return [], 0.0
        tags = validate_tags(list(data.get("tags", []))[: _MAX_TAGS * 2])
        cost = float(getattr(result, "cost_usd", None) or 0.0)
        return tags, cost
    except provider_switch.ProviderDisabledError as exc:
        _record_switch_skip(exc)
        return [], 0.0
    except Exception:
        return [], 0.0


def enrich_tags(text: str, paths: Optional[List[str]] = None,
                project_id: Optional[str] = None) -> List[str]:
    """Deterministic tags + (when enabled) validated LLM tags, deduplicated.

    The deterministic derive_tags() is always the floor; the LLM only adds.
    """
    tags = list(derive_tags(text, paths))
    for t in llm_tags(text, paths, project_id=project_id):
        if t not in tags:
            tags.append(t)
    return tags


def _provider_switch_global() -> str:
    """Explicit global scope: without it the factory would fall back to the process project."""
    import provider_switch
    return provider_switch.SCOPE_GLOBAL


def _row_project(value) -> Optional[str]:
    """The project a database row belongs to; ``None`` (the explicit global section) when it has none.

    Never the process project: the row's own project_id decides the provider switch.
    """
    return (str(value).strip() if value else "") or None


def _log_tagging_event(conn, project_id, table, pattern_id, title, tags, provider) -> None:
    """Audit event for the dashboard: only meaningful (non-empty) taggings are logged."""
    import json as _json
    conn.execute(
        "INSERT OR IGNORE INTO tagging_events "
        "(project_id, table_name, pattern_id, pattern_title, tags_json, provider) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (project_id, table, pattern_id, title, _json.dumps(tags), provider),
    )


def enrich_pattern_tags(
    db_path: "object",
    *,
    limit: int = 200,
    only_untagged: bool = True,
    tables: "Optional[List[str]]" = None,
    project_id: Optional[str] = None,
) -> dict:
    """Persist enriched tags onto success_patterns/antipatterns (`tags` JSON column).

    Serves both the one-time BACKFILL and ongoing enrichment: for each pattern
    (by default only those with no stored tags) it computes ``enrich_tags`` and
    writes the result as a JSON array. NO-OP when the tagger is disabled — storing
    the deterministic floor alone adds nothing the selector doesn't already derive
    on the fly, so the stored column is only worth populating when the LLM enriches.
    Missing ``tags`` column → skipped; unresolved attribution raises TenantUnresolved.

    Returns a per-table count dict, e.g. ``{"success_patterns": 12, "antipatterns": 7}``. LLM calls
    skipped because the provider family is switched off are counted under ``_provider_switched_off``.
    """
    if not is_enabled():
        return {"_skipped": "tagger_disabled"}
    import json as _json
    import sqlite3 as _sqlite3
    from project_scope import resolve_stamp_project_id

    _audit_default_project = resolve_stamp_project_id(project_id, db_path)

    # Whitelist: only these identifiers are ever interpolated into SQL, so the
    # public ``tables`` arg can never reach an arbitrary table name (no injection).
    requested = tables or ["success_patterns", "antipatterns"]
    tbls = [t for t in requested if t in _TAGGABLE_TABLES]
    # Clamp into [1, 1_000_000]: the upper bound keeps the value SQLite-bindable
    # (a too-large int raises on bind) while staying far above any real table size.
    try:
        safe_limit = max(1, min(int(limit), 1_000_000))
    except (TypeError, ValueError, OverflowError):
        safe_limit = 200
    out: dict = {}
    try:
        conn = _sqlite3.connect(str(db_path))
    except _sqlite3.Error:
        return {"_skipped": "db_open_failed"}
    # Best-effort tagging audit log (never blocks tagging). project_id + provider captured per run.
    try:
        conn.executescript(_TAGGING_EVENTS_SCHEMA)
    except _sqlite3.Error:
        pass
    # The process project only labels the audit event when a row carries no project of its own.
    # It never decides the provider switch: that is resolved per row from the row's project_id.
    _skips_before, _content_before = switch_skip_count(), content_skip_count()
    _provider = get_tagger_provider_name()
    try:
        for tbl in tbls:
            try:
                cols = {r[1] for r in conn.execute(f"PRAGMA table_info({tbl})").fetchall()}
            except _sqlite3.Error:
                continue
            if "tags" not in cols or "title" not in cols:
                continue
            where = "WHERE tags IS NULL OR tags = '' OR tags = '[]'" if only_untagged else ""
            desc_col = "COALESCE(description,'')" if "description" in cols else "''"
            project_col = "project_id" if "project_id" in cols else "NULL"
            try:
                rows = conn.execute(
                    f"SELECT id, title, {desc_col}, {project_col} FROM {tbl} {where} ORDER BY id DESC LIMIT ?",
                    (safe_limit,),
                ).fetchall()
            except _sqlite3.Error:
                continue
            n = 0
            for pid, title, desc, row_project in rows:
                item_project = _row_project(row_project)
                tags = enrich_tags(f"{title or ''} {desc or ''}".strip(),
                                   project_id=item_project or _provider_switch_global())
                try:
                    conn.execute(f"UPDATE {tbl} SET tags = ? WHERE id = ?", (_json.dumps(tags), pid))
                    if tags:
                        _log_tagging_event(conn, item_project or _audit_default_project, tbl, pid, title, tags, _provider)
                    n += 1
                except _sqlite3.Error:
                    continue
            conn.commit()
            out[tbl] = n
    finally:
        conn.close()
    return _with_skips(out, _skips_before, _content_before)


def _with_skips(out: dict, skips_before: int, content_before: int) -> dict:
    """Add the calls a run skipped, per cause, to its counts."""
    if switch_skip_count() > skips_before:
        out["_provider_switched_off"] = switch_skip_count() - skips_before
    if content_skip_count() > content_before:
        out["_content_refused"] = content_skip_count() - content_before
    return out
