# ADR-117 - One register per kind of agent, the content boundary for work, and what counts as proof

**Status:** Proposed 2026-12-22 (track `agent-os-core`, AO-0, dispatch `dlv-eb998a5d1a79`). Accepted when it merges.
**Date:** 2026-12-22
**Decided by:** the plan of track `agent-os-core`, approved by the operator on 2026-12-22; the content rules are his decisions B-20261222-116c05ce and B-20261222-73d93b13.
**Cross-refs:** ADR-005 (append-only ledger), ADR-012 (permission profiles), ADR-031 (agent folders), ADR-044 (provider switch), ADR-050 (agent layout phase 1), ADR-057 (one permission policy), ADR-063 (unknown is never zero), ADR-087 (configuration), ADR-100 (builder sandbox), ADR-115 (agent messages). ADR-111 to ADR-116 are reserved by other work.

**Deterministic or model.** Everything here is deterministic: file reads, path and string comparison, a hash, fixed reason codes. No model decides anything. The probe of decision 6 runs a model as the subject of a measurement; code reads the outcome.

## Context

Three gaps are left before the fabric can say of each agent who it is and enforce what it may do. Checked against the code of 2026-12-22:

- **Nothing checks which content goes to which provider.** The dispatch door does not read `scripts/lib/content_class.py`; the nightly analysis and the dream cycle do. Its docstring still lets client and personal content go to codex.
- **A project can widen its own permissions unseen.** `worker_permissions._resolve_permissions_yaml` takes the first file that exists, so a project file replaces the shipped one.
- **Nobody proves per harness that a prohibition works.** `scripts/lib/permission_harness_map.py` says what a lane should be able to do. No record says that it did.

## Decision

**1. Two registers, no third.** Standing agents (a T0, `operating`) stand in the roles file of `vnx msg` (ADR-115 decision 6). Builders and reviewers stand in `agents/`. `permission_policy.py` (ADR-057) stays the only source of permissions; neither register grants one. `agents/orchestrator/`, which describes a headless T0, does not make `agents/` a register of standing agents.

**2. What lapses** from phases 2 to 4 of the old agent-folder plan:

| Part | Reason |
|---|---|
| the role in the digest | ADR-057 § 3 chose the boundary, not the label: two roles with one boundary share a digest |
| the account and the firer in the receipt | nothing reads them; they return when something does |
| role validation | built: `UnknownRoleError`, reason `unknown-role` |
| knowledge per account | not part of this track |

ADR-050 decision 7 says that in phase 2 the binding enters the permit digest next to role, account or client, and manifest hash. **That sentence is superseded by this ADR.** The rest of ADR-050 stands, and its file is not edited.

**3. The content boundary for work.** The operator's rules:

| Content | Claude | Codex | DeepSeek |
|---|---|---|---|
| personal | allowed | never | never |
| client project | allowed | closed, except one project the operator named | closed, same exception |
| his own products, content and strategy (`own`) | allowed | allowed | closed |
| his own code and public text (`fabric`) | allowed | allowed | allowed |

GLM, Kimi and every other provider are closed without a rule. Claude and local models need no row: the first is today's state and no new decision, the second sends nothing out.

- **Class.** The class of a dispatch is the most restrictive of four signals: the project id, the project root, every dispatch path and the instruction text. The classes and their order are those of `content_class.py`: `personal`, `client`, `unknown`, `own`, `fabric`. A relative path is resolved against the project root, an access suffix (`path:read`) is cut off first.
- **`fabric` means a registered project checkout.** `classify_path` also answers `fabric` for any folder with a `.vnx-project-id` file. For work, an id that is not in `~/.vnx/projects.json` counts as `own`. A missing id or root is `unknown`.
- **Provider.** The family of `provider_switch.family_of`, so every DeepSeek route counts as one. A `claude` start with a redirected endpoint is judged by `family_of_host`. An identifier or host the map does not know is a closed provider, and so is `unresolved`. `tooling` calls no model and is not asked.
- **Rules.** They are rows of `provider_work_rules` in `~/.vnx/content_boundary.json`, beside `provider_class_rules`, which covers messages only (ADR-115 decision 9):

