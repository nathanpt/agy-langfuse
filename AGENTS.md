Start every reply with "Skipper,". No exceptions.

# AGENTS.md — agy-langfuse

## Part 1 — Project

### What this is

A small, locally installable Langfuse tracing plugin for the Google Antigravity CLI (`agy`). Normal interactive use must stay plain `agy`: no shell wrapper, no harness fork, no change to model or tool behavior. Status: **0.3.0 released on 2026-11-27, tag `v0.3.0`** — all twelve features of `docs/feature-list.json` are implemented and verified (hook skeleton, live hook contract, one Langfuse trace per conversation, token usage per model call, tool status and step index, turn outcome, a resumed conversation that stays in its trace, the local logs, the committed fixtures, and the size caps; explicit configuration held by execution; a live canary judged through the backend by trace id; full content capture; and pricing resolution). Since 2026-11-27 (feature-011, ADR-0006) the export carries **full content**: prompts, replies, tool arguments and results, thinking, and error text — the operator overturned the original metadata-only scope the same day — and since feature-012 (ADR-0007) config-declared prices turn trusted usage into labeled cost on generations. Installed in the operator's live `agy` profile since 2026-11-27, at the operator's explicit request — the one exception to constraint 7; with the operator's config present, every real session exports. See `docs/design.md` (scope + acceptance), `docs/research-findings.md` (verified surface facts, decisions, gotchas), and `PROGRESS.md` (current state and what remains open).

### Quick start / verification

```bash
agy --version                                   # baseline: 1.5.18 (binary self-updated from 1.5.16 on 2026-11-27; revalidated by the live gate run of feature-011)
which agy                                       # /home/<user>/.local/bin/agy
# Plugin code (once it exists) validates/installs in a SCRATCH profile or workspace, never live:
agy plugin validate --strict <dir>              # must pass; requires plugin.json with name + version
agy plugin install <dir>
agy plugin list --json
# Handler contract, committed fixtures, and the repository (137 tests): full-content export (ADR-0006), a metadata-only local log, usage from the transcript, tool status and step, turn outcome, a resumed conversation, `{}` response, fail-open, the configuration rules; the probe fixtures held to the sanitization their README declares; no Langfuse key or endpoint in any file of the tree
python3 -m unittest discover -s tests
# Live gate, offline half: the checks must reject bad evidence; the onboarding walk is replayed
python3 probes/live_gate.py --selftest
# Live gate (gate pins agy 1.5.18; sandbox only; spends about twelve model calls)
python3 probes/live_gate.py --accept-onboarding --human
# Langfuse export, read-only: server version and the project the keys open
python3 probes/live_gate.py --preflight --langfuse-config ~/.config/agy-langfuse/config.json
# Live gate with export: writes four traces to that project — 14 observations (healthy: 11 from the session, 3 warning generations from replayed untrusted records), 3 from the error session (the hook-ended turn's ending and one replayed error ending), 9 from a conversation resumed with --conversation (two launches), and 3 warning generations replayed into a conversation that never had a root; each trace is judged for one trace per session, no cost state, and no secret
python3 probes/live_gate.py --accept-onboarding --human --langfuse-config ~/.config/agy-langfuse/config.json
# The same session configured by environment instead of by the mounted file: one trace of 14 observations
python3 probes/live_gate.py --accept-onboarding --human --scenario healthy --langfuse-config ~/.config/agy-langfuse/config.json --langfuse-env
```

No build system, no package manifest yet. `plugin/` needs none. `.gitignore` covers `__pycache__`; the live gate refuses a bundle that is not exactly three files. Research probe drivers (pty scripting of the TUI) live in `docs/references/probe-artifacts/drive_tui*.py`; the committed gate is `probes/live_gate.py`.

### Hard constraints

