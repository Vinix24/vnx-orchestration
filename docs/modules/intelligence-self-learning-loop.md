# intelligence-self-learning-loop

Mines receipt usage and failures to adjust confidence and propose prevention rules or stale-pattern retirement. Shadow mode is the default; persistent learning requires approval, the learning and feedback switches, and an effectiveness probe reporting `ok`.

Background: [Self-learning loop](../intelligence/SELF_LEARNING_LOOP.md).

Intelligence persistence, tagger audit writes and injection tuning proposals resolve project attribution with `resolve_stamp_project_id`: an explicit project wins; otherwise the destination store's layout, marker and environment must agree. With no valid source they raise `TenantUnresolved` before writing, without a `vnx-dev` fallback. The intelligence daemon skips that cycle, logs ERROR `project_id_unresolved` and records one refusal under `intelligence_daemon` for the 24-hour `vnx doctor` counter; later cycles continue normally. Schema defaults remain unchanged and inserts name `project_id` explicitly.

## Failure it prevents

Without this module, learned confidence and prevention rules would change from unproven signal: a pattern could be promoted or retired while nothing shows the injection helps. `evaluate_activation_gate` keeps it dormant by default, raises `LearningLoopMisconfigured` when learning is armed without the feedback switch, and degrades with no pattern updates unless the effectiveness probe reports `ok`; so it fails closed. Project attribution that cannot be resolved raises `TenantUnresolved` before any write. No catalogue row yet.

## Entry points

[`scripts/learning_loop.py::LearningLoop.daily_learning_cycle`](../../scripts/learning_loop.py); [`scripts/learning_loop.py::evaluate_activation_gate`](../../scripts/learning_loop.py).

## Tests

[tests/test_learning_loop_shadow_nightly.py](../../tests/test_learning_loop_shadow_nightly.py); [tests/test_learning_loop_gate.py](../../tests/test_learning_loop_gate.py).

## Decisions

[ADR-065](../governance/decisions/ADR-065-leren-is-voorstellen.md), [ADR-068](../governance/decisions/ADR-068-learning-signaal-attributie.md)

## Flag

`VNX_LEARNING_LOOP_ENABLED`
