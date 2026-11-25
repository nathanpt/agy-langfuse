#!/usr/bin/env python3
"""Metadata-only no-op hook for the agy CLI.

Ignores stdin entirely (no parsing, no transcript access, no payload
logging), appends one diagnostic line to hooklog.ndjson next to this
script, and always answers agy with {} on stdout. Every failure in the
diagnostic append is swallowed so the hook never blocks or fails a turn.
"""

import os
import stat
import sys

EVENTS = ("SessionStart", "PostInvocation", "PostToolUse", "Stop")


def append_diag(event: str) -> None:
    """Best-effort append of {"hook": event}; never raises, never blocks."""
    fd = None
    try:
        fd = os.open(
            "hooklog.ndjson",
            os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NONBLOCK | os.O_NOFOLLOW,
            0o600,
        )
        if stat.S_ISREG(os.fstat(fd).st_mode):
            os.write(fd, ('{"hook":"%s"}\n' % event).encode("utf-8"))
    except OSError:
        pass
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass


def main() -> None:
    if len(sys.argv) == 2 and sys.argv[1] in EVENTS:
        append_diag(sys.argv[1])
    try:
        os.write(1, b"{}\n")
    except OSError:
        pass


if __name__ == "__main__":
    main()