1. **Full content on the wire, nothing sensitive anywhere** (ADR-0006, 2026-11-27): traces carry prompts, replies, tool arguments and results, thinking, and error text, each cut at `MAX_CONTENT`/`MAX_CONTENT_TOTAL` and marked when cut. The local log stays metadata-only (markers with lengths); committed fixtures stay sanitized (method: `docs/references/probe-artifacts/README.md`); no key, endpoint, or host path ever reaches a trace, a log, or a fixture.
2. **Unknown usage is never zero**: absent/late/unparsable transcript record ⇒ omit `usageDetails`, never fill zeros. Thinking and cache-write tokens are unknown-by-construction in interactive TUI.
3. **Hooks fail open**: exit 0 on every path; stdout carries only the hook response JSON; bounded work under the 30 s hook timeout.
4. **Never register `PreToolUse`** without emitting an explicit `{"decision":"allow"}` — a missing decision fail-closes to DENY and blocks the user's tool calls (observed live). Default: do not register it at all.
5. No daemon, collector, or background helper. Per-hook bounded flush only.
6. Langfuse endpoint and keys from explicit config only (host required, no cloud default); never commit keys or hard-code endpoints.
7. Probes and plugin installs run in scratch profiles/workspaces only; never modify live `agy` state (`~/.gemini/`, `~/.config/antigravity`).
8. Keep real usage, unknown, and labeled list-price estimates distinct; subscription-billed turns carry no `costDetails`.
9. Research claims carry their evidence tier (Documented / Observed / Assumed) in whatever document states them.

### Routing

- `docs/design.md` — goal, prior art, probe requirements, first-slice acceptance. Read first.
- `docs/research-findings.md` — verified facts, chosen path, gotchas, open questions. Read before implementing anything.
- `ARCHITECTURE.md` — read before changing data flow, boundaries, or the hook surface.
- `docs/feature-list.json` — select exactly one incomplete feature before starting work.
- `docs/decisions/` — read the relevant ADR before changing a decision it constrains; significant new decisions get a new ADR.
- `docs/references/` — `agy` 1.5.16 bundled docs (ground truth for the hook contract) and sanitized probe fixtures (payload/transcript schema samples).
- `PROGRESS.md` — read the current-state/active/blockers/next-move sections at session start.
- `CHANGELOG.md` — add user-visible changes to `## Unreleased` in the same session.

### Completion requirements

Verification is proportional to the boundary: hook-code changes ⇒ `python3 -m unittest discover -s tests`, `agy plugin validate --strict` in a scratch profile, and `python3 probes/live_gate.py --accept-onboarding` (a sandboxed session that exercises the changed hook through the real CLI); ingestion changes ⇒ the same gate with `--langfuse-config <0600 file>`, which queries the Langfuse backend by trace id (CLI exit status is never delivery evidence). Run `python3 probes/live_gate.py --preflight --langfuse-config <file>` first and show the operator the server version and project name before anything is written. A live canary against the real self-hosted Langfuse requires explicit user approval first; the live gate needs the operator's approval for its sandbox onboarding walk, given by `--accept-onboarding`. Finished units record narrative + evidence in `docs/exec-plans/completed/<feature-id>-*.md` and leave one line in `PROGRESS.md`.

## Part 2 — Standard rules (all projects)
<!-- BEGIN STANDARD RULES v1.5 — identical across all projects; do not edit in place -->
### Planning

Before writing code, state the plan abstractly: what the system does, which boundaries the change crosses, what data moves and in which direction, and what would prove the change works. Do not enumerate implementation steps as a substitute for understanding the shape of the problem.

Do not attempt to one-shot a multi-part task; half-finished work left behind is worse than unstarted work.

### Testing

Tests exist to catch regressions, not to raise a coverage number.

- A test added to verify new behavior must fail when that behavior is absent.
- Every test names the behavior or regression it protects, in its name or its
  message.
- Prefer observable-behavior tests; test internal logic, private helpers, or
  framework interaction when they carry a specific correctness risk.
- Do not mock away the behavior under test.

### End-to-end verification

