# agy-langfuse

A small, locally installable [Langfuse](https://langfuse.com) tracing plugin for the Google Antigravity CLI (`agy`). It turns interactive `agy` sessions into attributable Langfuse traces — one trace per conversation, one generation per model call with token usage and its prompts, replies, tool calls, and thinking; tool observations with their arguments and results; turn outcomes — without changing how `agy` is used: no shell wrapper, no harness fork, no daemon.

**Status: 0.3.0 released on 2026-11-27, tag `v0.3.0`** — features 001–012 implemented and verified (0.1.0 and 0.2.0 were released the same day; feature-012 added pricing hours later). The hook-only plugin passes strict validation, installs into a scratch profile, honors the live hook contract — metadata-only diagnostic log, `{}` on stdout, exit 0, fail-open — and, when Langfuse is configured, exports one span per hook into one trace per conversation with **full content capture, always on (ADR-0006)**: each model call's generation with the token usage of its transcript record (unknown when that record cannot be trusted, never zero) and its content — the context added since the previous call as input, the reply, its tool calls, and its thinking as output; each tool call with whether it failed, its step index, its arguments, and its result or error text; each turn ending with the termination reason and execution number agy states, the newest reply, and an error ending at level ERROR with the error text agy sent; the first prompt as the trace input. Content is cut at 65,536 characters per field and 262,144 per span and marked when cut; the log stays metadata-only; no key, endpoint, or credential is ever exported. A conversation resumed with `--conversation <id>` stays in one trace and adds only its new units; explicit configuration is held by execution (no key or endpoint in any file of the repository; an unconfigured hook leaves a session undisturbed); and config-declared prices turn trusted usage into labeled cost on generations (ADR-0007). All twelve features are proven by `probes/live_gate.py` in sandboxed sessions against Langfuse 4.72.0, judged by trace id; for the turn outcome, the error path is proven by one payload the gate replays through the installed hook, because agy has not been seen to state an error to a `Stop` hook.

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
  "secretKey": "<sk-lf-…>",
  "prices": {"<model-slug>": {"input": 1.25, "output": 10.0, "cacheRead": 0.31}}
}
EOF
chmod 600 ~/.config/agy-langfuse/config.json
```

- The environment wins when all three variables are set; otherwise the file is used.
- `prices` is optional (ADR-0007): USD per **million** tokens for the model slugs your sessions use — `input` and `output` required, `cacheRead` for cached reads. A generation whose usage is fully priced carries its cost (`costDetails`, in USD) labeled `pricingSource: "config"`; a used component without a price means no cost rather than an estimate, so an unpriced model — or an unpriced cache tier — simply shows usage without cost. The environment form carries no prices; subscription-billed models should stay unpriced.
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

Full content capture, always on (ADR-0006): everything your sessions say — prompts, replies, tool arguments and results, thinking, error text — goes to the configured Langfuse, cut at 65,536 characters per field and 262,144 per span and marked when cut. Nothing is opt-in; if a session must not reach Langfuse, remove the configuration (an unconfigured hook sends nothing). The local log `hooklog.ndjson` stays metadata-only (markers with lengths, never the text), and no key, endpoint, or credential is ever exported. Committed probe fixtures are sanitized before they land in this repository.