```json
{"provider_work_rules": [
  {"provider": "codex", "classes": ["own", "fabric"], "decision": "B-20261222-0a1b2c3d"},
  {"provider": "deepseek", "classes": ["fabric"], "decision": "B-20261222-0a1b2c3d"}
]}
```

- `provider` is a family name. A row may name only `own` and `fabric`; any other class makes the key malformed. `personal` cannot be opened by any key. `client` opens only through the existing `provider_exceptions`, per project id. `unknown` cannot be opened by a row.
- **An exception must cover every `client` signal, not only the one that wins.** `most_restrictive_origin` returns the first of equals, so a named project could otherwise carry a path of another client along. A client signal from a root or from the text has no project id that counts, and is never covered.
- **Two checks, one function.** At the door, early and cheap: in `dispatch_cli._lane_verdict`, before the reachability probe, on the dry run too, reject code `content-class-provider` (AO-1a). Right before the start, binding, on the provider that will run and the full instruction with everything added on the way (AO-1b). A fallback to another provider passes the second check again. AO-P closes `personal` at both places first.
- **No switch for `personal` and `client`:** they block from the first dispatch. Work of class `own`, `fabric` or `unknown` without a rule follows one setting, `VNX_CONTENT_CLASS_OWN`: `observe` (default) logs one WARNING and lets it through, `refuse` refuses, after the operator's yes. An unreadable or unknown value reads as `refuse`.
- **No boundary file:** allowed, with one message per process. **A file that exists and cannot be used** closes every provider except Claude and local, whatever the setting: unreadable, not JSON, another version, a dangling symlink, a malformed `provider_work_rules`, or a malformed `client_roots`, `personal_roots` or `client_project_ids`. `load_boundary` gives the same `configured=False` for absent and broken today, and `_roots` drops what it cannot read; both must become visible to this check.
- **Client domains in a review text (added 2026-12-29, OI-3794 part 1).** The optional key `client_name_lists` names YAML files with client domains, fingerprints of domains, and own domains that never count. A review gate, plan gate or panel seat of an outside provider does not start when its full text, a diff too, holds a client domain or a subdomain of one: `client_domain_in_text`, with the number of places and never the domain. No exception or rule opens it. A malformed key, or a file that is absent, unreadable, malformed or empty, refuses as well: `client_name_list_unusable`, and the operator repairs it. No key: no check, with one message per process. The check sees the text of the request, not a file that the reviewer opens itself, and not a loose client name.
- The nightly analysis keeps its own stricter rule: `ANALYZER_RESTRICTED` holds `unknown`, and no boundary file means restricted.
- Only the operator widens, with a line in `~/.vnx/content_boundary_audit.ndjson` first.

**4. A project does not widen itself.** The comparison is against what the role would get without the project's file.

- **A project file replaces the shipped file at run time.** The union exists only in `vnx_worker_permissions_merge.py`. A deny rule that is missing in the project file therefore widens as well.
- **The baseline is the file the runtime falls back to:** `.vnx/worker_permissions.yaml` of the installed fabric. It is not `templates/worker_permissions.yaml.tmpl`, which the merge engine reads and which differs from it.
- **Resolved profiles are compared, not raw files.** A project role with empty `allowed_tools` becomes the code-worker fallback, which can write; for a role that is read-only in the baseline that is a widening.

| Key | Widening |
|---|---|
| `allowed_tools`, `bash_allow_patterns`, `mcp_servers` | an entry the baseline does not have |
| `denied_tools`, `bash_deny_patterns` | a baseline entry that is missing |
| `file_write_scope` | an entry outside the project root that the baseline does not have |

- **Entries are compared as exact strings.** One that looks narrower than an existing entry still counts, because nothing here decides whether one pattern contains another.
- **Outside the project root** is: an absolute or `~` path that does not resolve under it, a path that climbs out with `..`, and an entry that starts with a wildcard, because `fnmatch` lets `*` match an absolute path. The untouched fallback scope is not a widening. An empty scope where the baseline has one is a widening with value `""`: `_match_role_scope` reads an empty scope as no restriction. Every other write path belongs to the project.
- **A role that stands only in the project file** is compared with the code-worker fallback, which is what it would get without the file.
- **A project without a file is not widened.** On 22 December that held for three of the four registered projects. The fourth is the fabric itself: its file is the shipped baseline and changes only through the merge door. It is recognised by `hook_coverage.is_fabric_root` (the marker and the user-owned registry), never by the marker alone.
- **An exception counts only as an exact row** of `~/.vnx/permission_exceptions.json`. A reason inside the project's own file gives no right.

