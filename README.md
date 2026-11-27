# agy-langfuse

A small, locally installable [Langfuse](https://langfuse.com) tracing plugin for the Google Antigravity CLI (`agy`). It turns interactive `agy` sessions into attributable Langfuse traces — one trace per conversation, one generation per model call with token usage, tool observations, and turn outcomes — without changing how `agy` is used: no shell wrapper, no harness fork, no daemon.

**Status: 0.1.0 released on 2026-11-27 — features 001–010 implemented and verified** (hook-only plugin: passes strict validation, installs into a scratch profile, honors the live hook contract — metadata-only diagnostic log, `{}` on stdout, exit 0, fail-open — and, when Langfuse is configured, exports one metadata-only span per hook into one trace per conversation: each model call's generation with the token usage of its transcript record, unknown when that record cannot be trusted, never zero; each tool call with whether it failed and its step index; each turn ending with the termination reason and execution number agy states, an error ending at level ERROR with one fixed sentence; a conversation resumed with `--conversation <id>` stays in one trace and adds only its new units; a privacy audit (feature-008) that confirmed all of it metadata-only end to end — every field of four live traces, the local logs, the committed fixtures, and the size caps — and fixed the two gaps it found; explicit configuration held by execution (feature-009): no key or endpoint in any file of the repository, an unconfigured hook that leaves a session undisturbed, and both configuration forms proven through the real CLI; and a live canary (feature-010) read back from Langfuse by trace id and by session id: one trace, generations with their usage, tool observations, no cost state, no secret). All ten are proven by `probes/live_gate.py` in sandboxed sessions, live against Langfuse 4.72.0; for the turn outcome, the error path is proven by one payload the gate replays through the installed hook, because agy has not been seen to state an error to a `Stop` hook.

## Install and configure

As verified: `agy` 1.5.16, Python 3 on `PATH` (the hook uses only the standard library; tested with 3.14), and a Langfuse v4 server (tested with a self-hosted 4.72.0) with a project's public and secret keys. Revalidate after an `agy` release — `probes/live_gate.py` is the instrument.

```bash
agy plugin install /path/to/agy-langfuse/plugin
agy plugin list --json        # "agy-langfuse", version 0.1.0, "enabled": true
```

The install is a copy under `~/.gemini/config/plugins/agy-langfuse/`, so a newer checkout takes another `install`. `agy plugin disable agy-langfuse` pauses it without removing it; `agy plugin uninstall agy-langfuse` removes it.

Give the plugin its endpoint and keys in one of two ways. All three environment variables, each set:

```bash
export LANGFUSE_PUBLIC_KEY='<pk-lf-…>'
export LANGFUSE_SECRET_KEY='<sk-lf-…>'
export LANGFUSE_BASE_URL='https://<your-langfuse-host>'
```

or a file only you can read, `~/.config/agy-langfuse/config.json` (under `$XDG_CONFIG_HOME` when that is set):

```bash
mkdir -p ~/.config/agy-langfuse
cat > ~/.config/agy-langfuse/config.json <<'EOF'
{
  "host": "https://<your-langfuse-host>",
  "publicKey": "<pk-lf-…>",
  "secretKey": "<sk-lf-…>"
}
EOF
chmod 600 ~/.config/agy-langfuse/config.json
```

- The environment wins when all three variables are set; otherwise the file is used.
- The host is required and must be an `http` or `https` origin without credentials, a query, or a fragment. There is no default endpoint.
- A file that group or others can read is refused. Other fields in the file are ignored.
- With no configuration, or one it refuses, the hook sends nothing, exits 0, and records why in its log: `unconfigured`, or `bad-config`.

Check a configuration without exporting anything. This is read-only: it reports the server's version and the project the keys open.

```bash
python3 probes/live_gate.py --preflight --langfuse-config ~/.config/agy-langfuse/config.json
```

Then run an `agy` session. Each conversation becomes one trace, `agy-conversation`, whose id is the conversation id: one generation per model call with its token usage, one observation per tool call, one ending per turn. While a configuration is present, each hook takes about 0.5 s longer. The plugin keeps one local file, `hooklog.ndjson`, next to the installed `hook.py` — one metadata-only line per hook, with what became of the export (`"send": {"status": "ok"}`). It is append-only and not rotated.

## Documentation

- `docs/design.md` — goal, prior art, probe requirements, and the first working slice's acceptance criteria.
- `docs/research-findings.md` — what was verified about `agy` 1.5.16 (hooks, payloads, transcript schema, usage semantics), the chosen implementation path, and the gotchas that must survive into code.
- `ARCHITECTURE.md` — the planned component map, boundaries, and invariants.
- `docs/feature-list.json` — the machine-readable feature contract for the first slice.
- `docs/references/` — versioned copies of `agy`'s own bundled plugin/hook docs and sanitized probe fixtures.

## Privacy

Privacy default: metadata only. Prompts, responses, raw tool arguments/outputs, and transcript contents never leave the machine and are never committed as fixtures — probe evidence is sanitized before it lands in this repository.
