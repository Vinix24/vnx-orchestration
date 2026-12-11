# kosten-per-model-in-het-grootboek: Cost reports per model, role and day

The cost ledger books a line on an explicit execution identity, so cost reports can group by model, role and day. Costs that could not be measured are shown as unavailable rather than as zero.

## How

Run `vnx costs report --by model|role|day|provider`; see `vnx costs report --help` for `--since`, `--json` and `--ledger`. `vnx costs replay`, `observe` and `backfill` bring spooled, measured and past costs into the ledger. See the [cost ledger module](../modules/cost-ledger.md).

## Modules

- [Cost ledger](../modules/cost-ledger.md)

## Pull requests

Track closed: 2026-11-03 (UTC).

[#2119](https://github.com/Vinix24/vnx-orchestration/pull/2119), [#2126](https://github.com/Vinix24/vnx-orchestration/pull/2126), [#2141](https://github.com/Vinix24/vnx-orchestration/pull/2141), [#2148](https://github.com/Vinix24/vnx-orchestration/pull/2148), [#2150](https://github.com/Vinix24/vnx-orchestration/pull/2150), [#2155](https://github.com/Vinix24/vnx-orchestration/pull/2155), [#2159](https://github.com/Vinix24/vnx-orchestration/pull/2159), [#2264](https://github.com/Vinix24/vnx-orchestration/pull/2264), [#2265](https://github.com/Vinix24/vnx-orchestration/pull/2265), [#2305](https://github.com/Vinix24/vnx-orchestration/pull/2305), [#2274](https://github.com/Vinix24/vnx-orchestration/pull/2274), [#2317](https://github.com/Vinix24/vnx-orchestration/pull/2317), [#2318](https://github.com/Vinix24/vnx-orchestration/pull/2318), [#2313](https://github.com/Vinix24/vnx-orchestration/pull/2313), [#2308](https://github.com/Vinix24/vnx-orchestration/pull/2308), [#2338](https://github.com/Vinix24/vnx-orchestration/pull/2338), [#2334](https://github.com/Vinix24/vnx-orchestration/pull/2334), [#2342](https://github.com/Vinix24/vnx-orchestration/pull/2342), [#2351](https://github.com/Vinix24/vnx-orchestration/pull/2351), [#2339](https://github.com/Vinix24/vnx-orchestration/pull/2339), [#2345](https://github.com/Vinix24/vnx-orchestration/pull/2345), [#2315](https://github.com/Vinix24/vnx-orchestration/pull/2315), [#2352](https://github.com/Vinix24/vnx-orchestration/pull/2352), [#2357](https://github.com/Vinix24/vnx-orchestration/pull/2357).
