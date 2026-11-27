# agy-langfuse — OMP handoff

**Status:** Scope and acceptance criteria. The research this brief asked for is complete (`docs/research-findings.md`); implementation is tracked in `PROGRESS.md` and `docs/feature-list.json`. The plugin was installed into the operator's live `agy` profile on 2026-11-27, at their explicit request (0.1.0, tag `v0.1.0`).

## Goal

Build a small, locally installable Langfuse plugin for Google Antigravity CLI. Normal interactive use must remain `agy`: no shell wrapper, no harness fork, and no change to model or tool behavior. Start with interactive Dev2 sessions; evaluate headless support separately.

## Prior art in our stack

- **[omp-langfuse](https://github.com/nathanpt/omp-langfuse)** — checkout: `/mnt/dev/projects/omp-langfuse`. Start with `README.md`, `src/handlers/generation.ts`, `src/handlers/tool.ts`, `src/pricing.ts`, `src/capture-policy.ts`, and `src/langfuse.ts`. Reuse lessons on observation shape, usage/cost, privacy, and bounded flushes. Keep machine-readable stdout clean. This is the closest reference for the traces we want, not a template for `agy`'s lifecycle.
- **[opencode-langfuse](https://github.com/nathanpt/opencode-langfuse)** — checkout: `/mnt/dev/projects/opencode-langfuse`. Read `ARCHITECTURE.md`, `src/generations.ts`, `src/tracker.ts`, `src/config.ts`, and `src/langfuse.ts`. This is our closest precedent for adapting the same tracing conventions to another harness. Compare how it correlates events, handles transport errors, and configures the self-hosted endpoint.
- **Hermes Langfuse fork** — [historical fork handover](</home/nathan/documents/obsidian/40_Knowledge/43_Technology/Hermes/_Working/Langfuse Fork Extension Handover.md>). See the notes on provider/model tags, explicit pricing overrides, and proving delivery through the backend. The local catalog plugin at `/home/nathan/.hermes/plugins/langfuse` is a separate reference; do not assume it is the historical fork.
- **[pi-langfuse](https://github.com/gooyoung/pi-langfuse)** — third-party ancestor of `omp-langfuse`, not our fork. Installed reference: `/home/nathan/.pi/agent/npm/node_modules/pi-langfuse`.

Read these as references; do not edit the existing plugins or copy their host-specific lifecycle, ingestion transport, or dependency pins without checking compatibility.

## Research before implementation

1. Confirm the extension surface on the installed `agy` and current upstream. Start with Google's [plugin authoring docs](https://antigravity.google/docs/build-plugins), [CLI hooks](https://antigravity.google/docs/hooks?tab=cli), [headless JSON contract](https://antigravity.google/docs/cli/headless), the [native OTLP request and transcript workaround](https://github.com/google-antigravity/antigravity-cli/issues/366), and [Langfuse's OTLP mapping](https://langfuse.com/integrations/native/opentelemetry). Review [the community Langfuse hook](https://github.com/dnichyparuk/antigravity-langfuse-observability) as prior art, not an install recommendation: it forwards conversation and tool inputs/outputs.
2. Separate documented interfaces, live observations, and unverified assumptions. Baseline: `agy` 1.5.16 accepted a local hook-only plugin in a scratch profile (`agy plugin validate --strict <dir>`, `agy plugin install <dir>`, `agy plugin list --json`). That did not prove that hooks fire during a live turn. The documented `PostInvocation` payload has `transcriptPath` and `initialNumSteps`, not token counts. A small local transcript sample had populated input, output, and cache-read counters; it did not establish timing, semantics, or coverage.
3. Run a local-only probe first: two interactive turns in one conversation, one with a harmless read-only tool call. Check which hooks fire, when the matching completed model record becomes readable, and what stable IDs distinguish conversation, turn, model call, and tool call. Verify the meaning of cache and reasoning fields rather than assuming they add to the totals. Test replay/resume for duplicates and record any subagent or auxiliary-call gaps. Compare headless `stream-json` usage as a separate source, not as proof of TUI coverage.
4. Present the findings and choose the smallest supported path. Prefer a documented usage source if one exists. If an internal transcript is necessary, isolate its parser, use bounded reads and sanitized fixtures, and treat a missing, late, or changed record as unknown rather than zero. Do not build a general tracing framework, collector, or daemon by default.

## First working slice and acceptance

- A fresh interactive `agy` session produces attributable Langfuse turn traces with model generations, tool observations, and outcomes. Link turns to the same conversation. Verify token counts against the matched local records, and verify no duplicates on a second turn or replay. Keep unknown usage and actual subscription billing separate from any explicitly labeled list-price estimate.
- Full content capture, always on (ADR-0006, 2026-11-27; supersedes the original metadata-only line): traces carry prompts, replies, tool arguments and results, thinking, and error text, bounded per field and per span and marked when cut. The local log stays metadata-only; committed fixtures stay sanitized; no credentials or paths as such are exported. Keep hooks fast, non-mutating, and fail-open when telemetry is unavailable. Stdout must contain only the hook response JSON.
- Verify the probe locally before enabling export. Use explicit configuration for the existing self-hosted Langfuse, not hard-coded endpoints or copied keys. For an approved live canary, verify the new trace by ID through the backend, not just the CLI exit status. Do not modify the live `agy` profile, deploy, or push without approval.
