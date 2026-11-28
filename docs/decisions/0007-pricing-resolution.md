# 0007. Pricing resolution: config-declared list prices on generations

**Status:** accepted  **Date:** 2026-11-27

## Context

Generations carry real token usage (ADR-0001) but no cost: Langfuse 4.72.0 holds no cost state for the operator's model slug (`gemini-4-neon-high` — `costDetails` empty, `calculated*Cost` null, feature-010), and the plugin emits nothing that would give it one. The sibling plugins resolve prices themselves: `opencode-langfuse` sends `costDetails` with `metadata.pricingSource` of `"config"`, `"catalog"`, or `"bundled"`; `omp-langfuse` recomputes cost from token counts times a resolved per-token price (config override → bundled table → family prefix → registry rate, none ⇒ omit and warn once). agy exposes no per-model rates anywhere, and no public list price is known for the operator's slug, so nothing here can be bundled honestly. The operator asked for the pricing feature on 2026-11-27.

The OTLP path is proven from the server source at the pinned version: `langfuse.observation.cost_details` (a JSON string holding a plain object of numbers) is parsed by the same `parseJsonObjectAttribute` path as `usage_details` and becomes the observation's `costDetails` (`OtelIngestionProcessor.extractCostDetails`, tag v4.72.0).

## Decision Drivers

- Hard constraint: real usage, unknown, and labeled list-price estimates stay distinct; subscription-billed turns carry no `costDetails`.
- No price for the operator's model can be invented: prices must come from the operator, through a surface they own.
- The plugin's only pricing surface today is the 0600 config file; the environment form configures three credential variables and nothing else.
- Fail-open: a malformed or missing price must never disturb a session or drop a span.
- The family's compute convention: `tokens × price ÷ 1_000_000`, per-component plus `total`, USD, rounded to 8 decimals.

## Decision

Prices are **operator-declared, config-file only**. The 0600 config file gains an optional `prices` map:

```json
{"host": …, "publicKey": …, "secretKey": …,
 "prices": {"gemini-4-neon-high": {"input": 1.25, "output": 10.0, "cacheRead": 0.31}}}
```

- Components are USD per 1,000,000 tokens; `input` and `output` are required, `cacheRead` optional. Numbers ≥ 0; an entry that is not a map of finite non-negative numbers is ignored.
- Slug matching is exact and case-insensitive; there is no prefix guessing and no bundled table — a table entry would be an invented price, and constraint discipline beats coverage.
- **A used component without a price means no estimate** (deliberately unlike omp's missing-⇒-0): `input` and `output` must both be priced, and `cacheRead` must be priced whenever the call read cache (`cacheRead > 0`). Otherwise the generation exports usage but no cost — an absent estimate, never a wrong one.
- A priced generation carries `langfuse.observation.cost_details` (JSON string of the component costs and their `total`, in USD, 8-decimal rounding) and `langfuse.observation.metadata.pricingSource` = `"config"` — the family's provenance label. Only generations carry cost; tool spans and turn endings carry none.
- Cost rides only on trusted usage: `captureStatus: unavailable` generations carry no cost.
- The environment configuration form carries no prices: the file is the pricing surface, and a session configured by the three environment variables exports no cost even when the file declares prices. This asymmetry is documented, not accidental.
- `usageDetails` already carries `{input, output, cacheRead}` — the components priced here are exactly the components exported there.

## Consequences

- With no `prices` in the config, exports are byte-for-byte what 0.2.0 sent (no cost, no `pricingSource`) — the gate's no-cost state remains true for unpriced configs.
- With prices, Langfuse shows per-generation cost and the trace's `totalCost`; the numbers are the operator's declared list prices, labeled `pricingSource: "config"` — distinct from any server-side catalog calculation.
- Price hygiene is the operator's: a stale price exports stale cost, labeled as config. No bundled table exists to drift.
- The gate's `lf.cost-state` (no cost anywhere) becomes `lf.pricing` (cost state consistent with the configured prices: every costed row labeled, none labeled without cost, count as expected).

## Confirmation

- Offline: unit suite (priced, partially priced, unpriced, malformed, env-form paths), gate selftest with the new `lf.pricing` mutations, strict validation and scratch install — see `docs/exec-plans/completed/feature-012-pricing-resolution.md`.
- Live: the full gate with a priced copy of the operator's config (values never displayed, file 0600, deleted after) — costDetails and `pricingSource: "config"` read back from Langfuse 4.72.0 by trace id, and the unpriced scenarios still carry none.
