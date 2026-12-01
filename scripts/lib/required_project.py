"""Resolve a tenant at a selected store and make every refusal observable."""
from pathlib import Path

from project_id_refusals import record_project_id_refusal
from project_scope import TenantUnresolved, resolve_stamp_project_id


def require_project_id(state_dir: Path, context: str, explicit: str | None = None) -> str:
    """Return the authoritative id or record and raise TenantUnresolved."""
    try:
        return resolve_stamp_project_id(explicit, state_dir / "runtime_coordination.db")
    except TenantUnresolved as exc:
        record_project_id_refusal(context, state_dir, "project_id_unresolved")
        raise TenantUnresolved(f"{exc}; run `vnx init` or set VNX_PROJECT_ID") from exc