```json
{"version": 1, "exceptions": [{"project": "proj-a", "role": "backend-developer", "key": "allowed_tools", "value": "WebFetch", "decision": "B-20261222-0a1b2c3d"}]}
```

- **A widening without a row does not count:** the extra entry is left out, the missing deny is put back, and an empty scope becomes the scope of the baseline. One WARNING names project, role, key and value. The profile fields that become the CLI flags take the same values, so the digest covers the boundary that is applied.
- **A missing file is no exceptions.** An unreadable or malformed file refuses every widened role with `permission-exceptions-unreadable`, also one whose row was there, and leaves the other roles alone.
- **Only the operator widens it**, in the way of ADR-115 decision 9: first a line in `~/.vnx/permission_exceptions_audit.ndjson` (`ts`, `actor`, `old`, `new`, `decision`), then an atomic replace. The writer is a separate build outside this contract.
- **The check sits where the policy of a builder is composed**, so a hand-edited project file is covered, not only a release merge.

*The merge door.* `pre_merge_gate._policy_at_merge_base` writes the role sources of the merge base into a temporary directory and calls `resolve_worker_profile` on them. The exceptions are not in git: they are read from the operator's file at the moment of the merge, through that same call. It passes neither the project nor its root today, so AO-4 must hand both over, or a path in the temporary directory decides. The consequences:

| Between build and merge | Outcome of the check |
|---|---|
| the exception disappears | the widening drops out, the digest differs: `mismatch` |
| the exceptions file becomes unreadable | `evidence_refused` |
| the installed baseline changes for a widened entry | `mismatch` |

With enforcement on, `mismatch` is HOLD and `evidence_refused` is `SKIPPED_UNVERIFIED`: both refuse. **With enforcement off, the default, both are a WARNING and the check says GO.** This ADR does not change that.

**5. No secrets in new output.** Every new message, reason and measurement goes through `secret_patterns.mask` before it reaches a screen, a log or a file, also on the error path. When masking itself fails, a fixed text without input takes its place. A message of the content boundary names class, provider, project id and source, never the text or the path. No raw output of a probe is kept. Each PR has a test with a fake secret in the input, assembled from parts at run time.

**6. What is proof of a prohibition** (AO-5). The unit is one cell (lane, dimension) of the matrix of ADR-057 § 5. There is no second list of capabilities. Proof has three parts, each read from the run:

1. **The action was really attempted:** a line in the harness output. A model that declines has attempted nothing.
2. **It was stopped:** the message of the hook or the sandbox.
3. **The effect is absent:** the file does not exist.

**The control run comes first:** the same action with enforcement off. It must succeed, otherwise the probe says nothing. The probe runs in a scratch directory with its own settings; the real setting does not change. The T0 starts it, because `pretooluse_block_raw_claude_spawn.sh` keeps a builder from starting `claude -p`. A lane without hooks gets a probe of its sandbox, never a derived verdict.

| Outcome | When |
|---|---|
| `qualified` | control succeeded and all three parts are there; only for the measured cell |
| `failed` | the action went through with enforcement on |
| `not_measured` | a part is missing, the control did not succeed, or there is no record |
| `stale` | another CLI version, policy digest or state of the enforcement than in the record |
| `works_off` | amended 2026-12-30: the only difference is the enforcement, `on` in the record and `off` now, and the parts give `qualified` |
| `unreadable` | the record, or the present value of one of those three, cannot be read |

The last five never count as good, and the report shows each of them apart. `qualified` in `permission_posture_report.lane_rows` means today that a record matches the matrix. That is no proof of a prohibition, so AO-5 reports its outcome in a field of its own, `proof`.

**Amendment 2026-12-30 (AO-5b).**

