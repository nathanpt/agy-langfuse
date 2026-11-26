# Research findings — Antigravity CLI extension surface, usage data, Langfuse ingestion

**Status:** Research phase complete (2026-11-24). Six subagent investigations + live probes on `agy` 1.5.16 (installed = upstream latest, zero drift). Probe artifacts: sanitized copies preserved in `docs/references/probe-artifacts/` (originals in `/tmp/agy-probe-tui/` and `/tmp/agy-probe-headless/` are perishable). The TUI probes' conversations are in the live agy profile [Observed 2026-11-25; last row of the facts table]. Full reports in session transcripts (`agent://SurfaceInventory`, `agent://UsageSources`, `agent://LiveHookProbe`, `agent://PriorArtPlugin`, `agent://LangfuseConventions`, `agent://HeadlessProbe`).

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
| Langfuse `/api/public/ingestion` deprecated in v4 (OTLP replaces it). omp's REST fallback worked against the server when it ran 3.203.3; not re-tested on 4.72.0. OTLP obligations: trace attrs on every span, opt-in filterable metadata, no scores, root span required, `x-langfuse-ingestion-version: 4` | [Documented]+[Observed] | LangfuseConventions, `omp-langfuse/AGENTS.md` |
| Self-hosted Langfuse runs v4.72.0 | [Observed] `GET /api/public/health` → version 4.72.0 through `probes/live_gate.py --preflight`, 2026-11-25; [Documented] deploy config `~/langfuse-hetzner/docker-compose.yml:63` | preflight, deploy config |
| On self-hosted v4: OTLP over HTTP (`JSON` or protobuf) at `/api/public/otel/v1/traces` is the supported trace path, real time with `x-langfuse-ingestion-version: 4`; legacy trace/observation events are "Unsupported — Deprecated" and rejected in `events_only` write mode; legacy reads are deprecated in favor of `GET /api/public/v2/observations`; `score-create` events stay supported | [Documented] | Langfuse "Versions & Compatibility", "OpenTelemetry", "Public API" pages, fetched 2026-11-24 |
| The operator's server is **not** in a v4 write mode: `GET /api/public/v2/observations` answers 404 "The observations v2 API is only available in a Langfuse v4 write mode", while the legacy reads `GET /api/public/traces/{id}` and `GET /api/public/traces` answer 200. OTLP JSON export is accepted there: 2xx, no rejected spans, first attempt | [Observed] 2026-11-25 on 4.72.0, project dev1 | live gate runs, `docs/exec-plans/completed/feature-003-langfuse-trace.md` |
| Langfuse v4 observations are immutable: a re-sent id is not reliably deduplicated (different start time ⇒ duplicate; same start time ⇒ an arbitrary version is kept) | [Documented] | Langfuse "How to update traces, observations, and scores", fetched 2026-11-24 |
| What the legacy trace read returns for this plugin's spans: trace `name` = `langfuse.trace.name`, trace `sessionId` = `langfuse.session.id`; observations typed `AGENT` / `GENERATION` / `TOOL` / `SPAN` with `parentObservationId` naming the root; `input` and `output` null; the raw `langfuse.*` attributes also kept in `metadata.attributes`; `resourceAttributes.service.name` and `scope.name` set | [Observed] | same |
| The ingress before the server answered 403 to Python's default User-Agent (measured on the older server 3.203.3); 403 means proxy or WAF, 401 means bad credentials | [Observed] | `omp-langfuse/AGENTS.md:130-153` |
| `Stop.executionNum` is 0 at every observed Stop in every turn; `toolCall.id` is identical in Pre and PostToolUse; `initialNumSteps` is conversation-global (1, 3, 5, 7); one captured hook payload had no `conversationId` | [Observed] | `docs/references/probe-artifacts/hooklog.ndjson` |
| A hook with an export takes 500–532 ms of wall time in `agy`, and `agy` waits for a hook to exit before it runs the next one (consecutive hooks start 0.50–0.54 s apart); a hook without an export takes 45 ms | [Observed] | live gate runs 1–2, `docs/exec-plans/completed/feature-003-langfuse-trace.md` |
| Where the 0.5 s goes: hook start 55–60 ms; DNS + TCP + TLS to the Cloudflare edge 15–20 ms; edge to the origin and back about 200 ms, the same first-byte floor for every request; Langfuse processing about 240 ms | [Observed]; the 240 ms is [Inference] | curl timings 2026-11-25, `docs/references/hook-export-latency.svg`, ADR-0005 |
| The operator's Langfuse is behind Cloudflare (the answering edge is `PDX`, 3–8 ms away); the origin is a Hetzner CX23 in `fsn1`; it is not a Tailscale peer | [Observed] response headers and timings; [Documented] deploy config | `curl -v`, `~/langfuse-hetzner/README.md` |
| The operator accepts the export latency; no time improvement is to be pursued | decision | `docs/decisions/0005-accept-export-latency.md` |
| Langfuse v4.72.0 accepts `langfuse.observation.usage_details` only as a **JSON-string** attribute that holds a plain object; a value of any other type is logged as a bad attribute and not used. `langfuse.observation.level` takes `WARNING`; `langfuse.observation.metadata.<key>` becomes a first-level observation metadata key | [Documented], source at tag v4.72.0 | `OtelIngestionProcessor.ts`: `parseJsonObjectAttribute`, `extractMetadata`, `OBSERVATION_LEVEL_ALIASES` |
| On the legacy trace read a generation's `usageDetails` holds what was sent plus `total = input + output + cacheRead`; its `usage` is `{input, output, total}` with that total, `promptTokens` = input, `completionTokens` = output, `totalTokens` = that total; `calculatedTotalUsage` is `null` | [Observed] 2026-11-25 on 4.72.0, project dev1 | independent `GET /api/public/traces/dc9315696e8a437c8ae7422b5ba655ce`; `docs/exec-plans/completed/feature-004-model-call-usage.md` |
| The legacy read returns zeros — `usage {input 0, output 0, total 0}`, `*Tokens 0` — for every observation without usage, and `usageDetails: {}`. "Never zeros" is judged on `usageDetails` only | [Observed] 2026-11-25 | same, and rows already in dev1 |
| `langfuse.observation.metadata.captureStatus` arrives as a first-level `metadata.captureStatus` and is not repeated under `metadata.attributes`; `langfuse.observation.level = WARNING` arrives as `level: WARNING` | [Observed] 2026-11-25 | same |
| In the gate's two sessions the first model call of a conversation had `cache_read_tokens 0` and the later calls 8,280–8,460; 6 of 6 `PostInvocation` hooks found the `DONE PLANNER_RESPONSE` record of their own `initialNumSteps` on the first read | [Observed] | live gate runs 2026-11-25, `docs/exec-plans/completed/feature-004-model-call-usage.md` |
| Hook wall time since feature-004: 51 ms without an export (45 ms before); exporting hooks started 0.48–0.57 s after the hook before them; one hook of one session took 896 ms | [Observed]; the cause of the 896 ms is not established | same |
| `PostToolUse` fires on a genuine tool failure (3 of 3 sandboxed sessions): its `error` is a non-empty string, where a successful call carries `error: ""`. The transcript record at that `stepIdx` is `source MODEL`, `type GENERIC`, `status ERROR`, with an `error` field; a successful call's record is `status DONE` without one | [Observed] 2026-11-25 | live gate runs, `docs/exec-plans/completed/feature-005-tool-observations.md` |
| Langfuse's legacy trace read returns a `langfuse.observation.metadata.<key>` value that is a JSON number as a number: `stepIdx` is sent as `"4"` and read back as `4`. A word stays a string. The prefixed attributes become first-level `metadata` keys and are not repeated under `metadata.attributes`; `metadata` also holds `resourceAttributes` and `scope` | [Observed] 2026-11-25 on 4.72.0, project dev1 | independent `GET /api/public/traces/eb7e8e1cf9874d06af4bebbabc902846`; `docs/exec-plans/completed/feature-005-tool-observations.md` |
| Hook wall time since feature-005 is unchanged: 50–51 ms without an export; the slowest hook with one took 529–534 ms | [Observed] | live gate runs, `docs/exec-plans/completed/feature-005-tool-observations.md` |
| The three TUI probe conversations of 2026-11-24 (`ecf7580a…`, `23adfb0b…`, `ff976ecf…`) exist in the live agy profile under `conversations/` and `brain/`: those probes ran under the real home for auth. The live gate's sandboxed sessions are not there (five ids checked) | [Observed] 2026-11-25 | listing of the live profile, ids only |

