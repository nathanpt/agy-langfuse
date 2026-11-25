#!/usr/bin/env python3
"""Metadata-only hook for the agy CLI.

Every invocation answers {} on stdout and exits 0. For a recognized event
it also appends one diagnostic line to hooklog.ndjson next to this script:
{"hook": <event>, "ts": <UTC ISO 8601>, "payload": <metadata-only view>}.
The view is an allow-list: prompts, tool arguments, error text, and paths
are never written. Any failure inside the handler is swallowed, so the
hook cannot block, alter, or disturb a session.
"""

import json
import os
import stat
import sys
from datetime import datetime, timezone

EVENTS = ("SessionStart", "PostInvocation", "PostToolUse", "Stop")
LOG_NAME = "hooklog.ndjson"
RESPONSE = b"{}\n"
STDIN_KEEP = 1 << 20      # bytes of stdin held in memory
STDIN_CHUNK = 1 << 16     # read size; the rest is drained, not stored
MAX_STRING = 256          # longer strings are not metadata we know

# Payload keys copied per event, each with the exact type it must have.
COMMON_KEYS = {"conversationId": str, "hookEventName": str, "modelName": str}
EVENT_KEYS = {
    "SessionStart": {},
    "PostInvocation": {"invocationNum": int, "initialNumSteps": int},
    "PostToolUse": {"stepIdx": int},
    "Stop": {"executionNum": int, "terminationReason": str,
             "fullyIdle": bool, "continuationActive": bool},
}


def hidden(text):
    """Marker that keeps the length and drops the content."""
    return "[redacted %dch]" % len(text)


def project(event, payload):
    """Return the metadata-only view of a hook payload."""
    view = {}
    for key, kind in {**COMMON_KEYS, **EVENT_KEYS[event]}.items():
        value = payload.get(key)
        if type(value) is kind and (kind is not str or len(value) <= MAX_STRING):
            view[key] = value

    prompt = payload.get("lastUserInput")
    if type(prompt) is str:
        view["lastUserInput"] = hidden(prompt)

    if event in ("PostToolUse", "Stop"):
        error = payload.get("error")
        if type(error) is str:
            view["error"] = "" if error == "" else hidden(error)

    if event == "PostToolUse":
        call = payload.get("toolCall")
        if type(call) is dict:
            safe = {key: call[key] for key in ("id", "name")
                    if type(call.get(key)) is str and len(call[key]) <= MAX_STRING}
            if "args" in call:
                safe["args"] = "[redacted]"
            if safe:
                view["toolCall"] = safe
    return view


def read_stdin():
    """Return the payload bytes, or None when absent, unreadable, or oversized.

    Bytes past STDIN_KEEP are drained without being stored, so the writer
    always completes and memory stays bounded.
    """
    chunks = []
    kept = 0
    oversized = False
    while True:
        try:
            chunk = os.read(0, STDIN_CHUNK)
        except OSError:
            return None
        if not chunk:
            break
        kept += len(chunk)
        if kept > STDIN_KEEP:
            oversized = True
        else:
            chunks.append(chunk)
    return None if oversized else b"".join(chunks)


def parse(data):
    """Return the payload object, or None when it cannot be trusted."""
    if data is None:
        return None
    try:
        payload = json.loads(data)
    except ValueError:
        return None
    return payload if type(payload) is dict else None


def log_line(event, view):
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f") + "Z"
    return json.dumps({"hook": event, "ts": stamp, "payload": view},
                      sort_keys=True, separators=(",", ":")) + "\n"


def append(line):
    """Best-effort single append; never raises, never blocks."""
    fd = None
    try:
        fd = os.open(LOG_NAME, os.O_WRONLY | os.O_CREAT | os.O_APPEND
                     | os.O_NONBLOCK | os.O_NOFOLLOW, 0o600)
        if stat.S_ISREG(os.fstat(fd).st_mode):
            os.write(fd, line.encode("utf-8"))
    except OSError:
        pass
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass


def handle(argv):
    """Do the handler's work. Failures propagate; main() owns them."""
    if len(argv) != 1 or argv[0] not in EVENTS:
        return
    event = argv[0]
    payload = parse(read_stdin())
    append(log_line(event, None if payload is None else project(event, payload)))


def main():
    try:
        handle(sys.argv[1:])
    except Exception:
        pass
    try:
        os.write(1, RESPONSE)
    except OSError:
        pass


if __name__ == "__main__":
    main()