Unit tests are systematically blind to component-boundary defects: interface mismatches, state propagation, resource lifecycle, and environment differences all survive a green unit suite.

Run the checks the project defines for the change: unit, then integration, then end-to-end through the real system when the change crosses a component or user-visible boundary.

Record the exact command and the observed result. "Should work" is not evidence.

### Invariants and boundaries

- Control boundaries, data shapes, and dependency direction; leave the internals
  to the implementer.
- Parse data at the boundary. Never build on a guessed shape from an external
  system, an untyped payload, or a library's undocumented behavior.
- Encode mechanically checkable invariants in tests or lint rules, with
  actionable failure messages.
- Follow the best pattern already in the repository, not merely the nearest one.
  Agents copy whatever they see first, including the bad example.

### Change discipline

- Before adding code or scaffolding, inspect the relevant paths and ask whether
  the requested outcome can be met by deleting, reusing, configuring, or
  extending something already present.
- Check existing implementations, platform facilities, standard-library
  functions, and installed dependencies before adding new code or dependencies.
- Implement the smallest complete change that satisfies the requirement. Do not
  add speculative abstractions, generality, files, or configuration.
- Do not reduce validation, error handling, security checks, accessibility,
  tests, observability, or readability merely to reduce lines.

### Session discipline

- Start by reading `PROGRESS.md` — the active-work, blockers, verification-status,
  and next-move sections, not the whole file — then the recent git log. Reading
  the entire file wastes context; read the sections that decide what to do now.
- Then run the baseline checks; if they fail, repair or report the broken baseline
  before starting feature work. Do not begin by writing code.
- Work on one bounded unit at a time, selected from the feature list when the
  project has one.
- Only a passing verification moves a feature to done. Never weaken acceptance
  criteria or delete a test to make progress look better.
- At handoff, record what changed, the verification results, and what is
  unfinished in the progress file; a finished unit leaves one line there and its
  detail in `docs/exec-plans/completed/`. Commit only when the project workflow or
  the user asks for it.
- Before handoff, list what the change made untrue and update every document
  that describes it — module maps, invariants, contracts, verification
  baselines. A routed document must never describe retired behavior or a
  superseded baseline.
- If `CHANGELOG.md` exists, add each user-visible change to `## Unreleased`
  under Added, Changed, or Fixed in the same session. Set versions and dates
  only at release; never edit an entry that has shipped.

### Verification errors

Failure reports state what failed, its impact, and either a known fix or the next
diagnostic step. Label uncertain causes rather than inventing a remedy.

### Technical explanations

Start with the answer in plain English. For hard concepts, explain how the pieces connect, in the order they happen. Use a concrete example or contrast when it helps.

Prefer active voice and one main point per sentence. Define unfamiliar terms once and use them consistently. Keep exact technical terms, identifiers, and conditions. Do not cut a necessary explanation to meet a word limit.

Use headings, bullets, and code blocks when they make the answer easier to scan. Number steps when order matters. When reporting verification, show the exact command and its observed result. Distinguish what was run, what remains unverified, and what you recommend running next.

### Completion

Never report work as complete, done, passing, or shipped on the strength of code
that was not executed. Distinguish implemented from verified. Report complete or
passing only when the applicable required checks have run and passed; otherwise
state what remains unverified and what evidence would close it.

End any turn that reports on long-running or delegated work with a short status: **Goal**, **Done**, **Next**, **Docs**, **Needs you** (or "nothing"). **Done** states where the commits landed: on the trunk, naming the direct commit or merge sha; on an unmerged branch, naming the branch and sha; or uncommitted. **Docs** names the routed documents this change updated, or states that no routed document describes it.

### Instruction hygiene

Keep AGENTS.md a short router to topic documents: check the combined Part 1 and
Part 2 against the roughly 200-line budget, with hard constraints under 15.

- A new rule goes into a topic document unless it is a genuine red line.
- Do not restate what the code, types, or config already say.
<!-- END STANDARD RULES -->