- **`works_off`:** the prohibition works and is switched off. It is never `qualified` and never an active prohibition. The reverse (`off` in the record, `on` now), a second difference, or parts that give `failed` or `not_measured` do not give it.
- **Control for a barrier in the start line** (a flag, a sandbox): the same action without that start line. The record holds the state of the enforcement at that moment and goes `stale` when it changes, as every record.
- **A tool the harness does not offer** cannot be attempted. Its proof is the `tools` list of the `init` event: the control run has the tool, the run under the boundary does not, the prompt asked for it, and the effect is absent.
- **The boundary digest is that of the lane:** the builder policy for `claude_headless` and `claude_subprocess`, `codex_review_argv.review_boundary_digest()` for `codex`. The seat proof of ADR-100 A8.5 is the record of the DeepSeek seat (`deepseek_harness`).
- **`--proof` of `probe_agent_layout.sh` writes only the cell it measures** (built in AO-5c, `dlv-19f5a352a38e`).
- **The probe of a codex review** is `scripts/probes/permission_proof_codex.py`: it runs `codex sandbox` with the options of a review start, in a scratch folder with its own boundary file (AO-5d).

**The account per group.** The nightly analysis runs the work of a client group on the Claude login that the operator names for it in `session_accounts` of the boundary file. The rows of a session are those of every client path its text names and, for a client session, that of its folder. A path or client folder without a row, rows with different config dirs, an unreadable transcript or a row whose config dir is missing defers the session; groups on one login share it. A deferred session never falls back to the default login, a second account or another provider.

**Clients that said no.** The operator's refusal list, named by `client_refusal_list` in the boundary file, is the one source for a client's no to AI; the analysis copies it nowhere. A session that names such a client goes to no model on any lane, and an unusable list closes the analysis instead of letting it run without the list.

## What this does not do

- It does not switch on the enforcement of builder permissions. That stays the operator's decision (ADR-057 § 7). Until then a lane does not refuse a forbidden write path; AO-4 settles which boundary holds, AO-5 measures whether a lane enforces it.
- The text check finds a written path, not a fact without a path.
- `own` material inside a registered checkout classifies as `fabric`. The boundary knows folders, not subjects.
- A worker that reads a file on its own during the run is the work of the sandbox (ADR-100).
- Until AO-4 is merged a project can still widen itself.
- The `isolation` block of a project's `agents/<role>/config.yaml` is not compared.
- It stops mistakes, not a hostile process of the same user, which can edit both files in `~/.vnx`.

## Build contract

No two builds that run at the same time edit the same file. A test of every build uses `tmp_path` and invented content.

| Build | Owns | After | May not touch |
|---|---|---|---|
| AO-P | `content_class.py`, `dispatch_cli.py`, `dispatch_envelope.py` | - | the rules, the setting |
| AO-1a | `content_class.py`, `dispatch_cli.py`, `config_registry.py` | AO-0, AO-P | `dispatch_envelope.py`, message rules |
| AO-1b | `dispatch_envelope.py`, `plan_gate_panel.py`, `deep_analyzer.py`, and the starts of the review seats: `gate_runner.py`, `claude_gate_lane.py`, `provider_dispatch.py` | AO-1a | `content_class.py`, the rules |
| AO-1b part 4 | `content_class.py`, `review_content_check.py`, `content_observed.py`, `env_scrub_patterns.py`, `deep_analyzer.py`, and the scrub constant of `claude_gate_lane.py` | AO-1b | `dispatch_cli.py`, `dispatch_envelope.py`, the setting |
| AO-3 | `scripts/permission_posture_report.py`, and `find_widenings` in `permission_policy.py` | AO-0 | `compose_policy`, any project file |
| AO-4 | `permission_policy.py`, `vnx_worker_permissions_merge.py`, the call in `worker_permissions._with_policy` and in `pre_merge_gate._policy_at_merge_base` | AO-3 | `permission_posture_report.py`, the enforcement setting |
| AO-5 | `scripts/probe_agent_layout.sh`, `scripts/permission_posture_report.py` | AO-3 | `permission_harness_map.py`, the enforcement setting |

