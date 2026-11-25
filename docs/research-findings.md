# Research findings — Antigravity CLI extension surface, usage data, Langfuse ingestion

**Status:** Research phase complete (2026-11-24). Six subagent investigations + live probes on `agy` 1.5.16 (installed = upstream latest, zero drift). Probe artifacts: sanitized copies preserved in `docs/references/probe-artifacts/` (originals in `/tmp/agy-probe-tui/` and `/tmp/agy-probe-headless/` are perishable; live profile untouched). Full reports in session transcripts (`agent://SurfaceInventory`, `agent://UsageSources`, `agent://LiveHookProbe`, `agent://PriorArtPlugin`, `agent://LangfuseConventions`, `agent://HeadlessProbe`).

## Verified facts

| Fact | Tier | Source |
|---|---|---|
| Hooks fire during live turns — all 6 events in TUI; SessionStart/Pre/PostInvocation/Stop in `-p`; no SessionStart on resume | [Observed] | LiveHookProbe (26 hook payloads captured, `hooklog.ndjson`) |
| Hook payload fields: common `conversationId`, `transcriptPath`, `modelName`, `lastUserInput`, `workspacePaths`, `artifactDirectoryPath`; PostInvocation adds `invocationNum` (per-turn 0-based), `initialNumSteps`; Pre/PostToolUse add `stepIdx` + `toolCall{id,name,args}`; Stop adds `executionNum`, `terminationReason`, `fullyIdle`, `continuationActive`. **No token counts anywhere** | [Observed]+[Documented] | LiveHookProbe, SurfaceInventory |
| **No race:** the completed `PLANNER_RESPONSE` transcript record is on disk 5–20 ms *before* its PostInvocation fires (every invocation, 3 sessions, incl. headless) | [Observed] | LiveHookProbe `race.log` |
| Transcript usage record: `step_index == initialNumSteps`, `source=MODEL`, `type=PLANNER_RESPONSE`, `status=DONE`, fields `model`, `input_tokens`, `cache_read_tokens`, `output_tokens` (per model call). Prompt total = input + cache_read (additive, verified across turns + resume). No `total_tokens`, no thinking/cache-write fields in transcripts | [Observed] | LiveHookProbe, UsageSources |
| `output_tokens` includes reasoning (no separate count exists anywhere); cache hits are volatile (fresh conversations showed 0, another showed cache_read on call 1) | [Observed]+[Assumed] | LiveHookProbe |
| `transcriptPath` points to `transcript_full.jsonl` (superset; sibling `transcript.jsonl` is a subset) | [Observed] | LiveHookProbe |
| IDs: conversationId stable across turns and resume (= brain dir name); `step_index` monotonic conversation-global, preserved across resume; `toolCall.id` present in Pre/PostToolUse but absent from transcript; **no turn ID exists**; `invocationNum` resets every turn | [Observed] | LiveHookProbe |
| `step_index` is also the `conversations/<id>.db` `steps.idx` key → hook, transcript, and headless views join on `conversation_id` + step index | [Observed] | HeadlessProbe |
| Headless `stream-json`: per-`agent_response`-DONE `usage{input, output, thinking, cache_read, total}`; `total = input + output` (thinking ⊆ output); cache_read excluded from input; `result.usage` = exact Σ per-call; per-turn attribution via `result` deltas | [Observed]+[Documented] | HeadlessProbe |
| Headless gap: no model identity unless `--model` passed; no timestamps; no turn/message/tool-call IDs; `subagent_info` documented but unobserved; `checkpoint` auxiliary calls never seen in 4 runs | [Observed] | HeadlessProbe |
| Hook runtime: default timeout 30 s (process-group kill), cwd = plugin root, commands must resolve inside plugin (`${PLUGIN_ROOT}` NOT expanded in hooks), stdout = only channel, non-zero exit logged+ignored (fail-open), PostToolUse output contract is `{}` | [Documented]+[Observed] | SurfaceInventory |
| **`PreToolUse` returning `{}` (or missing `decision`) fail-closes to DENY** — observed blocking a `read_file`; denied calls never produce PostToolUse | [Observed] | LiveHookProbe |
| `plugin validate --strict` fails without `version`; `hooks.json` must sit at plugin root; hook-only local plugin is first-class; `SessionEnd` does **not** exist (community plugin registers a dead hook); no documented hook env vars (`ANTIGRAVITY_*` from the community plugin match nothing) | [Documented]+[Observed] | SurfaceInventory, LiveHookProbe, PriorArtPlugin |
| `HOME` override redirects agy data but breaks auth (OAuth hang) → probe plugins must install via workspace `.agents/plugins/`; global install path is `~/.gemini/config/plugins/`; CLI data dir is `~/.gemini/antigravity-cli/` (not `~/.config/antigravity`, credentials only) | [Observed] | LiveHookProbe, UsageSources |
| Auxiliary model calls (conversation-title generation) fire no hooks and leave no transcript records | [Observed] | LiveHookProbe |
| Native OTLP does not exist (#366 open since 2026-06, `OTEL_*` produces nothing); usage-in-hooks is open FR #49 (re-confirmed open today); debug logs carry zero usage | [Documented] | UsageSources |
| Community prior art (`dnichyparuk/antigravity-langfuse-observability`): one-day draft, Langfuse SDK v2, transcript scraping, **fabricated usage (`len/4`)**, raw-content forwarding, state-marked-sent-before-flush data loss. Reuse only: root `hooks.json`, deterministic IDs + upsert-by-ID, never-stdout/exit-0 discipline | [Documented] | PriorArtPlugin |
| Langfuse `/api/public/ingestion` deprecated in v4 (OTLP replaces it); omp's REST fallback works against our self-hosted server today; OTLP fallback obligations: trace attrs on every span, opt-in filterable metadata, no scores, root span required, `x-langfuse-ingestion-version: 4` | [Documented]+[Observed] | LangfuseConventions |

## Decision — smallest supported path

**Interactive slice 1: hook-only plugin; `PostInvocation` as trigger + correlation; isolated bounded transcript reader as usage backend; direct REST ingestion per hook invocation.** Headless needs no separate path — hooks fire in `-p` too and its transcripts share the schema; `stream-json` thinking-tokens are a phase-2 optional add-on. Transcript parsing is unavoidable: there is no documented interactive usage source (FR #49 is the migration trigger if it lands).

### Plugin shape
- `plugin.json` (name kebab-case + **version**, `--strict` requirement) + root-level `hooks.json`.
- Hooks registered: `SessionStart` (trace open), `PostInvocation` (generation + usage), `PostToolUse` (tool observation), `Stop` (turn outcome + scores). **No `PreToolUse` in v1** — its missing-`decision`→DENY behavior is a session-breaking risk with no metadata-only payoff (args/timing come from PostToolUse + transcript). `SessionEnd` does not exist.
- Every hook: exit 0 on all paths, stdout = `{}` only (or the documented response), all diagnostics to a plugin-local log, bounded work under the 30 s timeout.

### Identity & dedupe (replay-safe, cross-process)
- Trace = `conversationId` (stable across resume; Langfuse upsert-by-ID makes replays idempotent).
- Generation per model call keyed by **hash(conversationId + record `step_index`)** — `step_index` is monotonic, resume-stable, and shared with the DB; never key on `invocationNum` (resets per turn).
- Tool observation keyed by `toolCall.id` where present, else hash(conversationId + `stepIdx`).
- Duplicate suppression via server-side upsert (deterministic IDs), no local sent-state file (the community plugin's flush-ordering hole).

### Usage semantics
- `usageDetails = {input, output, cacheRead}` from the matched `PLANNER_RESPONSE` record; omit entirely (captureStatus `unavailable`, level WARNING per opencode convention) when the record is absent/late/unparsable or schema-drifted — **unknown never becomes zero**, thinking/cache-write are unknown-by-construction in TUI.
- Model per call from the transcript record (`model`); hook `modelName` only as fallback.

### Ingestion
- `POST /api/public/ingestion`, hand-built batch events, Basic auth, per-hook bounded batch (structurally immune to omp's 4.5 MB cap lesson), 10 s timeout, ≤2 attempts, 207 = per-event final failure, host-redacted error strings. 404/410 ⇒ switch encoder to OTLP (fallback, not default).
- Privacy: metadata-only default; redaction always on (omp redactor + caps); error text treated as content; no prompt/response/args/output in traces.

### Cost
- `usageDetails` always (facts). `costDetails` only when a config pricing override or bundled well-sourced list price resolves, labeled `metadata.pricingSource`; subscription-billed turns carry **no** costDetails. Host cost (none exists) would be diagnostic-only.

### Config
- Env-first (`LANGFUSE_PUBLIC_KEY`+`SECRET_KEY`+`BASE_URL`), else 0600 `~/.config/agy-langfuse/config.json`; **host required, no cloud default**; unconfigured ⇒ hooks stay disabled with a local reason line.

## Gotchas that must survive into implementation

1. `PreToolUse` deny trap (above) — never register it casually; if ever needed, it MUST emit explicit `{"decision":"allow"}`.
2. `--print` swallows a following flag as its prompt (`agy --print --output-format X 'p'` exits 2) — use `--print='p'`.
3. Hook cwd = plugin dir; use `./`-relative commands only.
4. `validate --strict` demands `version`.
5. Transcript reads: bounded tail only; tolerate absent records; `transcriptPath` = `transcript_full.jsonl`.
6. cache_read=0 is not an error state (volatile server cache) — it's a fact, record it; thinking-absence is the only unknown.
7. Denied-by-us tool calls would never reach PostToolUse — irrelevant while PreToolUse is unregistered, but a failure mode to remember.

## Open questions (unprobed; low design risk, verify at implementation canary)

1. Subagent/swarm/background calls: do they fire Pre/PostInvocation or write parent-visible transcripts? (Untested; parent transcripts exclude them today.)
2. Does `PostToolUse` fire on genuine tool failure (only hook-denial was observed to skip it)?
3. `SessionStart` on TUI resume (`-c`) — only `-p` resume tested (no SessionStart).
4. Self-hosted Langfuse server version → confirms legacy ingestion endpoint status (one read-only canary query decides REST vs OTLP default).
5. Is `output_tokens` reasoning-inclusive beyond magnitude inference?
6. `PLUGIN_DATA` persistence for workspace-discovered plugins (not needed by the per-hook-flush design; relevant only if batching ever changes).
7. `transcript_full` vs `transcript` retention/rotation semantics for long sessions (chunks/ dir exists; bounded-tail strategy should tolerate both).
