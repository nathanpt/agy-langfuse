# agy-langfuse

A small, locally installable [Langfuse](https://langfuse.com) tracing plugin for the Google Antigravity CLI (`agy`). It turns interactive `agy` sessions into attributable Langfuse traces — one trace per conversation, one generation per model call with token usage, tool observations, and turn outcomes — without changing how `agy` is used: no shell wrapper, no harness fork, no daemon.

**Status: features 001–008 implemented and verified** (hook-only plugin: passes strict validation, installs into a scratch profile, honors the live hook contract — metadata-only diagnostic log, `{}` on stdout, exit 0, fail-open — and, when Langfuse is configured, exports one metadata-only span per hook into one trace per conversation: each model call's generation with the token usage of its transcript record, unknown when that record cannot be trusted, never zero; each tool call with whether it failed and its step index; each turn ending with the termination reason and execution number agy states, an error ending at level ERROR with one fixed sentence; a conversation resumed with `--conversation <id>` stays in one trace and adds only its new units; and a privacy audit (feature-008) that confirmed all of it metadata-only end to end — every field of four live traces, the local logs, the committed fixtures, and the size caps — and fixed the two gaps it found). All eight are proven by `probes/live_gate.py` in sandboxed sessions, live against Langfuse 4.72.0; for the turn outcome, the error path is proven by one payload the gate replays through the installed hook, because agy has not been seen to state an error to a `Stop` hook.

- `docs/design.md` — goal, prior art, probe requirements, and the first working slice's acceptance criteria.
- `docs/research-findings.md` — what was verified about `agy` 1.5.16 (hooks, payloads, transcript schema, usage semantics), the chosen implementation path, and the gotchas that must survive into code.
- `ARCHITECTURE.md` — the planned component map, boundaries, and invariants.
- `docs/feature-list.json` — the machine-readable feature contract for the first slice.
- `docs/references/` — versioned copies of `agy`'s own bundled plugin/hook docs and sanitized probe fixtures.

Privacy default: metadata only. Prompts, responses, raw tool arguments/outputs, and transcript contents never leave the machine and are never committed as fixtures — probe evidence is sanitized before it lands in this repository.