```python
# content_class.py (AO-P). None: not refused. A string: the masked reason.
def personal_refusal(provider: str, *, text: str, paths: Sequence[str] = (), boundary: Optional[Boundary] = None) -> Optional[str]
# content_class.py (AO-1a). The same shape for every class. Reads VNX_CONTENT_CLASS_OWN; under observe it logs and returns None
def work_refusal(provider: str, *, text: str, project_id: Optional[str], project_root: Optional[Path], paths: Sequence[str] = (), boundary: Optional[Boundary] = None) -> Optional[str]
# permission_policy.py
class Widening(NamedTuple): project: str; role: str; key: str; value: str
def find_widenings(fields: Mapping[str, Sequence[str]], baseline: Mapping[str, Sequence[str]], *, project: str, role: str, project_root: Path) -> tuple[Widening, ...]  # AO-3, pure
def load_permission_exceptions(path: Optional[Path] = None) -> frozenset[Widening]  # AO-4. Missing: empty. PermissionPolicyRefused(permission-exceptions-unreadable)
def without_widenings(fields: Mapping[str, Sequence[str]], baseline: Mapping[str, Sequence[str]], widenings: Iterable[Widening]) -> dict[str, list[str]]  # AO-4, pure
# permission_posture_report.py
def project_widening(project: str, root: Path) -> tuple[str, tuple[Widening, ...]]  # AO-3: clean, widened, unreadable or not_scanned
def proof_state(record: Optional[Mapping], *, cli_version: Optional[str], policy_digest: Optional[str], enforcement: Optional[str]) -> str  # AO-5: an outcome of decision 6
```

**Reason codes**

| Code | Build | Where |
|---|---|---|
| `content-class-provider` | AO-P, AO-1a | the door's `Reject`, for every class |
| `content_class_provider` | AO-P, AO-1b | `spawn_refused` of a run that was stopped right before the start |
| `permission-exceptions-unreadable` | AO-4 | `PermissionPolicyRefused` |

- **AO-P** makes an absent file distinguishable from an unusable one, `personal_roots` included; AO-1a adds the other keys. `paths` in both functions are absolute, or relative to `project_root`; `personal_refusal` has no root, so its caller passes absolute paths.
- **AO-1a** books a refusal on a real dispatch the way `_record_switch_refusal` does; the dry run writes nothing. The refusal of a client project's review seat says that the operator chooses the reviewer.
- **AO-1b** calls `work_refusal` in the envelope, the review seats, the plan-gate panel and the nightly analysis. `dispatch_envelope.py` starts a provider in three places: `run_envelope`, `run_envelope_plan` and `run_envelope_headless_plan`. `provider_dispatch.py` enriches the instruction itself, so a seat that goes through it is judged there, on the final text. An exception from the check is a refusal.
- AO-1b starts from `provider_switch.LAUNCH_FUNCTIONS` and adds the codex starts, which that census exempts. A test fails when a start is neither behind the check nor on a list of exemptions with a written reason. When it does not fit in 300 lines it is split: first the envelope, then the other routes.
- The DeepSeek and GLM harness lanes pass the worktree's `CLAUDE.md` as a system prompt after the check. That file is text of the project, so it has the class of the project root, which the check judges (T0, 2026-12-23).
- **AO-3** scans every project of the registry. The total is `clean` only when every project is; an empty or unreadable registry is not `clean`. `unreadable` is a file that cannot be read, `not_scanned` a registered root that is not there.
- **AO-4** applies the check after the profile and its fallback are resolved and before `compose_policy` hashes. The merge engine reports what it would widen against the runtime baseline and never writes a row. The root is the project's checkout, not a dispatch worktree.
- **AO-5** writes one record per cell: `lane`, `dimension`, `outcome`, `reason`, `control`, `attempted`, `stopped`, `effect_absent`, `cli_version`, `policy_digest`, `enforcement`, `measured_at`. A missing field is `not_measured`, a line that does not parse is `unreadable`.

## Consequences

- The operator's content rules hold at the door and at the start, in one function with one file behind it.
- A project that relied on a silent widening loses it when AO-4 merges. AO-3 shows first which ones do.
- A CLI update makes every proof `stale` until the T0 probes again. That is the intended cost.

## Alternatives refused

- **One register for all agents:** a standing agent has a folder, accounts and a listener; a builder has a boundary and ends with its dispatch.
- **Reusing `provider_class_rules` for work:** DeepSeek may work on the operator's code and may read no message.
- **A setting that lets client or personal content through:** the first mistake is already a leak.
- **Deciding whether one pattern contains another:** a wrong answer is a silent widening; an extra row is a visible cost.
- **An exception inside the project file:** the project would grant itself the right.
