# feature-001 — Installable hook skeleton (completed 2026-11-24)

## What shipped

- `plugin/plugin.json` — `{"name":"agy-langfuse","version":"0.1.0"}`. No logo/assets (strict validation reports the missing logo as a note, matching the reference plugin).
- `plugin/hooks.json` — single top-level group `agy-langfuse`; `SessionStart`, `PostInvocation`, `Stop` as flat one-handler arrays; `PostToolUse` as one `{"matcher":"*","hooks":[...]}` group. Each handler: `{"type":"command","command":"./hook.py <event>","timeout":10}` with a plugin-relative command. `PreToolUse`, `PreInvocation`, `SessionEnd` are not registered (ADR-0003).
- `plugin/hook.py` — executable, stdlib-only. Accepts exactly one positional argument among the four event names; anything else appends nothing. Stdin is ignored entirely. For a valid event it appends one UTF-8 line `{"hook":"<event>"}` + LF to `hooklog.ndjson` in the hook working directory (the plugin dir) via a single `os.write` on a descriptor opened `O_WRONLY|O_CREAT|O_APPEND|O_NONBLOCK|O_NOFOLLOW`, mode `0o600`, with an `S_ISREG(fstat)` check; the descriptor is always closed and every `OSError` is swallowed. It always finishes with one `os.write(1, b"{}\n")` (OSError swallowed) and writes nothing to stderr.

## Verification (commands and observed results)

Execution baseline rechecked before implementation: `main` at `dfc8344`, clean status, `agy --version` → 1.5.16, `/usr/bin/python3`, `/usr/bin/bwrap`, `timeout` present.

1. **Baseline gate.** bwrap-sandboxed (`--ro-bind /`, private scratch HOME, `--unshare-net`) `agy plugin validate --strict docs/references/probe-artifacts/plugin` → `Validation passed`, exit 0.
2. **Command smoke.** For each of the four events with synthetic stdin (`{"lastUserInput":"synthetic-no-log"}`): returncode 0, stdout exactly `{}\n`, stderr empty; `hooklog.ndjson` then contained exactly the four events, one JSON object per line. Unknown argument (`Unexpected`, malformed stdin) → same stdout contract, nothing appended. A FIFO named `hooklog.ndjson` (no reader) → no hang, `{}` still returned.
3. **Validation + install + list.** `agy plugin validate --strict plugin` → `Validation passed` (logo note only), exit 0. `agy plugin install plugin` → `[ok] agy-langfuse … hooks: 1 installed (agy-langfuse)`, installed to `<scratch-home>/.gemini/config/plugins/agy-langfuse`, exit 0. `agy plugin list --json` → exactly one object with `name: "agy-langfuse"`, `version: "0.1.0"`, `enabled: true`, `path` equal to the installed directory, `hooks: ["agy-langfuse"]` (list reports hook-group names, not event names).
4. **Live one-turn gate.** bwrap scratch profile (HOME inside the sandbox; CLI data dir and credential dir private tmpfs mounts; the two real auth files read-only mounted; provider network only), installed bundle, one interactive TUI turn: probe prompt → `read_file` of `probe-target.txt` → reply `probe-ok`; `/quit` → exit 0. Installed `hooklog.ndjson` after the turn: 5 lines, each exactly `{"hook":"<name>"}`; names = `SessionStart`, `PostInvocation` (×2), `PostToolUse`, `Stop`.

## Deviations and decisions (operator-approved)

- This host has no display server, so the plan's "real terminal" run used the repository's established pty-driver pattern (as in `docs/references/probe-artifacts/drive_tui*.py`) against the same bwrap command from the plan. Raw TUI render stayed in scratch storage; only sanitized verdicts are recorded.
- The scratch profile stops at agy 1.5.16 first-run onboarding (theme screen → Terms of Service & data-use consent → workspace trust). The operator approved completing onboarding inside the sandbox only, with the Google data-collection checkbox **unchecked**; workspace trust was accepted for the synthetic scratch workspace (a tmp dir created for this probe containing only `probe-target.txt`). Live `~/.gemini` and `~/.config/antigravity` were never modified.
- The plan's tmpfs mounts on the sandbox data/credential directories make onboarding state ephemeral by construction (a killed or cleanly-exited session leaves nothing), so onboarding and the probe turn run in one session.
- Hook-contract observations that shaped the gate: hooks do not fire during onboarding screens (no log lines before the turn); the assistant message paints asynchronously after the `Stop` hook fires, so reply verification runs after the quit drain; agy 1.5.16 emitted two `PostInvocation` hooks for the single-tool turn (repeats allowed by the acceptance criteria).

## Not included

No Langfuse request, transcript read, configuration, or payload capture — that is feature-002+ scope. The scratch-only pty drivers are intentionally uncommitted; the feature-list steps for this feature need no committed probe driver.
