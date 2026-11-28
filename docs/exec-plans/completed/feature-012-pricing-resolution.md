# feature-012 — pricing resolution (ADR-0007)

**Date:** 2026-11-27  **Status:** implemented + verified offline and live

## What changed

The operator asked for the pricing feature on 2026-11-27. The 0600 config file
gains an optional `prices` map — model slug to USD-per-million component
prices (`input`, `output` required; `cacheRead` optional) — and a generation
whose trusted usage is fully priced carries its cost:

- `langfuse.observation.cost_details`: the component costs and their `total`,
  in USD (`tokens × price ÷ 1_000_000`, 8-decimal rounding, mirroring
  `omp-langfuse`'s compute), labeled `langfuse.observation.metadata.pricingSource: "config"`.
- Only generations carry cost; tool spans and turn endings carry none. An
  untrusted record (WARNING generation) carries usage rules as before and no cost.
- **A used component without a price means no estimate, never a guessed one**
  (deliberately unlike omp's missing-⇒-0): `input` and `output` must be priced,
  and `cacheRead` must be priced whenever the call read cache.
- Malformed entries are ignored fail-open (a map of finite non-negative numbers
  over the known components, else skipped); the environment configuration form
  carries no prices — the file is the pricing surface, and `load_prices` mirrors
  `load_config`'s form selection exactly.
- No bundled price table exists: a table entry would be an invented price, and
  nothing here prices the operator's model without their declaration.

The OTLP contract was pinned from the server source at the pinned version:
`langfuse.observation.cost_details` is parsed by the same
`parseJsonObjectAttribute` path as `usage_details` and becomes the row's
`costDetails` (`OtelIngestionProcessor.extractCostDetails`, tag v4.72.0).

## Verification (offline)

- `python3 -m unittest discover -s tests` → `Ran 137 tests … OK` (28 new: the
  `Pricing` suite — priced, cache-priced, cache-unpriced, unpriced model,
  malformed entries, env-form unpriced, unknown usage and other events — and
  the gate's `load_langfuse` prices).
- Red proof on scratch copies: five behavior-removal mutations (cost never
  emitted, provenance label dropped, unpriced cache guessed anyway, env-form
  sessions priced from the file, arithmetic drift) — **5 of 5 caught**, file
  restored byte-identical.
- `python3 probes/live_gate.py --selftest` → **PASS**, every evidence mutation
  rejected, including the six renamed `lf.pricing` mutations.
- One gate bug found and fixed before the priced run: the gate's
  `pricing_holds` referenced the hook's `PRICING_SOURCE` constant; the gate now
  defines its own literal.

## Verification (live, agy 1.5.18, Langfuse 4.72.0, project dev1)

`--preflight` → `{health 200, project dev1, reads legacy, version 4.72.0}`.
The full four-scenario gate ran with a priced copy of the operator's config
(`prices` for `gemini-4-neon-high`: input 2.0 / output 8.0 / cacheRead 0.5 USD
per million tokens — a temp 0600 file, values never displayed, deleted after;
the operator approved test prices in-session):

- Run 1: exit before any send — the gate's `pricing_holds` hit the
  `PRICING_SOURCE` NameError above; fixed, suite and selftest re-verified.
- Run 2: **exit 0, all four scenarios pass** (scratch cleaned on success).
- Backend read back: the run's traces hold `costDetails` with
  `pricingSource: "config"` on every trusted generation — e.g. usage
  `{input 2278, output 13, cacheRead 8827}` → `{input: 0.004556,
  output: 0.000104, cacheRead: 0.0044135, total: 0.0090735}` (exact), and the
  traces' `totalCost` is populated for the first time. The error scenario's
  conversation correctly carries none (its turn was hook-ended; no generation).

## Consequences

- With no `prices` in the config, exports are unchanged from 0.2.0 (no cost,
  no label) — `lf.pricing` still holds.
- With prices, Langfuse shows per-generation cost and trace `totalCost` from
  the operator's declared list prices, labeled `pricingSource: "config"`.
- The live profile still runs tag `v0.2.0` (no pricing) until the operator
  asks for the reinstall; the working tree carries feature-012 unreleased.
