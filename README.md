# agy-langfuse

[![Latest release](https://img.shields.io/github/v/release/nathanpt/agy-langfuse?label=release)](https://github.com/nathanpt/agy-langfuse/releases) [![License](https://img.shields.io/github/license/nathanpt/agy-langfuse)](./LICENSE)

> Part of the [Langfuse plugin family](https://github.com/nathanpt/langfuse-plugins) — one tracing plugin per coding agent, sharing one set of conventions.

## What it is

A small, locally installable [Langfuse](https://langfuse.com) tracing plugin for the Google Antigravity CLI (`agy`). It turns interactive `agy` sessions into attributable Langfuse traces — one trace per conversation, one generation per model call with token usage and its prompts, replies, tool calls, and thinking; tool observations with their arguments and results; turn outcomes — without changing how `agy` is used: no shell wrapper, no harness fork, no daemon.

## Install

```bash
agy plugin install /path/to/agy-langfuse/plugin
agy plugin list --json        # "agy-langfuse", version 0.3.0, "enabled": true
```

The install is a copy under `~/.gemini/config/plugins/agy-langfuse/`, so a newer checkout takes another `install`. `agy plugin disable agy-langfuse` pauses it without removing it; `agy plugin uninstall agy-langfuse` removes it.

## Configure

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
- The host is required and must be an `http` or `https` origin without credentials, a query, or a fragment. There is no default endpoint.
- A file that group or others can read is refused. Other fields in the file are ignored.
- With no configuration, or one it refuses, the hook sends nothing, exits 0, and records why in its log: `unconfigured`, or `bad-config`.

Check a configuration without exporting anything. This is read-only: it reports the server's version and the project the keys open.

```bash
python3 probes/live_gate.py --preflight --langfuse-config ~/.config/agy-langfuse/config.json
```

While a configuration is present, each hook takes about 0.5 s longer.

## What gets traced

Each conversation becomes one trace, `agy-conversation`, whose id is the conversation id:

| Unit | One per | Carries |
|---|---|---|
| trace `agy-conversation` | conversation | id = the conversation id; `input` = the first prompt; the session holds that one trace and no other; a conversation resumed with `--conversation` stays in its trace, step indices continuing |
| generation | model call (`PostInvocation`) | the `input`, `output`, and `cacheRead` counters and the model of its transcript record; the context added since the previous model call, and the reply, its tool calls, and its thinking |
| tool observation | tool call (`PostToolUse`) | the call's parsed arguments and its recorded result (a failure's error text), `toolStatus` `ok`/`failed`, and agy's `stepIdx`; a failed call at `level` ERROR |
| turn ending | turn (`Stop`) | `terminationReason` and `executionNum` as agy states them; `level` ERROR when agy states an error |

A model call whose transcript record is missing, late, unreadable, corrupt, or not shaped as expected is still exported — as a warning (`level` WARNING, `captureStatus` unavailable) with no usage at all, never zeros.

## Cost

`prices` in the config file is optional (ADR-0007): USD per **million** tokens for the model slugs your sessions use — `input` and `output` required, `cacheRead` for cached reads. A generation whose usage is fully priced carries its cost (`costDetails`, in USD) labeled `pricingSource: "config"`; a used component without a price means no cost rather than an estimate, so an unpriced model — or an unpriced cache tier — simply shows usage without cost. The environment form carries no prices; subscription-billed models should stay unpriced. Tool observations and turn endings never carry cost.

## Privacy

Full content capture, always on (ADR-0006): everything your sessions say — prompts, replies, tool arguments and results, thinking, error text — goes to the configured Langfuse, cut at 65,536 characters per field and 262,144 per span and marked when cut. Nothing is opt-in; if a session must not reach Langfuse, remove the configuration (an unconfigured hook sends nothing). No key, endpoint, or credential is ever exported, and committed probe fixtures are sanitized before they land in this repository.

The plugin keeps one local file, `hooklog.ndjson`, next to the installed `hook.py` — one metadata-only line per hook, with what became of the export (`"send": {"status": "ok"}`). It is append-only and not rotated, and it holds no text: markers with lengths, never the content.

## Commands

None, by design. The plugin is a hook process outside `agy`: it registers no slash commands and has no CLI, and everything user-facing is the configuration above, the read-only preflight, and the local log.

## Compatibility

As verified: `agy` 1.5.18 (the binary self-updated from 1.5.16 on 2026-11-27; the live gate pins this version and its feature-011 run revalidated the hook contract, transcript schema, and onboarding walk on it), Python 3 on `PATH` (the hook uses only the standard library; tested with 3.14), and a Langfuse v4 server (tested with a self-hosted 4.72.0) with a project's public and secret keys. Revalidate after an `agy` release — `probes/live_gate.py` is the instrument.

### agy-langfuse among its siblings

One family convention holds across all five plugins — one trace per conversation, generations with token usage, tool observations, content captured, cost labeled by provenance — while each plugin lives where its host lives. `agy-langfuse` is the Antigravity member, and the odd one out in an instructive way: it is the only one that runs **outside** the agent.

| | agy-langfuse | omp-langfuse | opencode-langfuse |
|---|---|---|---|
| Lives where | a hook process outside `agy` — stdlib Python, zero dependencies | inside the agent's process — TypeScript on Bun, Langfuse SDK | inside the editor — OpenCode plugin API v2, Langfuse SDK |
| Transport | hand-rolled OTLP/HTTP JSON, one span per hook, at most two identical attempts | Langfuse SDK (pinned 5.9.1) | Langfuse SDK |
| Content | always on — bounded at 64 KiB per field / 256 KiB per span, cut-and-marked | privacy presets + redactor | four privacy presets |
| Cost | only your declared prices; unpriced component ⇒ no estimate | catalog + bundled table + family prefix + registry; missing ⇒ 0 | catalog — labeled `config` / `catalog` / `bundled` |
| Usage source | `agy`'s internal transcript (undocumented, version-pinned) | host lifecycle events | host step events |
| Extras | turn outcomes, resume-safe traces, trace-level content | scores, TTFT, compaction events | scores, trace metadata, ingest self-test command |
| Session modes | interactive TUI and `-p` (fewer events) | OMP sessions | OpenCode sessions |
| Verified by | `live_gate.py` — offline selftest plus a live canary judged by trace id | runtime-verified on one OMP release | verified on OpenCode v2.0.31 |

The matrix reads as a trade: `agy-langfuse` gains independence from the host's process and SDK (and works with a harness that offers no plugin API at all), and pays for it with a per-hook export step, an internal transcript as the usage source, and no in-process conveniences — no slash commands, no presets, no scores yet.

## Troubleshooting

- **No trace appears in Langfuse.** The hook has no configuration or refuses the one it found: it logs `unconfigured` when nothing is set and `bad-config` for a refused one (a file that group or others can read, a host that is not a plain `http`/`https` origin, missing keys). Check a configuration with the read-only preflight above.
- **A generation carries no usage.** agy's transcript record for that call was missing, late, unreadable, corrupt, or not shaped as expected — the generation is exported as a warning without usage, never with zeros.
- **A generation shows usage but no cost.** No declared price covers it: the model, or a used component (for example cached reads), has no entry under `prices`. Usage without cost is the by-design outcome, and the environment form never prices.
- **Content is cut.** Fields are cut at 65,536 characters (262,144 per span) and a cut is marked (`metadata.contentTruncated`), never silent.
- **A session must not reach Langfuse.** Remove the configuration — an unconfigured hook sends nothing and exits 0.
- **`hooklog.ndjson` keeps growing.** By design: it is append-only and not rotated, and holds metadata only.

## Development

No build system and no package manifest: `plugin/` needs none.

```bash
python3 -m unittest discover -s tests
python3 probes/live_gate.py --selftest
agy plugin validate --strict <dir>   # scratch profile; must pass; requires plugin.json with name + version
```

Hook-code changes are additionally verified through the real CLI by the live gate (`python3 probes/live_gate.py --accept-onboarding`), which runs `agy` in a sandboxed session.

Where the design docs live:

- `docs/design.md` — goal, prior art, probe requirements, and the first working slice's acceptance criteria.
- `docs/research-findings.md` — what was verified about `agy` 1.5.16 (hooks, payloads, transcript schema, usage semantics), the chosen implementation path, and the gotchas that must survive into code.
- `ARCHITECTURE.md` — the planned component map, boundaries, and invariants.
- `docs/feature-list.json` — the machine-readable feature contract for the first slice.
- `docs/references/` — versioned copies of `agy`'s own bundled plugin/hook docs and sanitized probe fixtures.

## License

MIT — see [LICENSE](./LICENSE).