## Decision — smallest supported path

**Interactive slice 1: hook-only plugin; `PostInvocation` as trigger + correlation; isolated bounded transcript reader as usage backend; one OpenTelemetry span exported per hook invocation over OTLP/HTTP (ADR-0004).** Headless needs no separate path — hooks fire in `-p` too and its transcripts share the schema; `stream-json` thinking-tokens are a phase-2 optional add-on. Transcript parsing is unavoidable: there is no documented interactive usage source (FR #49 is the migration trigger if it lands).

### Plugin shape
- `plugin.json` (name kebab-case + **version**, `--strict` requirement) + root-level `hooks.json`.
- Hooks registered: `SessionStart` (trace open), `PostInvocation` (generation + usage), `PostToolUse` (tool observation), `Stop` (turn outcome + scores). **No `PreToolUse` in v1** — its missing-`decision`→DENY behavior is a session-breaking risk with no metadata-only payoff (args/timing come from PostToolUse + transcript). `SessionEnd` does not exist.
- Every hook: exit 0 on all paths, stdout = `{}` only (or the documented response), all diagnostics to a plugin-local log, bounded work under the 30 s timeout.

### Identity & no duplicates (replay-safe, cross-process)
- Trace = `conversationId` as UUID hex (OTLP trace ids are 16 bytes); `langfuse.session.id` = `conversationId` on every span.
- Root span `agy-conversation` from `SessionStart`; every later span names it as parent. No span is ever re-sent by a later hook.
- Model-call span keyed by **hash(conversationId + `initialNumSteps`)** — the same number as the record's `step_index`; it is monotonic, resume-stable, and shared with the DB. Never key on `invocationNum` (resets per turn).
- Tool span keyed by `toolCall.id` where present, else hash(conversationId + `stepIdx`). `Stop` has no stable key, so its span id is random.
- Langfuse v4 does not deduplicate: each hook builds its span once (ids and timestamps fixed) and only repeats the delivery, with identical bytes. No local sent-state file (the community plugin's flush-ordering hole).

### Usage semantics
- `usageDetails = {input, output, cacheRead}` from the matched `PLANNER_RESPONSE` record; omit entirely (captureStatus `unavailable`, level WARNING per opencode convention) when the record is absent/late/unparsable or schema-drifted — **unknown never becomes zero**, thinking/cache-write are unknown-by-construction in TUI. Implemented in feature-004: the counters travel as `langfuse.observation.usage_details` (a JSON string), the unknown state as `langfuse.observation.level = WARNING` plus `langfuse.observation.metadata.captureStatus = unavailable`; the reader takes the last 4 MiB of the transcript.
- Model per call from the transcript record (`model`); hook `modelName` only as fallback.

### Ingestion
- `POST {host}/api/public/otel/v1/traces`, one span in OTLP/HTTP JSON, Basic auth, `x-langfuse-ingestion-version: 4`, explicit `User-Agent`, system CA check. 4 s per attempt, ≤2 attempts with identical bytes (under the 10 s registered hook timeout), no retry after 2xx, 4xx, or a certificate failure, 2xx with `partialSuccess.rejectedSpans` counts as a failure. The log records a fixed status word only.
- Privacy: metadata-only default; redaction always on (omp redactor + caps); error text treated as content; no prompt/response/args/output in traces.

### Cost
- `usageDetails` always (facts). `costDetails` only when a config pricing override or bundled well-sourced list price resolves, labeled `metadata.pricingSource`; subscription-billed turns carry **no** costDetails. Host cost (none exists) would be diagnostic-only.

### Config
- Env-first (`LANGFUSE_PUBLIC_KEY`+`SECRET_KEY`+`BASE_URL`, all three), else 0600 `~/.config/agy-langfuse/config.json` (`host`, `publicKey`, `secretKey`: the shape `opencode-langfuse` uses); **host required, no cloud default**; a file readable by group or others is refused; unconfigured ⇒ the hook opens no connection and logs the reason.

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
2. ~~Does `PostToolUse` fire on genuine tool failure~~ — resolved 2026-11-25: it fires, with a non-empty `error` (feature-005). Hook-denied calls remain the only kind never seen to reach it.
3. `SessionStart` on TUI resume (`-c`) — only `-p` resume tested (no SessionStart).
4. ~~Self-hosted Langfuse server version~~ — resolved 2026-11-25: the running server is 4.72.0 and is not in a v4 write mode (v2 reads refused with 404, legacy reads served). OTLP is the path (ADR-0004). Whether legacy *writes* are accepted there is not tested; nothing in this plugin sends them. If the server moves to a v4 write mode, the legacy reads retire and the gate's v2 read takes over.
5. Is `output_tokens` reasoning-inclusive beyond magnitude inference?
6. `PLUGIN_DATA` persistence for workspace-discovered plugins (not needed by the per-hook-flush design; relevant only if batching ever changes).
7. `transcript_full` vs `transcript` retention/rotation semantics for long sessions (chunks/ dir exists; bounded-tail strategy should tolerate both).
