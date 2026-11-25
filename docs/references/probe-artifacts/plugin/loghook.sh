#!/bin/sh
# Probe hook: append one NDJSON line per invocation. Fail-open: always exit 0,
# stdout carries only the valid hook response JSON.
HOOK="$1"
LOG="${HOOKLOG:-/tmp/agy-probe-tui/hooklog.ndjson}"
RESP='{}'
case "$HOOK" in
  PreToolUse) RESP='{"decision":"allow"}' ;;  # missing decision fail-closes to DENY
esac
[ $# -ge 2 ] && RESP="$2"

payload=$(cat 2>/dev/null || true)
ts=$(date -u +%Y-%m-%dT%H:%M:%S.%NZ 2>/dev/null || date -u +%Y-%m-%dT%H:%M:%SZ)

line=$(printf '%s' "$payload" | jq -c --arg h "$HOOK" --arg ts "$ts" \
  '{hook: $h, ts: $ts, payload: .}' 2>/dev/null)
if [ -z "$line" ]; then
  line=$(printf '{"hook":"%s","ts":"%s","payload":null,"parse_error":true}' "$HOOK" "$ts")
fi

# Serialize writes in case a background/aux call fires hooks concurrently.
( flock 9
  printf '%s\n' "$line" >>"$LOG"
) 9>>"$LOG.lock" 2>/dev/null || printf '%s\n' "$line" >>"$LOG"

printf '%s\n' "$RESP"
exit 0
