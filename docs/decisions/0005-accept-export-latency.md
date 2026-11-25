# 0005. Accept about 0.5 s per hook for the Langfuse export

**Status:** accepted  **Date:** 2026-11-25

## Context

Each hook that exports a span takes about 0.5 s, and `agy` waits for a hook to exit before it runs the next one: when nothing else lies between two hooks, the second starts 0.50–0.54 s after the first ([Observed], run 2 trace timestamps). The operator asked where the time goes and then decided not to pursue any reduction.

Measured on 2026-11-25 from Portland, read-only:

| Leg | Time | Tier | Evidence |
|---|---|---|---|
| Hook process: interpreter start and imports | 55–60 ms | [Observed] | 5 runs of `plugin/hook.py Stop` with no config → 53, 53, 58, 59, 60 ms; `python3 -c pass` → 29 ms |
| DNS, TCP, and TLS to the Cloudflare edge (Portland, `cf-ray …-PDX`) | 15–20 ms | [Observed] | `curl -w`: TCP 3–8 ms, TLS done at 10–19 ms |
| Edge to the origin (Hetzner `fsn1`, Falkenstein) and back | about 200 ms | [Observed] | Every request has the same first-byte floor: `/` 219 ms, health 206 ms, a 404 206–235 ms, for GET and for POST |
| Langfuse processing the export | about 240 ms | [Inference] | Export 449–472 ms (`send.ms`, 7 samples) minus the floor of about 215 ms |
| Hook wall time as `agy` sees it | 500–532 ms | [Observed] | Live gate runs 1 and 2 |

![Where one hook's 0.5 seconds go](../references/hook-export-latency.svg)

The drawing is `docs/references/hook-export-latency.svg`. It was made with the diagram-design skill in the "Nerd Font Mono" profile and exported with system fonts, so the file makes no network request.

## Decision Drivers

- No daemon and no background helper (hard constraint 5).
- Delivery confirmation: the hook's `send` record says whether Langfuse accepted the span, and the live gate reads it.
- The operator's waiting time: about 1 s at the end of each turn and about 0.5 s after each tool call.

## Considered Options

1. **Keep the synchronous export as it is (chosen).** Full confirmation, bounded, simple. Costs about 0.5 s per hook.
2. **Detached child**: a forked process sends while the hook exits at once. Removes about 0.44 s. Forbidden by hard constraint 5.
3. **Send and do not wait for the answer.** Removes about 0.44 s. Loses the acceptance signal and the retry, and it is unverified that Cloudflare or the origin still process a request whose client is gone.
4. **Move the origin closer** (Hetzner Ashburn or Hillsboro). Saves up to about 200 ms on every request to Langfuse, the web UI included. An infrastructure change outside this project.
5. **A larger or less loaded origin.** Saves up to about 200 ms. Also an infrastructure change outside this project.
6. **Bypass Cloudflare, trim the hook's startup, shorter timeout, fewer retries.** No gain: a direct fresh connection to Germany needs three long round trips, the startup has at most 15 ms to give, and timeouts change only failures.

## Decision

Do not pursue any reduction of the export latency (operator, 2026-11-25). The export stays synchronous: one request per hook, 4 s per attempt, at most two attempts.

## Consequences

- Each hook adds about 0.5 s while Langfuse is configured. A turn pays it once per model call, once per tool call, and once for `Stop`.
- Without a configured endpoint a hook takes 45–60 ms.
- No feature may add a second synchronous network call per hook. A later feature that needs more data puts it on the span it already sends.
- Reopen this decision when the origin moves closer, the origin is upgraded, or the latency is a problem in real use. Then measure again with the commands under Confirmation.

## Confirmation

- `python3 probes/live_gate.py --accept-onboarding --human --langfuse-config <path>` → healthy `slowest_hook_ms` 529 (run 1) and 532 (run 2); broken `slowest_hook_ms` 516 when that scenario still exported (run 1) and 45 when it did not (run 2).
- `send.ms` in the hook log, live run 1: 462, 456, 454, 461, 449, 472, 454 ms.
- `curl -sS -o /dev/null -w '%{time_connect} %{time_appconnect} %{time_starttransfer}\n' -u <keys> <host>/api/public/health` → `0.0037–0.0048  0.0114–0.0152  0.206–0.562` (three runs), and `0.206`, `0.219`, `0.215`, `0.221` for the home page, a 404, and a POST to a missing route.
