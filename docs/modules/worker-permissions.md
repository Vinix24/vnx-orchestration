# worker-permissions

Resolves role permission profiles and composes them with agent isolation settings into a permission policy. It also builds Claude worker arguments for tool restrictions and MCP scoping.

Background: [worker permissions](../operations/WORKER_PERMISSIONS.md), [policy enforcement rollout](../operations/PERMISSION_POLICY_FLIP.md).

## Failure it prevents

A misspelled or never-registered role could otherwise receive a tool scope nobody chose. `resolve_worker_profile` raises `UnknownRoleError` for a role that is neither a usable profile nor an entry in a discoverable `agents/` registry, gives a registered role without a profile the logged code-worker fallback, and `build_claude_scope_args` turns the resolved profile into the worker's tool allow and deny arguments. No catalogue row yet.

## Entry points

[`scripts/lib/worker_permissions.py::resolve_worker_profile`](../../scripts/lib/worker_permissions.py), [`scripts/lib/worker_permissions.py::build_claude_scope_args`](../../scripts/lib/worker_permissions.py).

## Tests

[tests/test_worker_permissions.py](../../tests/test_worker_permissions.py), [tests/test_worker_permission_enforcement_flag.py](../../tests/test_worker_permission_enforcement_flag.py).

## Decisions

[ADR-012](../governance/decisions/ADR-012-hybrid-interactive-headless.md), [ADR-057](../governance/decisions/ADR-057-provider-agnostic-permission-policy.md).

## Flag

`VNX_ENFORCE_WORKER_PERMISSIONS` resolves override > project row > global config > env > default (off). Stored rows beat exported values; use `VNX_OVERRIDE_ENFORCE_WORKER_PERMISSIONS` for one process. The Python hook binds the supplied `VNX_STATE_DIR`, otherwise the fabric-resolved data directory's `state/`. Audit and report-directory checks use `project_root.resolve_data_dir`: `VNX_DATA_DIR` needs `VNX_DATA_DIR_EXPLICIT=1` (git-free); otherwise the project data link finds the central store. Unreadable wired config retains enforcement; there is no separate per-dispatch skip variable.
