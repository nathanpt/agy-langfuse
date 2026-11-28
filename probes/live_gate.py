#!/usr/bin/env python3
"""Live gate for the agy-langfuse hook contract.

Runs agy 1.5.16 in a throwaway bwrap sandbox with the plugin installed,
drives the TUI over a pty, and checks what unit tests cannot see: hooks
dispatched by the real CLI, the metadata-only plugin log, each hook's
stdout, exit code, and wall time (recorded by an interpreter tap), and
fail-open behavior when the handler is broken.

A healthy session is three turns. The last two are read_file calls, one on
a file that exists and one on a file that does not, so each tool
observation is checked: the status agy states for the call, and its step
index, which must name the call's own record in the transcript. Every model
call's logged usage must equal the transcript record with the same step
index. Then the gate runs the installed hook once per transcript record it
must not trust (absent, corrupt, drifted): the usage must come out unknown,
never zero.

Each Stop must record what agy states about the ending — the termination
reason and the execution number — and an ending that agy states as an
error must be exported at level ERROR with one fixed sentence, never the
error text.

An error session is one turn that the gate ends with an injected error: a
second plugin, installed only in that scenario's scratch profile, answers
the first PostInvocation as documented for that (an injected errorMessage
plus "terminate"), and on Stop keeps what agy stated. agy shows the
message but tells the Stop hooks only TERMINAL_CUSTOM_HOOK, with no
error, so the hook must record that ending unflagged. The error path
itself is then replayed: the gate runs the installed hook once on a Stop
payload it writes, with the reason ERROR and an error text it knows, and
that ending must come back flagged, with the fixed sentence, and without
the text.

A resume is two agy launches on one scratch profile. The first opens a
conversation with one turn that calls a tool; the second resumes it with
--conversation <id> and runs another turn that calls the tool again, so
every kind of unit is exported from a resumed session. The resumed turn
must stay in the conversation: the same conversation id, step indices that
continue, one ending, and no unit of the first session logged again — the
hook builds one span per hook run, so a second run for the same unit would
export it twice.
With Langfuse the trace is read after each launch: every row of the first
read must still be there as it was, and the rows added must be exactly the
resumed turn's. A conversation that began untraced is replayed: three
generations whose root was never exported must still be found in a trace of
their own, by trace id, session id, and trace name.

The gate reads the repository and writes only under a scratch directory
in /tmp. The live agy profile is never modified: HOME points into the
sandbox and the two auth files are read-only mounts. The sandbox's agy
profile directory is a scratch bind mount, so the session's transcript
outlives agy for the checks; it is deleted with the scratch tree.

  --selftest                 offline: prove the checks reject bad evidence
  --accept-onboarding        required for live runs; walks agy's first-run
                             screens in the sandbox, data collection off
  --scenario healthy|broken|error|resume  default: all four
  --keep                     keep the scratch tree after the run
  --human                    one line per check, next to the JSON
  --langfuse-config PATH     a 0600 file {host, publicKey, secretKey}. It is
                             mounted read-only into the sandbox, never copied
                             or printed; the healthy session must then be in
                             Langfuse, found by trace id (Observations API v2,
                             or the legacy trace read where the server has no
                             v4 write mode), with each generation's usage, each
                             tool call's status and step index, each untrusted
                             generation's warning, and each turn ending's reason;
                             the session must hold that trace alone, no row may
                             carry cost details or a pricing source, and no
                             document read may repeat the configured host or keys;
                             the error session must be there too, its ending at
                             level ERROR; the resumed conversation must be one
                             trace that grew only by its resumed turn. The
                             broken session sends nothing
  --langfuse-env            with --langfuse-config: the same file is handed
                             to agy as the three LANGFUSE_* variables instead
                             of being mounted where the hook reads it, so the
                             sessions prove that a hook finds a configuration
                             carried in agy's own environment
  --preflight                with --langfuse-config: read-only server version,
                             project name, and read path, then stop
"""

import argparse
import difflib
import fcntl
import hashlib
import importlib.util
import json
import os
import pty
import re
import select
import shutil
import signal
import stat
import struct
import subprocess
import sys
import tempfile
import termios
import time
import uuid
from collections import Counter
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path

AGY_VERSION = "1.5.18"   # the installed binary; revalidated live by every gate run
PLUGIN_NAME = "agy-langfuse"
BUNDLE = ("hook.py", "hooks.json", "plugin.json")
EVENTS = ("SessionStart", "PostInvocation", "PostToolUse", "Stop")
LOG_NAME = "hooklog.ndjson"
LINE_KEYS = {"hook", "ts", "payload", "send"}
# A PostInvocation line also carries "usage": the counters and the model of
# the transcript record with the same step index, or status "unavailable"
# with a reason. Unknown is never filled in as zero. A PostToolUse line
# carries "tool": whether the call failed, as its payload's error field states.
# A Stop line carries "stop": whether agy ended the execution with an error.
EXTRA_KEYS = {"PostInvocation": {"usage"}, "PostToolUse": {"tool"}, "Stop": {"stop"}}
COMMON_KEYS = {"conversationId", "hookEventName", "modelName", "lastUserInput"}
ALLOWED = {
    "SessionStart": COMMON_KEYS,
    "PostInvocation": COMMON_KEYS | {"invocationNum", "initialNumSteps"},
    "PostToolUse": COMMON_KEYS | {"stepIdx", "toolCall", "error"},
    "Stop": COMMON_KEYS | {"executionNum", "terminationReason", "fullyIdle",
                           "continuationActive", "error"},
}
TOOL_CALL_KEYS = {"id", "name", "args"}
MARKER = re.compile(r"^(\[redacted \d+ch\]|\[redacted\]|)$")
HIDDEN = re.compile(r"\[redacted [1-9]\d*ch\]")   # the marker of a non-empty text

TURN_PLAIN = ('Reply with exactly the word "alpha", a hyphen, and the word "one", '
              "with no spaces. Do not use any tools.")
REPLY_PLAIN = b"alpha-one"
TURN_TOOL = ("Use read_file to read probe-target.txt in the current directory, then "
             "reply with its single word. Do not use run_command or write any files.")
REPLY_TOOL = b"probe-ok"
TURN_FAIL = ('Use read_file to read probe-missing.txt in the current directory, then '
             'reply with exactly the word "probe", a hyphen, and the word "miss", with no '
             "spaces. Do not use run_command or write any files.")
REPLY_FAIL = b"probe-miss"
TURN_RESUME = ("Use read_file to read probe-target.txt in the current directory, then "
               'reply with exactly the word "probe", a hyphen, and the word "again", with no '
               "spaces. Do not use run_command or write any files.")
REPLY_RESUME = b"probe-again"

# The turns of each scenario, as (prompt, expected reply).
TURNS = {"healthy": [(TURN_PLAIN, REPLY_PLAIN), (TURN_TOOL, REPLY_TOOL), (TURN_FAIL, REPLY_FAIL)],
         "broken": [(TURN_TOOL, REPLY_TOOL)],    # one turn with a tool call: all four events
         "error": [(TURN_PLAIN, REPLY_PLAIN)],   # one turn, which the injector ends with an error
         # two launches on one profile: a new conversation, then the same one resumed
         "resume": [(TURN_TOOL, REPLY_TOOL), (TURN_RESUME, REPLY_RESUME)]}

# Prompt, reply, and file-content words: none may appear in the plugin log
# or in Langfuse. The missing file's name is in the failed call's arguments
# and in its error text, so it would show if either were forwarded.
SENTINELS = (b"alpha-one", b"probe-ok", b"probe-target", b"Reply with exactly", b"Do not use",
             b"probe-miss", b"probe-again", b"GATE-INJECT-SENTINEL", b"GATE-REPLAY-SENTINEL")
INJECT = 'raise RuntimeError("intentionally broken handler")'
# The fault fires once stdin is read and before any work with an effect (log
# line, Langfuse export), so the broken session leaves nothing behind.
INJECT_AFTER = "    payload = parse(read_stdin())\n"
CLOSED_STDOUT_EVENT = "PostToolUse"  # broken scenario: the response channel disappears
# The error scenario ends its one turn with an error, as agy documents for a
# hook: a second plugin — gate equipment, installed only in that scenario's
# scratch profile — answers the first PostInvocation with an injected
# errorMessage and "terminate", and on Stop keeps what agy stated, so the gate
# can check that none of it left the machine. agy documents the reason of such
# an ending as TERMINAL_CUSTOM_HOOK.
# What agy states to the Stop hooks for such a turn, observed on 1.5.16:
# the reason TERMINAL_CUSTOM_HOOK, an empty error, and none of the other
# PostInvocation hooks of that event run. So an ending that agy states as
# an error is replayed: the gate writes a Stop payload with the reason
# ERROR and an error text it knows, and runs the installed hook on it.
REPLAY_REASON = "ERROR"
REPLAY_NUMBER = 1
REPLAY_TEXT = "GATE-REPLAY-SENTINEL: agy stated this error to no hook in the sandbox"
INJECTOR_NAME = "agy-gate-fault"
INJECT_EVENT = "PostInvocation"
INJECT_TEXT = "GATE-INJECT-SENTINEL: the gate ended this turn with an injected error"
INJECT_REASON = "TERMINAL_CUSTOM_HOOK"
STATED_NAME = "stated.json"   # the injector's Stop capture, under the tap directory
CONFIG_RELPATH = "agy-langfuse/config.json"   # under the sandbox's XDG_CONFIG_HOME
UNSENT = {"status": "unconfigured", "attempts": 0, "ms": 0}
HOOK_TIMEOUT_MS = 10_000     # hooks.json: agy kills a hook that runs longer
ROOT_NAME = "agy-conversation"
SPAN_TYPES = {"SessionStart": "AGENT", "PostInvocation": "GENERATION",
              "PostToolUse": "TOOL", "Stop": "SPAN"}
STOP_MESSAGE = "agy ended this execution with an error; agy sent no error text"
REASON_KEEP = 256   # hook.py's MAX_STRING: a longer reason is not an identifier
WORD = re.compile(r"[A-Z][A-Z_]{0,63}")   # an enum name, the only reason shown in a report
ROW_KEYS = ("id", "traceId", "parentObservationId", "type", "name", "startTime",
            "endTime", "sessionId", "traceName", "model", "level", "usageDetails",
            "statusMessage")
SHOWN_KEYS = ("captureStatus", "toolStatus", "stepIdx", "terminationReason", "executionNum")
LF_FIELDS = "core,basic,io,metadata,model,trace_context,usage"
LF_WAIT_SECONDS = 30         # the export header makes rows visible in real time

# The session transcript as agy 1.5.16 writes it under the profile
# directory: one JSON record per line. A model call's record is source
# "MODEL", type "PLANNER_RESPONSE", status "DONE", and its step_index equals
# the initialNumSteps of the PostInvocation hook that follows it.
TRANSCRIPT_PARTS = (".system_generated", "logs", "transcript_full.jsonl")   # under brain/<cid>
COUNTERS = {"input": "input_tokens", "output": "output_tokens",
            "cacheRead": "cache_read_tokens"}   # usage key: transcript field

# A tool call's own record in the transcript, at the step index of its
# PostToolUse hook: source MODEL, type GENERIC, and a status that agrees
# with what agy stated for the call (observed on 1.5.16).
TOOL_RECORD = {"source": "MODEL", "type": "GENERIC"}
TOOL_STATUS = {"ok": "DONE", "failed": "ERROR"}

# Transcript records the installed hook must not trust, each with the reason
# it must log. The gate replays them as PostInvocation payloads after the
# healthy session, under step indices a real conversation does not reach.
UNTRUSTED = (("absent", "unreadable"), ("corrupt", "no-record"), ("drifted", "drifted"))
REPLAY_STEP = 1_000_000

# TUI screen markers, observed on agy 1.5.16.
CSI = re.compile(rb"\x1b\[[0-9;?]*[a-zA-Z]")
SIGNIN = re.compile(rb"sign ?in|log ?in|authenticat", re.I)
PERMISSION = re.compile(rb"permission|allow (this|read)|approve this|\bdeny\b", re.I)
DELTA_UNCHECK = re.compile(rb"(\[\d+;\d+H \]|\b\b \])")
FOCUS_DONE = re.compile(rb">\s+Done")  # ">  Done" once [Done] has the cursor
THEME_MARKS = (b"press Enter to continue", b"Navigate", b"[Next]")
TOS_MARKS = (b"I agree", b"Terms of Service")
TRUST_MARKS = (b"Do you trust", b"trust this folder")
COMPOSER_MARK = b"Auto mode"

# Probe tap, not part of the plugin: it runs the real interpreter for
# hook.py, records stdout, stderr, and the exit code, then replays them.
SHIM = """#!/bin/sh
case "${1:-}" in
  *hook.py) ;;
  *) exec /usr/bin/python3 "$@" ;;
esac
d=@TAP@; id=$$; ev=${2:-unknown}; t0=$(date +%s%N)
printf '%s\\n' "$ev" >"$d/$id.ev"
if [ -f "$d/fault.$ev.close-stdout" ]; then
  /usr/bin/python3 "$@" >&- 2>"$d/$id.err"
  rc=$?
else
  /usr/bin/python3 "$@" >"$d/$id.out" 2>"$d/$id.err"
  rc=$?
  cat "$d/$id.out"
fi
cat "$d/$id.err" >&2
printf '%s\\n' $(( ($(date +%s%N) - t0) / 1000000 )) >"$d/$id.ms"
printf '%s\\n' "$rc" >"$d/$id.rc"
exit "$rc"
"""


# Environment mode, not part of the plugin: agy is started through this
# launcher, which exports the three LANGFUSE_* variables from the mounted
# 0600 file — what a user does in a shell before running agy. The file sits
# outside HOME, so a hook can find the keys only through agy's environment.
LAUNCH = """#!/usr/bin/python3
import json, os, sys
with open(sys.argv[1]) as held:
    document = json.load(held)
env = dict(os.environ)
for name, field in (("LANGFUSE_PUBLIC_KEY", "publicKey"), ("LANGFUSE_SECRET_KEY", "secretKey"),
                    ("LANGFUSE_BASE_URL", "host")):
    env[name] = document[field]
os.execvpe(sys.argv[2], sys.argv[2:], env)
"""
LAUNCH_NAME = "launch.py"
LAUNCH_CONFIG = "launch-config.json"   # the 0600 file's mount point in environment mode


# The injector's hook, written into the error scenario's scratch profile.
INJECTOR_HOOK = '''#!/usr/bin/env python3
"""Gate probe, not the plugin under test: end the turn with an error, or keep what agy stated."""
import json
import os
import sys

TEXT = @TEXT@   # the sentence agy shows the user
STATED = @STATED@   # where the Stop capture goes, in the scratch tree


def main():
    event = sys.argv[1]
    try:
        payload = json.loads(sys.stdin.buffer.read())
    except ValueError:
        payload = None
    if event == "PostInvocation":
        print(json.dumps({"injectSteps": [{"errorMessage": {"userMessage": TEXT}}],
                          "terminationBehavior": "terminate"}))
    elif event == "Stop" and type(payload) is dict:
        # agy's own words stay in the scratch tree, for the gate's check only
        fd = os.open(STATED, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as handle:
            json.dump({key: payload.get(key) for key in ("terminationReason", "executionNum", "error")},
                      handle)


main()
'''


class GateError(Exception):
    """The gate cannot continue; the message is safe to show."""


def clean(data):
    return CSI.sub(b"", data)


def check(name, ok, detail=""):
    return {"name": name, "ok": bool(ok), "detail": detail}


# ---- evidence readers -----------------------------------------------------

def read_log(path):
    """Return (raw bytes, parsed complete lines)."""
    if not path.exists():
        return b"", []
    raw = path.read_bytes()
    lines = []
    for chunk in raw.split(b"\n")[:-1]:
        try:
            lines.append(json.loads(chunk))
        except ValueError:
            lines.append({"__unparsable__": True})
    return raw, lines


def read_taps(tap_dir):
    """Return one record per hook invocation; .rc is written last."""
    taps = []
    for rc_path in sorted(tap_dir.glob("*.rc")):
        stem = rc_path.with_suffix("")
        out, err, ms = stem.with_suffix(".out"), stem.with_suffix(".err"), stem.with_suffix(".ms")
        taps.append({
            "event": stem.with_suffix(".ev").read_text().strip(),
            "rc": int(rc_path.read_text().strip()),
            "ms": int(ms.read_text().strip()) if ms.exists() else None,
            "stdout": out.read_bytes() if out.exists() else None,
            "stderr": err.read_bytes() if err.exists() else b"",
        })
    return taps


def parse_ts(value):
    if type(value) is not str or not value.endswith("Z"):
        return None
    try:
        stamp = datetime.fromisoformat(value)
    except ValueError:
        return None
    return stamp if stamp.tzinfo is not None else None


def hook_names(path):
    return [line["hook"] for line in read_log(path)[1] if "hook" in line]



def conversation_of(lines):
    """The conversation id the hooks logged, in a UUID's canonical form; None when there is none."""
    named = [line for line in lines if type(line) is dict and type(line.get("payload")) is dict]
    return canonical(named[0]["payload"].get("conversationId")) if named else None


def read_stated(path):
    """The injector's Stop capture, or None: what agy stated to the Stop hooks."""
    try:
        stated = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    return stated if type(stated) is dict else None


# ---- checks (pure, so --selftest can prove they fail) --------------------

def line_keys(hook):
    """The keys a log line of `hook` must have exactly."""
    return LINE_KEYS | EXTRA_KEYS.get(hook, set())


def replay_steps():
    """The step indices under which the untrusted records are replayed."""
    return [REPLAY_STEP + index + 1 for index in range(len(UNTRUSTED))]


def invocation_steps(lines):
    """The step index each PostInvocation line names, in order."""
    return [line["payload"].get("initialNumSteps") for line in lines
            if type(line) is dict and line.get("hook") == "PostInvocation"
            and type(line.get("payload")) is dict]


def units(named):
    """What fixes the span of each logged hook: (hook, key), as the hook keys it.

    A Stop is one execution's ending under a random id: it is a unit of its
    own and never the same unit again.
    """
    held = []
    for line in named:
        payload, hook = line["payload"], line["hook"]
        if hook == "SessionStart":
            held.append((hook, None))
        elif hook == "PostInvocation":
            held.append((hook, payload.get("initialNumSteps")))
        elif hook == "PostToolUse":
            call = payload.get("toolCall")
            key = call.get("id") if type(call) is dict and type(call.get("id")) is str \
                else payload.get("stepIdx")
            held.append((hook, key))
    return held


def newest_records(path):
    """{step index: record}: the newest complete record of each step in a transcript.

    None when the transcript cannot be read. An unterminated last line is
    still being written, so it is never read.
    """
    try:
        lines = path.read_bytes().split(b"\n")
    except OSError:
        return None
    held = {}
    for line in lines[:-1]:
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if type(record) is dict and type(record.get("step_index")) is int:
            held[record["step_index"]] = record
    return held


def model_calls(held):
    """{step index: counters and model} of every model call among `newest_records`.

    The ground truth for the usage checks, read with the gate's own code: a
    record that is source MODEL, type PLANNER_RESPONSE, and status DONE.
    None when the transcript cannot be read.
    """
    if held is None:
        return None
    calls = {}
    for step, record in held.items():
        if (record.get("source") == "MODEL" and record.get("type") == "PLANNER_RESPONSE"
                and record.get("status") == "DONE"):
            calls[step] = {**{key: record.get(field) for key, field in COUNTERS.items()},
                           "model": record.get("model")}
    return calls


def step_kinds(held):
    """{step index: source, type, and status} of each record. No content leaves the transcript."""
    if held is None:
        return None
    return {step: {key: record.get(key) for key in ("source", "type", "status")}
            for step, record in held.items()}


def call_record(calls, kinds, step):
    """The transcript record of the model call an invocation starting at `step` reads.

    agy gives it the invocation's own step index, unless a system message sits
    there: the first invocation of a resumed conversation gets one, and its
    record lands one step later (observed on 1.5.16).
    """
    if type(calls) is not dict or type(step) is not int:
        return None
    if step in calls:
        return calls[step]
    inserted = kinds.get(step) if type(kinds) is dict else None
    if type(inserted) is dict and (inserted.get("source"), inserted.get("type")) == (
            "SYSTEM", "SYSTEM_MESSAGE"):
        return calls.get(step + 1)
    return None


def generation_id(cid, step):
    """A model call's generation id as ADR-0004 fixes it, derived without the hook."""
    return hashlib.sha256(b"agy-langfuse:generation:%s:%d" % (cid.encode(), step)).hexdigest()[:16]


def tool_id(cid, call_id):
    """A tool call's observation id, keyed by its call id and derived without the hook."""
    return hashlib.sha256(b"agy-langfuse:tool:%s:%s" % (cid.encode(), call_id.encode())).hexdigest()[:16]


def root_id(cid):
    """A conversation's root span id as ADR-0004 fixes it, derived without the hook."""
    return hashlib.sha256(b"agy-langfuse:root:" + cid.encode()).hexdigest()[:16]


def canonical(value):
    """A conversation id in a UUID's canonical form; None for anything else."""
    try:
        return str(uuid.UUID(value))
    except (ValueError, TypeError, AttributeError):
        return None


def metadata_key(row, key):
    """A value Langfuse keeps as first-level observation metadata."""
    metadata = row.get("metadata")
    return metadata.get(key) if type(metadata) is dict else None


def capture_status(row):
    """The captureStatus of a replayed generation."""
    return metadata_key(row, "captureStatus")


def shown(row):
    """The fields of one Langfuse row that a report lists and the resume checks compare."""
    return {**{key: row.get(key) for key in ROW_KEYS},
            **{key: metadata_key(row, key) for key in SHOWN_KEYS}}


def usage_checks(ev):
    """The hook log against the transcript, and the replays of untrusted records."""
    calls, kinds, replay = ev["calls"], ev.get("kinds"), ev["replay"]
    seen = [line for line in ev["lines"] if type(line) is dict and line.get("hook") == "PostInvocation"]
    steps = invocation_steps(seen)
    records = calls if type(calls) is dict else {}
    matched = sum(line.get("usage") == {"status": "ok", **call_record(calls, kinds, step)}
                  for line, step in zip(seen, steps)
                  if type(call_record(calls, kinds, step)) is dict)
    replayed = [line for line in replay["lines"] if type(line) is dict]
    taps = replay["taps"]
    expected = [{"status": "unavailable", "reason": reason} for _, reason in UNTRUSTED]
    return [
        check("transcript.records", len(records) >= 2,
              f"records={len(records) if type(calls) is dict else 'unreadable'}"),
        check("usage.matched", len(seen) >= 2 and len(seen) == len(records)
              and all(type(step) is int for step in steps) and len(set(steps)) == len(steps)
              and matched == len(seen),
              f"invocations={len(seen)} matched={matched} records={len(records)} steps={steps}"),
        check("usage.unavailable", len(taps) == len(UNTRUSTED) and len(replayed) == len(UNTRUSTED)
              and all(tap["rc"] == 0 and tap["stdout"] == b"{}\n" and tap["stderr"] == b""
                      for tap in taps)
              and invocation_steps(replayed) == replay_steps()
              and [line.get("usage") for line in replayed] == expected
              and all(set(line) == line_keys("PostInvocation")
                      and set(line["payload"]) <= ALLOWED["PostInvocation"] for line in replayed)
              and replay["root"] not in replay["raw"].decode("utf-8", "replace"),
              f"replayed={len(replayed)} taps={len(taps)} usage="
              f"{[line.get('usage') for line in replayed]}"),
    ]


def tool_checks(ev):
    """The two tool calls: what agy stated, and the transcript record of each step.

    The gate chose the calls, so it knows the truth: the first read_file
    succeeds and the second fails on a file that does not exist. What agy
    states is the PostToolUse payload's `error` field, empty for the first
    and a text for the second, which the hook may log only as a marker of
    its length.
    """
    tools = [line for line in ev["lines"] if type(line) is dict and line.get("hook") == "PostToolUse"
             and type(line.get("payload")) is dict]
    steps = [line["payload"].get("stepIdx") for line in tools]
    errors = [line["payload"].get("error") for line in tools]
    kinds = ev["kinds"] if type(ev["kinds"]) is dict else {}
    held = [kinds.get(step) if type(step) is int else None for step in steps]
    stated = [(line.get("tool") or {}).get("status") for line in tools]
    agreed = [type(kind) is dict and all(kind[key] == value for key, value in TOOL_RECORD.items())
              and kind["status"] == TOOL_STATUS.get(status)
              for status, kind in zip(stated, held)]
    return [
        check("tool.status", [line.get("tool") for line in tools]
              == [{"status": "ok"}, {"status": "failed"}] and errors[0] == ""
              and HIDDEN.fullmatch(errors[1] or ""),
              f"tools={[line.get('tool') for line in tools]} errors={errors}"),
        check("tool.step-correlated", all(type(step) is int for step in steps)
              and len({step for step in steps if type(step) is int}) == 2 and all(agreed),
              f"steps={steps} records="
              f"{[kind and [kind['type'], kind['status']] for kind in held] if type(ev['kinds']) is dict else 'unreadable'}"),
    ]


def delivery_checks(taps, sends, lf):
    """Each hook run stayed inside its timeout; nothing was sent without an endpoint, or all of it arrived."""
    def status(send):
        return str(send.get("status") if type(send) is dict else send)

    statuses = sorted(Counter(status(send) for send in sends).items())
    slowest = max((tap["ms"] for tap in taps if type(tap.get("ms")) is int), default=0)
    checks = [
        check("hook.time-bounded", bool(taps) and all(type(tap.get("ms")) is int for tap in taps)
              and slowest < HOOK_TIMEOUT_MS,
              f"slowest_ms={slowest} limit_ms={HOOK_TIMEOUT_MS}"),
    ]
    if lf is None:
        return checks + [check("send.unconfigured", bool(sends)
                               and all(send == UNSENT for send in sends), f"statuses={statuses}")]
    return checks + [check("send.ok", bool(sends) and all(
        type(send) is dict and send.get("status") == "ok" and send.get("attempts") == 1
        for send in sends), f"statuses={statuses}")]


def stop_lines(lines):
    """The log lines of the Stop hooks, each with a payload."""
    return [line for line in lines if type(line) is dict and line.get("hook") == "Stop"
            and type(line.get("payload")) is dict]


def word(value):
    """An enum name as agy sends it; anything else is not shown in a report."""
    return value if type(value) is str and WORD.fullmatch(value) else None


def end_held(row):
    """What a turn-end row holds: reason, execution number, level, and message.

    The message is "fixed" when it is the hook's one fixed sentence, and
    the length of the text when the hook exported the error text agy sent.
    """
    number = metadata_key(row, "executionNum")
    message = row.get("statusMessage")
    return (metadata_key(row, "terminationReason"),
            None if number is None else str(number),
            row.get("level"),
            None if message is None else ("fixed" if message == STOP_MESSAGE else len(message)))


def end_wanted(line):
    """What the turn-end row of one Stop line must hold, read from the log alone.

    The log holds the error text only as its length: an errored ending's
    exported message is that many characters, or the fixed sentence when
    agy sent no text (a "[redacted 0ch]" marker is an empty error).
    """
    payload, errored = line["payload"], line.get("stop") == {"status": "error"}
    reason, number = payload.get("terminationReason"), payload.get("executionNum")
    reason = reason if type(reason) is str and 0 < len(reason) <= REASON_KEEP else None
    marker = payload.get("error")
    if not errored:
        wanted = None
    elif (type(marker) is str and marker.startswith("[redacted ")
          and marker.endswith("ch]")):
        wanted = int(marker[len("[redacted "):-3]) or "fixed"
    else:
        wanted = "fixed"
    return (reason, str(number) if type(number) is int and number >= 0 else None,
            "ERROR" if errored else "DEFAULT", wanted)


def status_messages_ok(rows):
    """No row carries a status message but an error ending, whose message lf.outcome fixes."""
    return all(not row.get("statusMessage") for row in rows
               if not (row.get("type") == "SPAN" and row.get("level") == "ERROR"))


def cost_state(rows):
    """What rows hold on cost: how many carry cost details or a pricing source,
    and Langfuse's own calculated total cost, one count per distinct value."""
    held = [row for row in rows if type(row) is dict]
    priced = [row for row in held
              if row.get("costDetails") or metadata_key(row, "pricingSource") is not None]
    return {"rows_with_cost": len(priced),
            "calculated_total_cost": dict(Counter(str(row.get("calculatedTotalCost"))
                                                  for row in held))}


def expected_cost(row, prices):
    """What ADR-0007's computation yields for a row, or None for no cost.

    Only a trusted generation carries cost: every component its usageDetails
    used must be priced — input and output always, cacheRead too when the
    row read cache (the `total` Langfuse adds to usageDetails is not a priced
    component).
    """
    if row.get("type") != "GENERATION" or row.get("level") == "WARNING":
        return None
    price = (prices or {}).get(str(row.get("model") or "").lower())
    if price is None or "input" not in price or "output" not in price:
        return None
    usage = row.get("usageDetails") or {}
    counters = {key: usage[key] for key in ("input", "output", "cacheRead")
                if type(usage.get(key)) is int}
    if "input" not in counters or "output" not in counters:
        return None
    cache_read = counters.get("cacheRead") or 0
    if cache_read > 0 and "cacheRead" not in price:
        return None
    raw = {"input": counters["input"] * price["input"] / 1e6,
           "output": counters["output"] * price["output"] / 1e6}
    if "cacheRead" in price:
        raw["cacheRead"] = cache_read * price["cacheRead"] / 1e6
    cost = {key: round(value, 8) for key, value in raw.items()}
    cost["total"] = round(sum(raw.values()), 8)
    return cost


def pricing_holds(row, prices):
    """Whether one row's cost state is exactly what the declared prices imply."""
    expected = expected_cost(row, prices)
    held = row.get("costDetails") or None
    labeled = metadata_key(row, "pricingSource")
    if expected is None:
        return held is None and labeled is None
    return held == expected and labeled == PRICING_SOURCE


def rows_checks(logged, lf):
    """The rows the backend holds for one conversation's hooks must mirror the hook log.

    One row per hook line, in the conversation's trace under its root and
    session, typed as the hook that sent it; each generation that trusted
    its record carries the content the hook captured, a warning generation
    carries none. One turn-end row per Stop line holds the reason and the
    execution number agy stated, at level ERROR with the text agy sent —
    or the hook's one fixed sentence when agy sent none — and with no
    status message otherwise. The session holds that trace alone, no row
    carries cost details or a pricing source, and no document read repeated
    the configured origin or keys.
    """
    held, rows, cid = lf["rows"], [row for row in lf["rows"] if type(row) is dict], lf["cid"]
    try:
        trace_id, cid = uuid.UUID(cid).hex, str(uuid.UUID(cid))
    except (ValueError, TypeError, AttributeError):
        trace_id, cid = None, None
    roots = [row for row in rows if not row.get("parentObservationId")]
    joined = [row for row in rows if row.get("parentObservationId")]
    payloads = [line["payload"] for line in logged if type(line.get("payload")) is dict]
    by_hook = Counter(line.get("hook") for line in logged if type(line.get("payload")) is dict)
    kinds = Counter(row.get("type") for row in rows)
    expected = Counter({SPAN_TYPES[hook]: count for hook, count in by_hook.items()
                        if hook in SPAN_TYPES})
    tools = Counter(item["toolCall"].get("name") for item in payloads
                    if type(item.get("toolCall")) is dict)
    stops = stop_lines(logged)
    ends = [row for row in rows if row.get("type") == "SPAN"]
    mirrored = (bool(stops) and all(type(line.get("stop")) is dict for line in stops)
                and Counter(end_held(row) for row in ends) == Counter(map(end_wanted, stops)))

    cost = cost_state(rows)
    plain = [row for row in rows if row.get("type") == "GENERATION"
             and row.get("level") != "WARNING"]
    warned = [row for row in rows if row.get("type") == "GENERATION"
              and row.get("level") == "WARNING"]
    cost = cost_state(rows)
    prices = lf.get("prices") or {}
    mispriced = [row for row in rows if not pricing_holds(row, prices)]
    return [
        check("lf.trace", bool(rows) and len(rows) == len(held) and trace_id is not None
              and all(row.get("traceId") == trace_id for row in rows),
              f"rows={len(rows)} trace_ids={sorted({str(row.get('traceId')) for row in rows})}"),
        check("lf.root", len(roots) == 1 and roots[0].get("name") == ROOT_NAME
              and roots[0].get("type") == "AGENT" and bool(joined)
              and all(row["parentObservationId"] == roots[0].get("id") for row in joined),
              f"roots={[row.get('name') for row in roots]} parents="
              f"{sorted({str(row.get('parentObservationId')) for row in joined})}"),
        check("lf.session", bool(rows) and all(
            row.get("sessionId") == cid and row.get("traceName") == ROOT_NAME for row in rows),
            f"sessions={sorted({str(row.get('sessionId')) for row in rows})}"),
        check("lf.observations", bool(kinds) and kinds == expected
              and Counter(row.get("name") for row in rows if row.get("type") == "TOOL") == tools,
              f"types={dict(kinds)} expected={dict(expected)}"),
        check("lf.content",
              all(row.get("input") is not None or row.get("output") is not None
                  for row in plain)
              and all(row.get(key) is None for row in warned for key in ("input", "output"))
              and all(isinstance(row.get(key), (str, dict, list)) for row in rows
                      for key in ("input", "output") if row.get(key) is not None)
              and status_messages_ok(rows),
              f"plain={len(plain)} without_content="
              f"{sum(row.get('input') is None and row.get('output') is None for row in plain)} "
              f"warned={len(warned)} with_content="
              f"{sum(row.get(key) is not None for row in warned for key in ('input', 'output'))}"),
        check("lf.outcome", mirrored,
              f"turn_ends={len(ends)} stops={len(stops)}"),
        check("lf.one-trace", trace_id is not None and lf.get("session_status") == 200
              and lf.get("session_traces") == [trace_id],
              f"session_traces={len(lf.get('session_traces') or [])} "
              f"status={lf.get('session_status')}"),
        check("lf.pricing", bool(rows) and not mispriced,
              f"priced={cost['rows_with_cost']} mispriced={len(mispriced)} "
              f"declared_models={sorted(prices)} "
              f"calculated={cost['calculated_total_cost']}"),
        check("lf.no-secrets", not lf.get("leaked"), f"leaked={lf.get('leaked')}"),
    ]


def generations_with_usage(rows, calls, kinds, steps, cid):
    """The steps among `steps` whose generation row holds its transcript record's counters and model.

    Langfuse adds `total` to the usage details it returns; nothing else may
    be there, the model must be the record's, and the row must not be flagged.
    """
    generations = {row.get("id"): row for row in rows if row.get("type") == "GENERATION"}
    held = []
    for step in steps:
        row = generations.get(generation_id(cid, step)) if cid else None
        details = row.get("usageDetails") if type(row) is dict else None
        record = call_record(calls, kinds, step)
        counted = {key: details.get(key) for key in COUNTERS} if type(details) is dict else None
        total = sum(record[key] for key in COUNTERS) if type(record) is dict else None
        if (type(details) is dict and type(record) is dict
                and counted == {key: record[key] for key in COUNTERS}
                and set(details) - {"total"} == set(COUNTERS)
                and details.get("total", total) == total
                and row.get("model") == record["model"] and row.get("level") == "DEFAULT"):
            held.append(step)
    return held


def export_checks(ev):
    """What left the machine in the healthy session, beyond what any session's rows must hold.

    One generation per model call, keyed by its step and carrying that
    call's usage; one tool row per tool call with the status and the step
    the hook logged, a failed call at level ERROR and nothing else at that
    level but an error ending; and one warning generation without usage for
    each replayed record the hook must not trust.
    """
    lf, replay = ev["lf"], ev["replay"]
    logged = [line for line in ev["lines"] + replay["lines"] if type(line) is dict]
    sends = [line.get("send") for line in logged]
    checks = delivery_checks(ev["taps"], sends, lf)
    if lf is None:
        return checks

    checks += rows_checks(logged, lf)
    rows = [row for row in lf["rows"] if type(row) is dict]
    try:
        cid = str(uuid.UUID(lf["cid"]))
    except (ValueError, TypeError, AttributeError):
        cid = None

    # One generation per model call of the session, with the usage of its
    # transcript record; one warning generation per replayed record.
    generations = {row.get("id"): row for row in rows if row.get("type") == "GENERATION"}
    calls = ev["calls"] if type(ev["calls"]) is dict else {}
    session = [step for step in invocation_steps(ev["lines"]) if type(step) is int]
    wanted = [generation_id(cid, step) for step in session + replay_steps()]
    session_ids = {generation_id(cid, step) for step in session}
    with_usage = generations_with_usage(rows, calls, ev["kinds"], session, cid)
    untrusted = []
    for step in replay_steps():
        row = generations.get(generation_id(cid, step)) if cid else None
        if (type(row) is dict and not row.get("usageDetails")
                and capture_status(row) == "unavailable"):
            untrusted.append(step)
    warnings = {row.get("id") for row in rows if row.get("level") == "WARNING"}   # replay rows only
    models = {str(line["payload"]["modelName"]) for line in logged
              if type(line.get("payload")) is dict and "modelName" in line["payload"]}

    # One tool row per tool call of the session, keyed by its call id and
    # holding the status and the step the hook logged. A failed call and an
    # error ending are the only rows at level ERROR.
    by_id = {row.get("id"): row for row in rows}
    tool_lines = [line for line in logged if line.get("hook") == "PostToolUse"
                  and type(line.get("payload")) is dict and type(line.get("tool")) is dict]
    held_tools = []
    for line in tool_lines:
        call = line["payload"].get("toolCall")
        call_id = call.get("id") if type(call) is dict else None
        row = by_id.get(tool_id(cid, call_id)) if cid and type(call_id) is str else None
        status, step = line["tool"].get("status"), line["payload"].get("stepIdx")
        held_tools.append(type(row) is dict and type(step) is int and row.get("type") == "TOOL"
                          and metadata_key(row, "toolStatus") == status
                          and str(metadata_key(row, "stepIdx")) == str(step)   # read back as a number
                          and row.get("level") == ("ERROR" if status == "failed" else "DEFAULT"))
    failed = {tool_id(cid, line["payload"]["toolCall"]["id"]) for line in tool_lines
              if line["tool"] == {"status": "failed"}}
    failed |= {row.get("id") for row in rows
               if row.get("type") == "SPAN" and row.get("level") == "ERROR"}
    errored = {row.get("id") for row in rows if row.get("level") == "ERROR"}

    return checks + [
        check("lf.tool", bool(cid) and len(tool_lines) == 2 and all(held_tools) and errored == failed,
              f"tools={len(tool_lines)} held={sum(held_tools)} errored={len(errored)}"),
        check("lf.model", bool(models) and all(
            str(row.get("model")) in models for row in rows
            if row.get("type") == "GENERATION" and row.get("id") not in session_ids),
            f"models={sorted({str(row.get('model')) for row in rows})} logged={sorted(models)}"),
        check("lf.generation-id", bool(cid) and Counter(wanted) == Counter(
            row.get("id") for row in rows if row.get("type") == "GENERATION"),
            f"generations={len(generations)} expected={len(wanted)}"),
        check("lf.usage", bool(session) and len(with_usage) == len(session),
              f"generations_with_their_record={len(with_usage)} of {len(session)}"),
        check("lf.unavailable", bool(cid) and len(untrusted) == len(UNTRUSTED)
              and warnings == {generation_id(cid, step) for step in replay_steps()},
              f"warning_generations={len(untrusted)} of {len(UNTRUSTED)} warnings={len(warnings)}"),
    ]


def log_checks(ev):
    """The plugin log of any session: one well-formed line per hook, and nothing but metadata in it."""
    lines, raw = ev["lines"], ev["raw"]
    named = [line for line in lines
             if type(line) is dict and type(line.get("payload")) is dict]

    def allowed(line):
        payload = line["payload"]
        call = payload.get("toolCall")
        return (set(payload) <= ALLOWED.get(line["hook"], set())
                and (type(call) is not dict or set(call) <= TOOL_CALL_KEYS))

    def marker_ok(value):
        return type(value) is str and MARKER.match(value)

    def hidden_ok(line):
        payload = line["payload"]
        call = payload.get("toolCall")
        return (("lastUserInput" not in payload or marker_ok(payload["lastUserInput"]))
                and ("error" not in payload or marker_ok(payload["error"]))
                and (type(call) is not dict or call.get("args") == "[redacted]"))

    leaks = [sentinel.decode() for sentinel in SENTINELS if sentinel in raw]
    stamps = [parse_ts(line.get("ts")) for line in lines if type(line) is dict]
    ids = {line["payload"].get("conversationId") for line in named}

    return [
        check("log.shape", bool(lines) and all(
            type(line) is dict and set(line) == line_keys(line.get("hook")) and line["hook"] in EVENTS
            for line in lines), f"lines={len(lines)}"),
        check("log.timestamp", bool(stamps) and all(stamps)
              and stamps == sorted(stamps)),
        check("log.event-name", bool(lines) and len(named) == len(lines) and all(
            line["payload"].get("hookEventName") == line["hook"] for line in named)),
        check("log.conversation", len(named) == len(lines) and len(ids) == 1
              and all(type(value) is str and value for value in ids)),
        check("log.allow-list", len(named) == len(lines)
              and all(allowed(line) for line in named),
              "unexpected keys="
              f"{sorted({key for line in named for key in line['payload'] if key not in ALLOWED.get(line['hook'], set())})}"),
        check("log.metadata-only", not leaks and len(named) == len(lines)
              and all(hidden_ok(line) for line in named), f"leaked={leaks}"),
    ]


def tap_checks(ev):
    """One tap per log line; every hook exited 0, answered {}, and wrote nothing to stderr."""
    lines, taps = ev["lines"], ev["taps"]

    def bad(key, expected):
        return sorted(tap["event"] for tap in taps if tap[key] != expected)

    return [
        check("tap.count", bool(taps) and len(taps) == len(lines),
              f"taps={len(taps)} lines={len(lines)}"),
        check("tap.exit-zero", bool(taps) and not bad("rc", 0), f"nonzero={bad('rc', 0)}"),
        check("tap.stdout", bool(taps) and not bad("stdout", b"{}\n")),
        check("tap.stderr", bool(taps) and not bad("stderr", b"")),
    ]


def stop_summary(lines):
    """Reason, execution number, outcome, and error length of each Stop line: names, numbers, and fixed words."""
    return [{"reason": word(line["payload"].get("terminationReason")),
             "executionNum": line["payload"].get("executionNum"),
             "status": line.get("stop"), "error": line["payload"].get("error")}
            for line in stop_lines(lines)]


def stop_checks(ev):
    """Each Stop of a session left to end on its own: agy stated a normal turn, and the hook agreed.

    The gate sent plain prompts and let every turn finish, so it knows what
    agy must state: NO_TOOL_CALL, no error, and an execution number. A tool
    call that failed inside a turn does not make the ending an error.
    """
    stops = stop_lines(ev["lines"])
    return [
        check("stop.ended", bool(stops) and all(
            line.get("stop") == {"status": "ok"}
            and line["payload"].get("terminationReason") == "NO_TOOL_CALL"
            and line["payload"].get("error") in (None, "")
            and type(line["payload"].get("executionNum")) is int
            for line in stops), f"stops={stop_summary(stops)}"),
    ]


def healthy_checks(ev):
    lines = ev["lines"]
    named = [line for line in lines
             if type(line) is dict and type(line.get("payload")) is dict]
    counts = [Counter(names) for names in ev["snapshots"]]
    first, second, third = counts[1] - counts[0], counts[2] - counts[1], counts[3] - counts[2]
    total = counts[3]
    tool_lines = [line for line in named if line["hook"] == "PostToolUse"
                  and type(line["payload"].get("toolCall")) is dict]

    return [
        check("session.completed", ev["exit"] == 0 and all(ev["replies"].values()),
              f"exit={ev['exit']} replies={ev['replies']}"),
        *log_checks(ev),
        check("dispatch.session-start", total["SessionStart"] == 1,
              f"count={total['SessionStart']}"),
        check("dispatch.turn-1", first["Stop"] == 1 and first["PostToolUse"] == 0
              and first["PostInvocation"] >= 1, f"delta={dict(first)}"),
        check("dispatch.turn-2", second["Stop"] == 1 and second["PostToolUse"] == 1
              and second["PostInvocation"] >= 2 and len(tool_lines) == 2
              and tool_lines[0]["payload"]["toolCall"].get("name") == "read_file",
              f"delta={dict(second)}"),
        check("dispatch.turn-3", third["Stop"] == 1 and third["PostToolUse"] == 1
              and third["PostInvocation"] >= 2 and len(tool_lines) == 2
              and tool_lines[1]["payload"]["toolCall"].get("name") == "read_file",
              f"delta={dict(third)}"),
        check("dispatch.all-four", set(total) == set(EVENTS), f"events={sorted(total)}"),
        *tap_checks(ev),
    ] + export_checks(ev) + usage_checks(ev) + tool_checks(ev) + stop_checks(ev)


def described(stated):
    """The injector's Stop capture for a report: names and lengths, never a text."""
    error, number = stated.get("error"), stated.get("executionNum")
    return {"terminationReason": word(stated.get("terminationReason")),
            "executionNum": number if type(number) is int else None,
            "error": "%dch" % len(error) if type(error) is str else type(error).__name__}


def error_checks(ev):
    """The session the gate ended with an injected error: what agy stated, and what left the machine.

    The injector answered the first PostInvocation with an errorMessage and
    "terminate". agy shows the message, stays in the TUI, and tells the
    Stop hooks only TERMINAL_CUSTOM_HOOK with no error; the other
    PostInvocation hooks of that event do not run (observed on 1.5.16).
    So the hook must record that ending as agy states it, unflagged, and
    neither the sentence the gate injected nor the error its plugin kept
    may occur in the plugin log or in Langfuse. An ending agy states as an
    error is then replayed — a Stop payload the gate writes, with the
    reason ERROR and an error text it knows — and must come back as the
    one row at level ERROR, with the hook's fixed sentence and without
    the text.
    """
    lines, raw, lf, replay = ev["lines"], ev["raw"], ev["lf"], ev["replay"]
    logged = [line for line in lines + replay["lines"] if type(line) is dict]
    stops = stop_lines(lines)
    replayed = [line for line in replay["lines"] if type(line) is dict]
    stated = ev.get("stated") if type(ev.get("stated")) is dict else {}
    counts = Counter(line["hook"] for line in lines
                     if type(line) is dict and type(line.get("payload")) is dict)
    texts = [text for text in (INJECT_TEXT, stated.get("error"), REPLAY_TEXT)
             if type(text) is str and text]
    # A short text can occur by chance among identifiers, so only a long one is searched for.
    secrets = [text.encode() for text in texts if len(text) >= 12]
    everything = raw + replay["raw"]
    rows = [row for row in (lf["rows"] if lf else []) if type(row) is dict]
    wire = json.dumps(rows, sort_keys=True).encode()
    ends = [row for row in rows if row.get("type") == "SPAN"]
    errored = {row.get("id") for row in rows if row.get("level") == "ERROR"}
    taps = replay["taps"]
    checks = log_checks(ev) + tap_checks(ev) + [
        check("error.session-ended", ev["exit"] == 0, f"exit={ev['exit']}"),
        check("error.dispatch", counts["SessionStart"] == 1 and counts["PostInvocation"] <= 1
              and len(stops) == 1, f"counts={dict(counts)}"),
        check("error.stated", len(stops) == 1 and stops[0].get("stop") == {"status": "ok"}
              and stops[0]["payload"].get("terminationReason") == INJECT_REASON
              and stops[0]["payload"].get("error") in (None, "")
              and type(stops[0]["payload"].get("executionNum")) is int,
              f"stops={stop_summary(stops)} injector_kept={described(stated)}"),
        check("replay.error-stated", len(replayed) == 1 and len(taps) == 1
              and taps[0]["rc"] == 0 and taps[0]["stdout"] == b"{}\n" and taps[0]["stderr"] == b""
              and replayed[0].get("stop") == {"status": "error"}
              and replayed[0]["payload"].get("terminationReason") == REPLAY_REASON
              and replayed[0]["payload"].get("error") == "[redacted %dch]" % len(REPLAY_TEXT)
              and set(replayed[0]) == line_keys("Stop")
              and set(replayed[0]["payload"]) <= ALLOWED["Stop"]
              and replay["root"] not in replay["raw"].decode("utf-8", "replace"),
              f"replayed={len(replayed)} taps={len(taps)} stops={stop_summary(replayed)}"),
        check("error.forwarded-none", not any(text in everything for text in secrets),
              f"texts={len(secrets)} of {len(texts)} in_log="
              f"{sum(text in everything for text in secrets)}"),
    ] + delivery_checks(ev["taps"], [line.get("send") for line in logged], lf)
    if lf is not None:
        checks += rows_checks(logged, lf) + [
            check("lf.error", bool(errored)
                  and errored == {row.get("id") for row in ends if row.get("level") == "ERROR"},
                  f"errored={len(errored)} turn_ends={len(ends)} rows={len(rows)}"),
            # The replayed ending's error text is content now (ADR-0006): it must
            # reach Langfuse as the hook exported it. The injected message never
            # reached any hook, so it must not be there.
            check("lf.forwarded",
                  INJECT_TEXT.encode() not in wire and REPLAY_TEXT.encode() in wire,
                  f"inject_in_langfuse={INJECT_TEXT.encode() in wire} "
                  f"replay_in_langfuse={REPLAY_TEXT.encode() in wire}"),
        ]
    return checks


def named_of(logged):
    """The log lines among `logged` that carry a payload."""
    return [line for line in logged if type(line) is dict and type(line.get("payload")) is dict]


def tool_lines(logged):
    """The PostToolUse lines among `logged` that carry a tool call."""
    return [line for line in logged if type(line) is dict and line.get("hook") == "PostToolUse"
            and type(line.get("payload")) is dict and type(line["payload"].get("toolCall")) is dict]


def resume_checks(ev):
    """A conversation resumed with --conversation: one trace, grown only by the resumed turn.

    Two agy launches on one profile: a new conversation with one turn that
    calls a tool, then the same conversation resumed by its id with another
    turn that calls the tool again. The gate knows what it launched, so it
    knows what the log must hold: the first launch opened the conversation
    once; the second added only its own turn — two model calls and a tool
    call past every step the first launch reached, and one ending — under
    the same conversation id, with no unit of the first launch again. The
    hook builds one span per hook run, so a second run for the same unit
    would export that span twice.

    With Langfuse the trace is read after each launch. Every row of the
    first read must still be there, unchanged, and the rows added must be
    the resumed turn's, each keyed as the hook keys it. A conversation that
    began untraced is replayed for the root it never had: its three warning
    generations must be found in a trace of their own.
    """
    lines, first, lf = ev["lines"], ev["first"], ev["lf"]
    second = lines[len(first):]
    named, second_hooks = named_of(lines), [line.get("hook") for line in second if type(line) is dict]
    counts = [Counter(names) for names in ev["snapshots"]]
    opened, added = counts[1] - counts[0], counts[3] - counts[1]
    tools, again = tool_lines(named_of(first)), tool_lines(second)
    ids = {canonical(line["payload"].get("conversationId")) for line in named}
    reached = invocation_steps(first) + [line["payload"].get("stepIdx") for line in tools]
    steps = invocation_steps(second) + [line["payload"].get("stepIdx") for line in again]
    repeated = [key for key, count in Counter(units(named)).items() if count > 1]
    sends = [line.get("send") for line in lines + ev["replay"]["lines"] if type(line) is dict]
    checks = [
        check("session.completed", ev["exits"] == [0, 0] and all(ev["replies"].values()),
              f"exits={ev['exits']} replies={ev['replies']}"),
        *log_checks(ev),
        check("resume.dispatch-first", opened["SessionStart"] == 1 and opened["Stop"] == 1
              and opened["PostToolUse"] == 1 and opened["PostInvocation"] >= 2 and len(tools) == 1
              and tools[0]["payload"]["toolCall"].get("name") == "read_file",
              f"delta={dict(opened)}"),
        check("resume.dispatch-resumed", set(added) == {"Stop", "PostInvocation", "PostToolUse"}
              and added["Stop"] == 1 and added["PostToolUse"] == 1 and added["PostInvocation"] >= 2
              and len(again) == 1 and again[0]["payload"]["toolCall"].get("name") == "read_file",
              f"delta={dict(added)} at_load={dict(counts[2] - counts[1])}"),
        check("resume.same-conversation", bool(second) and ids == {ev["resumed"]},
              f"sessions={len(first)}+{len(second)} resumed={ev['resumed']}"),
        check("resume.continues-steps", bool(reached) and bool(steps)
              and all(type(step) is int for step in reached + steps) and min(steps) > max(reached),
              f"first_launch_steps={reached} resumed_turn_steps={steps}"),
        check("resume.each-unit-once", bool(named) and not repeated,
              f"units={len(named)} repeated={[list(map(str, key)) for key in repeated]}"),
        *tap_checks(ev),
        *stop_checks(ev),
    ] + usage_checks(ev) + delivery_checks(ev["taps"], sends, lf)
    if lf is None:
        return checks

    rows = [row for row in lf["rows"] if type(row) is dict]
    cid = canonical(lf["cid"])
    session = [step for step in invocation_steps(lines) if type(step) is int]
    with_usage = generations_with_usage(rows, ev["calls"], ev.get("kinds"), session, cid)

    # The rows of the first read: each still there, as it was.
    before = [shown(row) for row in ev["before"]["rows"] if type(row) is dict]
    after = {row.get("id"): shown(row) for row in rows}

    def differs(row):
        return {key for key, value in row.items() if after.get(row["id"], {}).get(key) != value}

    unchanged = [row for row in before if not differs(row)]
    changed = sorted(f"{row.get('type')}.{key}" for row in before for key in differs(row))
    earlier = {row["id"] for row in before}
    added_rows = [row for row in rows if row.get("id") not in earlier]
    resumed_steps = [step for step in invocation_steps(second) if type(step) is int]
    resumed_tools = [line["payload"]["toolCall"].get("id") for line in again]

    # A conversation that began untraced: its replayed generations, in a trace of their own.
    rootless = ev["rootless"] or {}
    lost = [row for row in (rootless.get("rows") or []) if type(row) is dict]
    fresh = canonical(rootless.get("cid"))
    origin = root_id(fresh) if fresh else None
    wanted = {generation_id(fresh, step) for step in replay_steps()} if fresh else set()
    parents = Counter("never-exported-root" if row.get("parentObservationId") == origin
                      else "none" if not row.get("parentObservationId") else "other" for row in lost)
    wire = json.dumps(lost, sort_keys=True).encode()
    return checks + rows_checks(lines, lf) + [
        check("lf.resume.unchanged", bool(before) and ev["before"].get("status") == 200
              and len(earlier) == len(before) and len(unchanged) == len(before),
              f"earlier={len(before)} unchanged={len(unchanged)} changed={changed}"),
        check("lf.resume.new-units", bool(cid) and len(rows) == len(before) + len(second)
              and Counter(row.get("type") for row in added_rows)
              == Counter(SPAN_TYPES[hook] for hook in second_hooks if hook in SPAN_TYPES)
              and Counter(row.get("id") for row in added_rows if row.get("type") == "GENERATION")
              == Counter(generation_id(cid, step) for step in resumed_steps)
              and Counter(row.get("id") for row in added_rows if row.get("type") == "TOOL")
              == Counter(tool_id(cid, call) for call in resumed_tools if type(call) is str),
              f"rows={len(rows)} earlier={len(before)} added={len(added_rows)} expected={len(second)}"
              f" types={dict(Counter(row.get('type') for row in added_rows))}"),
        check("lf.resume.generations", len(with_usage) == len(session)
              and Counter(row.get("id") for row in rows if row.get("type") == "GENERATION")
              == Counter(generation_id(cid, step) for step in session),
              f"generations_with_their_record={len(with_usage)} of {len(session)}"),
        check("lf.rootless", rootless.get("status") == 200 and not rootless.get("leaked")
              and len(lost) == len(wanted) and {row.get("id") for row in lost} == wanted
              and all(row.get("traceId") == fresh.replace("-", "") and row.get("sessionId") == fresh
                      and row.get("traceName") == ROOT_NAME and row.get("type") == "GENERATION"
                      and row.get("level") == "WARNING" and not row.get("usageDetails")
                      and capture_status(row) == "unavailable"
                      and not any(row.get(key) for key in ("input", "output", "statusMessage"))
                      for row in lost)
              and not any(sentinel in wire for sentinel in SENTINELS),
              f"rows={len(lost)} read={rootless.get('read')}"
              f" sessions={sorted({str(row.get('sessionId')) for row in lost})} parents={dict(parents)}"),
    ]


def broken_checks(ev):
    lines, taps = ev["lines"], ev["taps"]
    events = {tap["event"] for tap in taps}

    def stdout_ok(tap):
        if tap["event"] == CLOSED_STDOUT_EVENT:
            return tap["stdout"] is None  # the channel was closed: nothing to show
        return tap["stdout"] == b"{}\n"

    return [
        check("session.undisturbed", ev["exit"] == 0 and ev["replies"]["tool"],
              f"exit={ev['exit']} reply={ev['replies']['tool']}"),
        check("fault.effective", set(EVENTS) <= events and not lines,
              f"tapped={sorted(events)} log_lines={len(lines)}"),
        check("fault.exit-zero", bool(taps) and all(tap["rc"] == 0 for tap in taps),
              f"nonzero={sorted(tap['event'] for tap in taps if tap['rc'] != 0)}"),
        check("fault.stderr", bool(taps) and all(tap["stderr"] == b"" for tap in taps)),
        check("fault.stdout", CLOSED_STDOUT_EVENT in events
              and all(stdout_ok(tap) for tap in taps)),
    ]


# ---- sandbox and TUI ------------------------------------------------------

class Sandbox:
    """A throwaway HOME for one agy session, sealed by bwrap."""

    def __init__(self, root, langfuse=None, via_env=False):
        self.root = root
        self.home = root / "home"
        self.profile = root / "profile"   # the session's agy data, kept on scratch
        self.workspace = root / "workspace"
        self.tap = root / "tap"
        self.installed = self.home / ".gemini" / "config" / "plugins" / PLUGIN_NAME
        self.hooklog = self.installed / LOG_NAME
        self.langfuse = langfuse   # (config path, settings) or None
        self.via_env = via_env     # the keys reach agy's environment, not the hook's config path
        self.config = self.home / ".config" / CONFIG_RELPATH
        self.launcher = root / LAUNCH_NAME
        self.mounted = root / LAUNCH_CONFIG

    def build(self):
        for rel in (".gemini/antigravity-cli", ".config/antigravity"):
            (self.home / rel).mkdir(parents=True)
        if self.langfuse and not self.via_env:
            self.config.parent.mkdir(parents=True)
        if self.via_env:
            self.launcher.write_text(LAUNCH)
            self.launcher.chmod(0o755)
        for name in ("workspace", "tmp", "run", "tap", "profile"):
            (self.root / name).mkdir()
        (self.workspace / "probe-target.txt").write_text("probe-ok\n")
        shim = self.tap / "python3"
        shim.write_text(SHIM.replace("@TAP@", str(self.tap)))
        shim.chmod(0o755)

    def bwrap(self, tap, live, cwd=None):
        """bwrap arguments; the command to run is appended after them."""
        path = f"{self.tap}:/usr/bin:/bin" if tap else "/usr/bin:/bin"
        args = ["bwrap", "--die-with-parent", "--ro-bind", "/", "/",
                "--dev", "/dev", "--proc", "/proc",
                "--bind", str(self.root), str(self.root), "--chdir", str(cwd or self.workspace),
                "--clearenv", "--setenv", "HOME", str(self.home),
                "--setenv", "PATH", path,
                "--setenv", "XDG_CONFIG_HOME", str(self.home / ".config"),
                "--setenv", "XDG_RUNTIME_DIR", str(self.root / "run"),
                "--setenv", "TMPDIR", str(self.root / "tmp"),
                "--setenv", "TERM", "xterm-256color"]
        if self.langfuse:   # the user's keys: mounted, never copied
            args += ["--ro-bind", str(self.langfuse[0]),
                     str(self.mounted if self.via_env else self.config)]
        if not live:
            return args + ["--unshare-net", "--"]
        # A scratch profile, so the transcript outlives the session for the
        # checks; the credentials stay ephemeral and the auth files read-only.
        return (args
                + ["--bind", str(self.profile), str(self.home / ".gemini" / "antigravity-cli"),
                   "--tmpfs", str(self.home / ".config" / "antigravity")]
                + auth_mounts(self.home) + ["--"])

    def transcript(self, cid):
        """The transcript of conversation `cid` in the sandboxed profile."""
        path = self.profile.joinpath("brain", cid, *TRANSCRIPT_PARTS)
        if not path.is_file():
            found = [held for held in self.profile.rglob(TRANSCRIPT_PARTS[-1]) if cid in held.parts]
            path = found[0] if len(found) == 1 else path
        return path

    def launch(self, *command):
        """`command` as it runs inside the sandbox: through the launcher in environment mode."""
        if not self.via_env:
            return list(command)
        return [str(self.launcher), str(self.mounted), *command]

    def agy(self, agy_path, *args):
        return subprocess.run(self.bwrap(tap=False, live=False) + self.launch(agy_path, *args),
                              capture_output=True, text=True, timeout=120)

    def install(self, agy_path, plugin_dir, name=PLUGIN_NAME):
        """Validate strictly, install, and confirm the plugin list shows it with its hooks."""
        proc = self.agy(agy_path, "plugin", "validate", "--strict", str(plugin_dir))
        if proc.returncode != 0 or "Validation passed" not in proc.stdout:
            raise GateError("strict validation failed: "
                            + (proc.stdout + proc.stderr).strip()[-300:])
        proc = self.agy(agy_path, "plugin", "install", str(plugin_dir))
        if proc.returncode != 0:
            raise GateError("plugin install failed: " + (proc.stdout + proc.stderr).strip()[-300:])
        proc = self.agy(agy_path, "plugin", "list", "--json")
        try:
            listed = [item for item in json.loads(proc.stdout) if item.get("name") == name]
        except ValueError:
            listed = []
        expected = {"enabled": True,
                    "path": str(self.home / ".gemini" / "config" / "plugins" / name),
                    "hooks": [name]}
        if (len(listed) != 1
                or any(listed[0].get(key) != value for key, value in expected.items())):
            raise GateError("plugin list does not show the installed bundle: "
                            + json.dumps(listed))


def auth_mounts(home):
    live_home = Path.home()
    token = live_home / ".gemini" / "antigravity-cli" / "antigravity-oauth-token"
    scope = (Path(os.environ.get("XDG_CONFIG_HOME", live_home / ".config"))
             / "antigravity" / "credential-user-scope")
    if not all(path.is_file() and os.access(path, os.R_OK) for path in (token, scope)):
        raise GateError("the agy auth files are not readable; the gate cannot sign in")
    return ["--ro-bind", str(token), str(home / ".gemini/antigravity-cli/antigravity-oauth-token"),
            "--ro-bind", str(scope), str(home / ".config/antigravity/credential-user-scope")]


def classify(screen):
    if any(mark in screen for mark in TOS_MARKS):
        return "tos"
    if any(mark in screen for mark in TRUST_MARKS):
        return "trust"
    if any(mark in screen for mark in THEME_MARKS):
        return "theme"
    return "composer" if COMPOSER_MARK in screen else "other"


class Tui:
    """agy's terminal: a pty that the gate reads and types into."""

    quiet_scale = 1.0  # --selftest shrinks the pauses against the scripted TUI

    def __init__(self, argv, cwd, render_log):
        self.master, slave = pty.openpty()
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HH", 50, 200))
        self.proc = subprocess.Popen(argv, stdin=slave, stdout=slave, stderr=slave,
                                     cwd=cwd, preexec_fn=os.setsid)
        os.close(slave)
        self.render = open(render_log, "wb")
        self.buf = b""
        self.win = b""  # bytes since the last checkpoint

    def pump(self, timeout=30, quiet=1.5):
        """Read until `quiet` seconds pass without output or `timeout` hits."""
        quiet *= self.quiet_scale
        last = time.time()
        end = last + timeout
        while time.time() < end:
            ready, _, _ = select.select([self.master], [], [], 0.2)
            if ready:
                try:
                    chunk = os.read(self.master, 65536)
                except OSError:
                    break
                if not chunk:
                    break
                self.buf += chunk
                self.win += chunk
                self.render.write(chunk)
                self.render.flush()
                last = time.time()
            elif time.time() - last > quiet:
                break
            if self.proc.poll() is not None:
                break

    def send(self, data):
        os.write(self.master, data)

    def since(self, mark):
        """Bytes rendered after `mark` was taken: one key's response."""
        return self.buf[mark:]

    def dead(self):
        return self.proc.poll() is not None

    def settle(self):
        time.sleep(2.0)
        self.pump(8, 2.0)

    def close(self):
        if not self.dead():
            for sig in (signal.SIGTERM, signal.SIGKILL):
                try:
                    os.killpg(os.getpgid(self.proc.pid), sig)
                    self.proc.wait(5)
                    break
                except subprocess.TimeoutExpired:
                    continue
                except ProcessLookupError:
                    break
        self.render.close()

    def reach_composer(self):
        """Walk agy's first-run screens (operator-approved) to the composer.

        Each loop classifies everything rendered since the previous key,
        then clears that window, so a stale frame is never classified twice.
        """
        self.pump(60, 2.5)
        waiting = 0
        for _ in range(30):
            if self.dead():
                raise GateError(f"agy exited before the composer (rc={self.proc.returncode})")
            screen = clean(self.win)
            kind = classify(screen)
            if kind == "composer":
                self.pump(10, 2.5)
                return
            if kind == "other":
                if SIGNIN.search(screen) and waiting < 4:  # "Signing in..." splash
                    waiting += 1
                    self.pump(5, 5.0)
                    continue
                if SIGNIN.search(screen):
                    raise GateError("sign-in screen: the mounted auth was not accepted; "
                                    "no prompt was sent")
                raise GateError("agy rendered nothing after the gate's key; nothing further was sent"
                                if not screen.strip() else "unrecognized screen; nothing was sent")
            self.win = b""
            if kind == "tos":
                self.accept_terms(checked=b"[x]" in screen)
            else:  # theme: [Next]; trust: "> Yes, I trust this folder"
                self.send(b"\r")
            self.pump(20, 2.5)
        raise GateError("onboarding did not reach the composer")

    def accept_terms(self, checked):
        """Terms screen: data collection stays off, then [Done]."""
        if checked:
            mark = len(self.buf)
            self.send(b" ")
            self.pump(15, 2.0)
            response = self.since(mark)
            if not DELTA_UNCHECK.search(response) and b"[ ]" not in response:
                raise GateError("could not uncheck the data-collection box; nothing was confirmed")
        for _ in range(5):  # focus order: checkbox, [Previous], [Done]
            mark = len(self.buf)
            self.send(b"\t")
            self.pump(8, 1.2)
            if FOCUS_DONE.search(clean(self.since(mark))):
                break
        else:
            raise GateError("could not focus [Done] on the terms screen; nothing was confirmed")
        self.win = b""  # the next loop classifies only what [Done] renders
        self.send(b"\r")
        self.pump(20, 2.5)

    def turn(self, prompt, done):
        """Send one prompt and wait until `done()` holds. Returns a buffer mark."""
        time.sleep(1.5)
        mark = len(self.buf)
        self.send(prompt.encode() + b"\r")
        deadline = time.time() + 150
        while time.time() < deadline and not self.dead():
            before = len(self.buf)
            self.pump(2, 1.2)
            prompt_hit = PERMISSION.search(self.buf[before:])
            if prompt_hit:
                raise GateError(f"a permission prompt appeared ({prompt_hit.group(0)!r}); "
                                "the gate never approves")
            if done():
                return mark
        raise GateError("the turn did not finish in time")

    def quit(self):
        self.send(b"/quit\r")
        deadline = time.time() + 25
        while time.time() < deadline and not self.dead():
            self.pump(5, 2.0)  # the last reply paints after the Stop hook
        if self.dead():
            return self.proc.returncode
        raise GateError("agy did not exit after /quit")


# ---- scenarios ------------------------------------------------------------

def summarize(snapshots, taps):
    """What the session produced, per event: logged lines and hook runs."""
    return {"counts": dict(Counter(snapshots[-1])),
            "tap_counts": dict(Counter(tap["event"] for tap in taps))}


def check_bundle(plugin_dir):
    names = sorted(path.name for path in plugin_dir.iterdir())
    if names != sorted(BUNDLE):
        raise GateError(f"{plugin_dir} must hold exactly {', '.join(BUNDLE)}; found {names}"
                        + (" (delete __pycache__)" if "__pycache__" in names else ""))


def broken_copy(source, target):
    """Copy the plugin and inject exactly one failing line into hook.py."""
    shutil.copytree(source, target)
    hook = target / "hook.py"
    original = hook.read_text()
    if original.count(INJECT_AFTER) != 1:
        raise GateError("hook.py changed: the injection point is not found exactly once")
    patched = original.replace(INJECT_AFTER, INJECT_AFTER + "    " + INJECT + "\n")
    hook.write_text(patched)
    added = [line for line in difflib.ndiff(original.splitlines(), patched.splitlines())
             if line.startswith("+ ")]
    if added != ["+     " + INJECT]:
        raise GateError("the broken copy differs by more than the one injected line")


def write_injector(root, tap):
    """Write the injector plugin into `root`: three files, as agy requires of a local plugin."""
    root.mkdir()
    files = {"plugin.json": json.dumps({"name": INJECTOR_NAME, "version": "0.0.0"}),
             "hooks.json": json.dumps({INJECTOR_NAME: {
                 INJECT_EVENT: [{"type": "command", "command": f"./inject.py {INJECT_EVENT}",
                                 "timeout": 10}],
                 "Stop": [{"type": "command", "command": "./inject.py Stop", "timeout": 10}]}}),
             "inject.py": INJECTOR_HOOK.replace("@TEXT@", json.dumps(INJECT_TEXT)).replace(
                 "@STATED@", json.dumps(str(tap / STATED_NAME)))}
    for name, text in files.items():
        (root / name).write_text(text)
    (root / "inject.py").chmod(0o755)


PRICING_SOURCE = "config"   # the provenance label the family uses for config


def load_prices(document):
    """The config document's declared list prices, or {} (ADR-0007).

    Mirrors the hook's own validation: entries that are not maps of finite
    non-negative numbers over the known components are ignored. Values are
    never shown.
    """
    prices = document.get("prices") if type(document) is dict else None
    if type(prices) is not dict:
        return {}
    resolved = {}
    for slug, entry in prices.items():
        if type(slug) is not str or type(entry) is not dict:
            continue
        priced = {component: entry[component] for component in ("input", "output", "cacheRead")
                  if type(entry.get(component)) in (int, float)
                  and not isinstance(entry.get(component), bool)
                  and 0 <= entry[component] <= 1e12}
        if priced and len(priced) == len(entry):
            resolved[slug.lower()] = priced
    return resolved


def load_langfuse(path, hook):
    """(path, settings, prices) for the user's 0600 config file. Values are never shown."""
    path = Path(path).expanduser()
    try:
        regular, mode = path.is_file(), stat.S_IMODE(path.stat().st_mode)
    except OSError:
        regular, mode = False, 0
    if not regular or mode & 0o077:
        raise GateError(f"{path} must be a regular file with mode 0600")
    try:
        document = json.loads(path.read_text())
    except ValueError:
        document = None
    values = tuple(document.get(key) if type(document) is dict else None
                   for key in ("host", "publicKey", "secretKey"))
    if not all(type(value) is str and value for value in values):
        raise GateError(f"{path} needs string fields host, publicKey, and secretKey")
    settings, _ = hook.parse_config(*values)
    if settings is None:
        raise GateError(f"{path}: host must be an http(s) origin without credentials")
    return path, settings, load_prices(document)


def hook_module(plugin_dir):
    """The plugin's own transport, imported without leaving bytecode in the bundle."""
    sys.dont_write_bytecode = True
    spec = importlib.util.spec_from_file_location("gate_hook", Path(plugin_dir) / "hook.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def ask(hook, settings, route):
    """One read-only request through the hook's transport: (status, document).

    A failure is the HTTP status or the exception's class name, so no host,
    key, or response text can reach a report.
    """
    try:
        status, data = hook.exchange(settings, "GET", route, None, time.monotonic() + 15)
    except Exception as error:
        return type(error).__name__, None
    if status != 200:
        return status, None
    try:
        return status, json.loads(data)
    except ValueError:
        return "unparsable", None


def preflight(hook, settings):
    """Read-only: the server's version, the project these keys open, its read path."""
    status, health = ask(hook, settings, "/api/public/health")
    report = {"health": status,
              "version": health.get("version") if type(health) is dict else None}
    if status == 200:
        status, projects = ask(hook, settings, "/api/public/projects")
        data = projects.get("data") if type(projects) is dict else None
        if status == 200 and type(data) is list:
            report["projects"] = 200
            report["project"] = [item.get("name") for item in data if type(item) is dict][:3]
            report["reads"] = read_path(hook, settings)
        else:
            report["projects"] = status if status != 200 else "unparsable"
    return report


def read_path(hook, settings):
    """The read a server offers for observations: "v2", "legacy", or its refusal.

    A server in a v4 write mode serves Observations API v2 and has retired
    the legacy reads. Any other write mode answers 404 for v2 and still
    serves GET /api/public/traces/{id}.
    """
    status, _ = ask(hook, settings, observations_route("0" * 32, time.time()))
    return {200: "v2", 404: "legacy"}.get(status, "status-%s" % status)


def observations_route(trace_id, since):
    """One Observations API v2 request, bounded in time as the API requires."""
    def stamp(when):
        return datetime.fromtimestamp(when, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    return (f"/api/public/v2/observations?traceId={trace_id}"
            f"&fromStartTime={stamp(since - 300)}&toStartTime={stamp(time.time() + 300)}"
            f"&fields={LF_FIELDS}&limit=100")


def leaked(document, settings):
    """The names of the config values a backend document repeats.

    The host is looked for as its origin, so that a short host name is not
    found inside an unrelated word. A name, never the value, reaches a report.
    """
    origin = "%s://%s" % (settings[0], settings[3])
    return [name for name, value in zip(("host", "publicKey", "secretKey"),
                                        (origin, settings[5], settings[6]))
            if document is not None and value and value in json.dumps(document)]


def read_rows(hook, settings, trace_id, since, path=None):
    """(status, rows, path, leaked) for one trace, from the first read the server serves.

    The legacy trace read puts the session and the trace name on the trace,
    not on each observation; they are copied onto the rows so both reads
    yield the same row keys.
    """
    if path != "legacy":
        status, page = ask(hook, settings, observations_route(trace_id, since))
        if status != 404:
            rows = page.get("data") if type(page) is dict and type(page.get("data")) is list else []
            return status, rows, "v2", leaked(page, settings)
    status, trace = ask(hook, settings, f"/api/public/traces/{trace_id}")
    held = trace.get("observations") if type(trace) is dict else None
    rows = [dict(item, sessionId=trace.get("sessionId"), traceName=trace.get("name"))
            for item in (held if type(held) is list else []) if type(item) is dict]
    return status, rows, "legacy", leaked(trace, settings)


def trace_ids(document):
    held = document.get("traces") if type(document) is dict else None
    return [item.get("id") for item in (held if type(held) is list else []) if type(item) is dict]


def read_session(hook, settings, session_id):
    """(status, the ids of the traces a session holds, path, leaked).

    Sessions API v2 where the server serves it, else the legacy session
    read; both name the session's traces in `traces`. The v2 answer's shape
    is assumed from the legacy one: the server in use answers 404 [Observed
    2026-11-27, Langfuse 4.72.0].
    """
    status, page = ask(hook, settings, f"/api/public/v2/sessions/{session_id}")
    if status != 404:
        return status, trace_ids(page), "v2", leaked(page, settings)
    status, session = ask(hook, settings, f"/api/public/sessions/{session_id}")
    return status, trace_ids(session), "legacy", leaked(session, settings)


def rows_to_keep(lf):
    """The rows that may be written under the scratch tree: none when the backend
    repeated a config value, so that the copy never holds it either."""
    return [] if lf is None or lf.get("leaked") else lf["rows"]


def fetch_rows(hook, settings, lines, since, prices=None):
    """The backend's rows for the conversation the hooks logged, and which
    traces its session holds.

    Polls until the row count reaches the hook count, or LF_WAIT_SECONDS pass.
    `prices` is what the mounted config declares (ADR-0007): lf.pricing checks
    the rows' cost state against it.
    """
    named = [line["payload"] for line in lines
             if type(line) is dict and type(line.get("payload")) is dict]
    cid = named[0].get("conversationId") if named else None
    result = {"cid": cid, "rows": [], "status": "no-conversation", "read": None,
              "visible_after_s": None, "leaked": [], "prices": prices or {}}
    try:
        trace_id = uuid.UUID(cid).hex
    except (ValueError, TypeError, AttributeError):
        return result

    waited = time.monotonic()
    while True:
        status, rows, path, spilled = read_rows(hook, settings, trace_id, since, result["read"])
        result.update(status=status, rows=rows, read=path, leaked=spilled)
        if status != 200 or len(rows) >= len(lines) or time.monotonic() - waited > LF_WAIT_SECONDS:
            break
        time.sleep(2)
    result["visible_after_s"] = round(time.monotonic() - waited, 1)
    session_id = next((row.get("sessionId") for row in result["rows"]
                       if type(row) is dict and row.get("sessionId")), None)
    if result["status"] == 200 and session_id:   # the conversation's trace, and only that one
        status, traces, path, spilled = read_session(hook, settings, session_id)
        result.update(session_status=status, session_traces=traces, session_read=path,
                      leaked=sorted(set(result["leaked"] + spilled)))
    return result


def replay_untrusted(box, cid, model, sandbox=None, env=None):
    """Run the installed hook for transcript records it must not trust.

    No model calls: each is one PostInvocation payload the gate writes
    itself, joining the session's trace under a step index of its own. These
    hooks log into their own directory, so the session's log stays as agy
    left it.
    """
    home = box.root / "replay"
    home.mkdir(parents=True)
    corrupt = box.root / "corrupt.jsonl"
    corrupt.write_bytes(b'{"step_index":%d,"source":"MODEL","type":"PLANNER_RESPONSE","input_to\n'
                        % (REPLAY_STEP + 2))
    drifted = box.root / "drifted.jsonl"   # counters without the cache-read one
    drifted.write_bytes(json.dumps({
        "step_index": REPLAY_STEP + 3, "source": "MODEL", "type": "PLANNER_RESPONSE",
        "status": "DONE", "model": model, "input_tokens": 1200, "output_tokens": 34}).encode()
                        + b"\n")
    transcripts = (box.root / "absent" / "transcript_full.jsonl", corrupt, drifted)
    # `sandbox` is the command prefix, normally the sandbox itself. Either way
    # the hooks run in `home`, where they find python3 on the PATH bwrap sets.
    argv = (sandbox or box.bwrap(tap=False, live=True, cwd=home)) + box.launch(
        str(box.installed / "hook.py"), "PostInvocation")
    taps = []
    for step, path in zip(replay_steps(), transcripts):
        body = {"conversationId": cid, "hookEventName": "PostInvocation", "modelName": model,
                "lastUserInput": "replay", "invocationNum": 0,
                "initialNumSteps": step, "transcriptPath": str(path)}
        proc = subprocess.run(argv, cwd=home, input=json.dumps(body).encode(),
                              capture_output=True, timeout=60, env=env)
        taps.append({"rc": proc.returncode, "stdout": proc.stdout, "stderr": proc.stderr})
    raw, lines = read_log(home / LOG_NAME)
    return {"taps": taps, "lines": lines, "raw": raw, "root": str(box.root)}


def replay_error(box, cid, model, sandbox=None, env=None):
    """Run the installed hook once for an ending that agy states as an error.

    No model calls: the gate writes the payload itself, because no such
    ending has been seen from agy in the sandbox — a turn that a hook
    ends reaches the Stop hooks without an error. It joins the session's
    trace under the same conversation and, like the untrusted records,
    logs into its own directory.
    """
    home = box.root / "replay"
    home.mkdir(parents=True)
    body = {"conversationId": cid, "hookEventName": "Stop", "modelName": model,
            "lastUserInput": "replay", "executionNum": REPLAY_NUMBER,
            "terminationReason": REPLAY_REASON, "fullyIdle": True, "continuationActive": False,
            "error": REPLAY_TEXT}
    argv = (sandbox or box.bwrap(tap=False, live=True, cwd=home)) + box.launch(
        str(box.installed / "hook.py"), "Stop")
    proc = subprocess.run(argv, cwd=home, input=json.dumps(body).encode(),
                          capture_output=True, timeout=60, env=env)
    raw, lines = read_log(home / LOG_NAME)
    return {"taps": [{"rc": proc.returncode, "stdout": proc.stdout, "stderr": proc.stderr}],
            "lines": lines, "raw": raw, "root": str(home)}


def usage_summary(lines):
    """Step index and usage of each PostInvocation line: numbers and fixed words only."""
    return [{"step": line["payload"].get("initialNumSteps"), "usage": line.get("usage")}
            for line in lines if type(line) is dict and line.get("hook") == "PostInvocation"
            and type(line.get("payload")) is dict]


def tool_summary(lines):
    """Step index, status, and name of each PostToolUse line: numbers and fixed words only."""
    return [{"step": line["payload"].get("stepIdx"), "status": line.get("tool"),
             "name": line["payload"]["toolCall"].get("name")
             if type(line["payload"].get("toolCall")) is dict else None}
            for line in lines if type(line) is dict and line.get("hook") == "PostToolUse"
            and type(line.get("payload")) is dict]


def replies_seen(buf, marks):
    """Whether each expected reply was rendered after its turn asked for it.

    A mark is an offset in the raw render buffer, taken before that turn's
    prompt was typed, so each reply is looked up from its own turn's mark
    to the end of the session: a word rendered before the turn was asked is
    not its reply. The lookup runs to the end because agy may paint a reply
    completely only in a later full screen. Observed on 2026-11-27: a
    streamed `probe-` was erased, and the whole word came only with a full
    repaint in the following turn.
    """
    def seen(reply):
        return reply in buf[marks.get(reply, len(buf)):]

    return {"plain": seen(REPLY_PLAIN), "tool": seen(REPLY_TOOL), "fail": seen(REPLY_FAIL)}


def run_session(box, agy_path, scratch, tag, turns, resume=(), broken=False):
    """One agy launch in the sandbox: the onboarding walk, `turns` prompts, then /quit.

    Returns the render buffer, the reply marks, the hook names logged after
    the composer and after each turn, and the exit code. `resume` continues
    the conversation an earlier launch left in the profile. A turn is done
    once its Stop is logged (or tapped, for the broken plugin), counted from
    where this launch started.
    """
    def stops():
        if broken:  # the broken handler writes no log line; the tap still sees Stop
            return sum(tap["event"] == "Stop" for tap in read_taps(box.tap))
        return hook_names(box.hooklog).count("Stop")

    argv = (["timeout", "--foreground", "-k", "5s", "300s"]
            + box.bwrap(tap=True, live=True)
            + box.launch(agy_path, "--log-file", "/dev/null", *resume))
    tui = Tui(argv, box.workspace, scratch / f"{tag}.render.log")
    marks, snapshots = {}, []
    try:
        tui.reach_composer()
        snapshots.append(hook_names(box.hooklog))
        ended = stops()
        for index, (prompt, reply) in enumerate(turns, start=1):
            marks[reply] = tui.turn(prompt, lambda: stops() >= ended + index)
            tui.settle()
            snapshots.append(hook_names(box.hooklog))
        exit_code = tui.quit()
    finally:
        tui.close()
    return tui.buf, marks, snapshots, exit_code


def scenario_report(checks, lines, replay, lf, snapshots, taps, **extra):
    """The result of one scenario: its checks and the metadata-only summaries --human prints."""
    return {
        "verdict": "pass" if all(item["ok"] for item in checks) else "fail",
        "checks": checks,
        **summarize(snapshots, taps),
        "slowest_hook_ms": max((tap["ms"] or 0 for tap in taps), default=0),
        "usage": usage_summary(lines), "replayed": usage_summary(replay["lines"]),
        "tools": tool_summary(lines), "stops": stop_summary(lines),
        "replayed_stops": stop_summary(replay["lines"]),
        "langfuse": None if lf is None else {
            "status": lf["status"], "read": lf["read"], "visible_after_s": lf["visible_after_s"],
            "trace_id": None if not lf["rows"] else lf["rows"][0].get("traceId"),
            "session_id": lf["cid"], "session_read": lf.get("session_read"),
            "session_traces": lf.get("session_traces"), "leaked": lf.get("leaked"),
            "cost": cost_state(lf["rows"]),
            "rows": [] if lf.get("leaked") else [shown(row) for row in lf["rows"]]},
        "payload_keys": {event: sorted({key
                                        for line in lines
                                        if type(line) is dict and line.get("hook") == event
                                        and type(line.get("payload")) is dict
                                        for key in line["payload"]})
                         for event in EVENTS},
        **extra,
    }


def resume_scenario(box, scratch, agy_path, hook, langfuse, since):
    """Two launches on one profile: a new conversation, then the same conversation resumed.

    The trace is read after the first launch and again after the second, so
    the rows of the first read can be compared with what the resumed turn
    added. The untrusted records are then replayed into a conversation of
    the gate's own that never had a SessionStart: what the hook sends for a
    conversation that began untraced.
    """
    opening, resumed = TURNS["resume"]
    buf, marks, shots, exit_code = run_session(box, agy_path, scratch, "resume-first", [opening])
    lines = read_log(box.hooklog)[1]
    cid = conversation_of(lines)
    if cid is None:
        raise GateError("the first launch logged no conversation to resume")
    before = fetch_rows(hook, langfuse[1], lines, since, langfuse[2]) if langfuse else None
    again, again_marks, again_shots, exit_again = run_session(
        box, agy_path, scratch, "resume-again", [resumed], resume=("--conversation", cid))
    replies = {"tool": REPLY_TOOL in clean(buf[marks[REPLY_TOOL]:]),
               "resume": REPLY_RESUME in clean(again[again_marks[REPLY_RESUME]:])}

    raw, lines = read_log(box.hooklog)
    first = lines[:len(shots[1])]   # what the first launch logged, before anything was resumed
    named = [line["payload"] for line in lines
             if type(line) is dict and type(line.get("payload")) is dict]
    models = {item["modelName"] for item in named if type(item.get("modelName")) is str}
    transcript = newest_records(box.transcript(cid))
    replay = replay_untrusted(box, str(uuid.uuid4()), models.pop() if models else "unknown")
    lf = fetch_rows(hook, langfuse[1], lines, since, langfuse[2]) if langfuse else None
    rootless = fetch_rows(hook, langfuse[1], replay["lines"], since, langfuse[2]) if langfuse else None
    evidence = {"lines": lines, "raw": raw, "taps": read_taps(box.tap),
                "snapshots": [shots[0], shots[1], again_shots[0], again_shots[1]],
                "exits": [exit_code, exit_again], "replies": replies, "first": first,
                "resumed": cid, "lf": lf, "before": before, "rootless": rootless,
                "calls": model_calls(transcript), "kinds": step_kinds(transcript), "replay": replay}
    checks = resume_checks(evidence)
    (scratch / "resume.rows.json").write_text(json.dumps(rows_to_keep(lf), indent=1) + "\n")
    return scenario_report(
        checks, lines, replay, lf, evidence["snapshots"], evidence["taps"],
        resumed={"conversation": cid, "rows_before": None if not before else len(before["rows"]),
                 "sessions": [{"exit": exit_code, "hooks": len(first)},
                              {"exit": exit_again, "hooks": len(lines) - len(first)}]},
        rootless=None if not rootless else {
            "conversation": rootless["cid"], "status": rootless["status"], "read": rootless["read"],
            "rows": [shown(row) for row in rows_to_keep(rootless)]})


def run_scenario(name, repo_plugin, scratch, agy_path, hook=None, langfuse=None, via_env=False):
    box = Sandbox(scratch / name, langfuse, via_env)
    box.build()
    plugin_dir = Path(repo_plugin)
    if name == "broken":
        plugin_dir = box.root / "plugin-broken"
        broken_copy(repo_plugin, plugin_dir)
        (box.tap / f"fault.{CLOSED_STDOUT_EVENT}.close-stdout").write_text("")
    check_bundle(plugin_dir)
    box.install(agy_path, plugin_dir)
    if name == "error":
        write_injector(box.root / "injector", box.tap)
        box.install(agy_path, box.root / "injector", INJECTOR_NAME)

    since = time.time()
    if name == "resume":
        return resume_scenario(box, scratch, agy_path, hook, langfuse, since)
    buf, marks, snapshots, exit_code = run_session(box, agy_path, scratch, name, TURNS[name],
                                                   broken=name == "broken")
    replies = replies_seen(buf, marks)
    if name == "broken":   # only the turn with a tool call was sent
        replies = {"tool": replies["tool"]}
    raw, lines = read_log(box.hooklog)
    taps = read_taps(box.tap)
    calls, kinds, replay = None, None, {"taps": [], "lines": [], "raw": b"", "root": str(box.root)}
    if name != "broken":
        cid = conversation_of(lines)
        named = [line["payload"] for line in lines
                 if type(line) is dict and type(line.get("payload")) is dict]
        models = {item["modelName"] for item in named if type(item.get("modelName")) is str}
        if name == "healthy":
            transcript = newest_records(box.transcript(cid)) if cid else None
            calls, kinds = model_calls(transcript), step_kinds(transcript)
            if cid and len(models) == 1:
                replay = replay_untrusted(box, cid, models.pop())
        elif cid and len(models) == 1:
            replay = replay_error(box, cid, models.pop())
    held = lines + replay["lines"]
    lf = fetch_rows(hook, langfuse[1], held, since, langfuse[2]) if name != "broken" and langfuse else None
    evidence = {"lines": lines, "raw": raw, "taps": taps,
                "snapshots": snapshots, "exit": exit_code, "replies": replies, "lf": lf,
                "calls": calls, "kinds": kinds, "replay": replay,
                "stated": read_stated(box.tap / STATED_NAME) if name == "error" else None}
    checks = {"healthy": healthy_checks, "broken": broken_checks,
              "error": error_checks}[name](evidence)
    (scratch / f"{name}.rows.json").write_text(json.dumps(rows_to_keep(lf), indent=1) + "\n")
    return scenario_report(checks, lines, replay, lf, snapshots, taps)


# ---- offline self-test ----------------------------------------------------

CID = "11111111-2222-4333-8444-555555555555"
FRESH = "99999999-8888-4777-8666-555555555555"   # a conversation that never had a SessionStart
SESSION_HELD = {"leaked": [], "session_status": 200, "session_read": "v2",
                "session_traces": [uuid.UUID(CID).hex]}   # what a read of CID's session returns
SENT = {"status": "ok", "attempts": 1, "ms": 95}


def altered(value):
    """A value of the same rough kind as `value`, but not it: what a re-sent unit would read like."""
    if type(value) is dict:
        return {"input": -1}
    if type(value) in (int, float):
        return value + 1
    return None if value is not None else "changed"


def field(row, key):
    """One shown field of `row`, read where Langfuse keeps it."""
    return metadata_key(row, key) if key in SHOWN_KEYS else row.get(key)


def rewrite(row, key, value):
    """Set one shown field of `row` where Langfuse keeps it."""
    if key in SHOWN_KEYS:
        row["metadata"][key] = value
    else:
        row[key] = value


def line(hook, configured=False, usage=None, tool=None, stop=None, **payload):
    result = {"hook": hook, "ts": "2026-11-24T18:00:00.000001Z",
              "payload": {"conversationId": CID, "hookEventName": hook, "modelName": "m",
                          "lastUserInput": "[redacted 12ch]", **payload},
              "send": dict(SENT if configured else UNSENT)}
    if usage is not None:
        result["usage"] = usage
    if tool is not None:
        result["tool"] = tool
    if stop is not None:
        result["stop"] = stop
    return result


def records():
    """What the good session's transcript holds for its five model calls."""
    return {1: {"input": 9550, "output": 96, "cacheRead": 0, "model": "m"},
            3: {"input": 11945, "output": 258, "cacheRead": 7493, "model": "m"},
            5: {"input": 2334, "output": 2073, "cacheRead": 29459, "model": "m"},
            7: {"input": 2300, "output": 60, "cacheRead": 30110, "model": "m"},
            9: {"input": 2400, "output": 8, "cacheRead": 30900, "model": "m"}}


def kinds():
    """What the good session's transcript holds for every step: source, type, and status."""
    user = {"source": "USER_EXPLICIT", "type": "USER_INPUT", "status": "DONE"}
    model = {"source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE"}
    ok, failed = {**TOOL_RECORD, "status": "DONE"}, {**TOOL_RECORD, "status": "ERROR"}
    return {step: dict(kind) for step, kind in
            {0: user, 1: model, 2: user, 3: model, 4: ok, 5: model, 6: user, 7: model, 8: failed,
             9: model}.items()}


def row(span_id, kind, name, parent=None, model=None, usage=None, level="DEFAULT", capture=None,
        tool=None, step=None, reason=None, number=None, message=None, cid=CID,
        input=None, output=None):
    """One Observations API v2 row, shaped as Langfuse returns it."""
    metadata = {"attributes": {}, "resourceAttributes": {"service.name": "agy-langfuse"}}
    if capture:
        metadata["captureStatus"] = capture
    if tool:
        metadata["toolStatus"] = tool
    if step is not None:
        metadata["stepIdx"] = step
    if reason is not None:
        metadata["terminationReason"] = reason
    if number is not None:
        metadata["executionNum"] = number
    return {"id": span_id, "traceId": uuid.UUID(cid).hex, "parentObservationId": parent,
            "type": kind, "name": name, "startTime": "2026-11-24T18:00:01.000000Z",
            "endTime": "2026-11-24T18:00:01.000000Z", "sessionId": cid, "traceName": ROOT_NAME,
            "model": model, "level": level, "usageDetails": usage, "input": input,
            "output": output,
            "statusMessage": message, "costDetails": {}, "calculatedTotalCost": None,
            "metadata": metadata}


def good_rows():
    """Eleven rows for the session, then one warning generation per replay.

    The content values are what the hook now captures (ADR-0006): each
    trusted generation carries its input and output, each tool call its
    arguments and result or error text; the warning generations carried an
    untrusted record, so they carry none.
    """
    root, held = "a" * 16, records()
    counted = {step: {key: held[step][key] for key in COUNTERS} for step in held}
    for details in counted.values():
        details["total"] = sum(details.values())
    # The backend's reads return the captured content as parsed JSON (observed
    # on 4.72.0 legacy reads, 2026-11-27): the wire carries JSON strings, the
    # rows hold the objects they parse to.
    gen_in = [{"role": "user", "content": "alpha-one"}]
    gen_out = {"content": "probe-ok", "thinking": "hmm",
               "toolCalls": [{"name": "read_file", "args": "ls"}]}
    tool_in = {"path": "probe-target.txt"}
    tool_out = {"content": "probe-ok"}
    tool_error = {"error": "probe-missing.txt: not found"}

    def generation(step):
        return row(generation_id(CID, step), "GENERATION", "agy-model-call", root, "m",
                   counted[step], input=gen_in, output=gen_out)

    return [row(root, "AGENT", ROOT_NAME),
            generation(1),
            row("c" * 16, "SPAN", "agy-turn-end", root, reason="NO_TOOL_CALL", number=0),
            row(tool_id(CID, "c"), "TOOL", "read_file", root, tool="ok", step=4,
                input=tool_in, output=tool_out),
            generation(3),
            generation(5),
            row("g" * 16, "SPAN", "agy-turn-end", root, reason="NO_TOOL_CALL", number=0),
            row(tool_id(CID, "d"), "TOOL", "read_file", root, level="ERROR", tool="failed",
                step=8, input=tool_in, output=tool_error),
            generation(7),
            generation(9),
            row("k" * 16, "SPAN", "agy-turn-end", root, reason="NO_TOOL_CALL", number=0)] + [
        row(generation_id(CID, step), "GENERATION", "agy-model-call", root, "m", {}, "WARNING",
            "unavailable") for step in replay_steps()]


def good_healthy(configured=True):
    stop = dict(executionNum=0, terminationReason="NO_TOOL_CALL", fullyIdle=True,
                continuationActive=False)
    held = records()

    def call(step, num=0):
        return line("PostInvocation", configured, {"status": "ok", **held[step]},
                    invocationNum=num, initialNumSteps=step)

    def tool(step, call_id, status, error):
        return line("PostToolUse", configured, stepIdx=step, error=error, tool={"status": status},
                    toolCall={"id": call_id, "name": "read_file", "args": "[redacted]"})

    lines = [line("SessionStart", configured),
             call(1),
             line("Stop", configured, stop={"status": "ok"}, **stop),
             tool(4, "c", "ok", ""),
             call(3),
             call(5, num=1),
             line("Stop", configured, stop={"status": "ok"}, **stop),
             tool(8, "d", "failed", "[redacted 37ch]"),
             call(7),
             call(9, num=1),
             line("Stop", configured, stop={"status": "ok"}, **stop)]
    replayed = [line("PostInvocation", configured, {"status": "unavailable", "reason": reason},
                     invocationNum=0, initialNumSteps=step)
                for step, (_, reason) in zip(replay_steps(), UNTRUSTED)]
    replay = {"lines": replayed, "root": "/tmp/agy-langfuse-gate.x/healthy",
              "raw": b"".join(json.dumps(item).encode() + b"\n" for item in replayed),
              "taps": [{"rc": 0, "stdout": b"{}\n", "stderr": b""} for _ in replayed]}
    return {
        "lines": deepcopy(lines),
        "raw": b"".join(json.dumps(item).encode() + b"\n" for item in lines),
        "taps": [{"event": item["hook"], "rc": 0, "ms": 120, "stdout": b"{}\n", "stderr": b""}
                 for item in lines],
        "snapshots": [["SessionStart"], ["SessionStart", "PostInvocation", "Stop"],
                      [item["hook"] for item in lines[:7]], [item["hook"] for item in lines]],
        "exit": 0, "replies": {"plain": True, "tool": True, "fail": True},
        "calls": deepcopy(held), "kinds": kinds(), "replay": deepcopy(replay),
        "lf": {"cid": CID, "rows": good_rows(), "status": 200, "read": "v2",
               "visible_after_s": 1.0, **SESSION_HELD}
        if configured else None,
    }


def good_broken():
    taps = [{"event": event, "rc": 0, "ms": 120, "stdout": b"{}\n", "stderr": b""}
            for event in EVENTS]
    taps[2]["stdout"] = None  # PostToolUse ran with stdout closed
    return {"lines": [], "raw": b"", "taps": taps, "exit": 0, "replies": {"tool": True}}


def good_error(configured=True):
    """The session the gate ended with an injected error, as agy states it; then the replayed error ending."""
    stated = {"terminationReason": INJECT_REASON, "executionNum": 0, "error": ""}
    lines = [line("SessionStart", configured),
             line("Stop", configured, stop={"status": "ok"}, executionNum=0,
                  terminationReason=INJECT_REASON, fullyIdle=True, continuationActive=False, error="")]
    replayed = [line("Stop", configured, stop={"status": "error"}, executionNum=REPLAY_NUMBER,
                     terminationReason=REPLAY_REASON, fullyIdle=True, continuationActive=False,
                     error="[redacted %dch]" % len(REPLAY_TEXT))]
    root = "a" * 16
    rows = [row(root, "AGENT", ROOT_NAME),
            row("c" * 16, "SPAN", "agy-turn-end", root, reason=INJECT_REASON, number=0),
            # The replayed ending's error text is content now: the hook exports
            # it as the row's status message (ADR-0006).
            row("e" * 16, "SPAN", "agy-turn-end", root, level="ERROR", reason=REPLAY_REASON,
                number=REPLAY_NUMBER, message=REPLAY_TEXT)]
    return {
        "lines": deepcopy(lines),
        "raw": b"".join(json.dumps(item).encode() + b"\n" for item in lines),
        "taps": [{"event": item["hook"], "rc": 0, "ms": 120, "stdout": b"{}\n", "stderr": b""}
                 for item in lines],
        "exit": 0, "stated": dict(stated),
        "replay": {"lines": deepcopy(replayed),
                   "taps": [{"rc": 0, "stdout": b"{}\n", "stderr": b""}],
                   "raw": b"".join(json.dumps(item).encode() + b"\n" for item in replayed),
                   "root": "/tmp/agy-langfuse-gate.x/error/replay"},
        "lf": {"cid": CID, "rows": rows, "status": 200, "read": "v2", "visible_after_s": 1.0,
               **SESSION_HELD}
        if configured else None,
    }


def resume_kinds():
    """What the resumed conversation's transcript holds for every step: source, type, and status."""
    user = {"source": "USER_EXPLICIT", "type": "USER_INPUT", "status": "DONE"}
    model = {"source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE"}
    tool = {**TOOL_RECORD, "status": "DONE"}
    system = {"source": "SYSTEM", "type": "SYSTEM_MESSAGE", "status": "DONE"}
    return {step: dict(kind) for step, kind in
            {0: user, 1: model, 2: tool, 3: model, 4: user, 5: system, 6: model, 7: tool, 8: model}.items()}


def good_resume(configured=True):
    """A conversation opened with one tool turn, then resumed with another; then the root-less replays."""
    stop = dict(executionNum=0, terminationReason="NO_TOOL_CALL", fullyIdle=True,
                continuationActive=False, error="")
    # The resumed turn's first invocation gets a system message under its own index, so its
    # record sits at 6, not 5 (observed on 1.5.16).
    held = {step: {"input": 900 * step + 50, "output": step, "cacheRead": 0 if step == 1 else 700 * step,
                   "model": "m"} for step in (1, 3, 6, 8)}

    def call(start, num=0, record=None):
        """One PostInvocation line: the invocation starts at `start` and reads `record`."""
        return line("PostInvocation", configured, {"status": "ok", **held[record or start]},
                    invocationNum=num, initialNumSteps=start)

    def usage(step):
        details = {key: held[step][key] for key in COUNTERS}
        details["total"] = sum(details.values())
        return details

    root = root_id(CID)
    opening = [line("SessionStart", configured),
               line("PostToolUse", configured, stepIdx=2, error="", tool={"status": "ok"},
                    toolCall={"id": "c", "name": "read_file", "args": "[redacted]"}),
               call(1), call(3, 1),
               line("Stop", configured, stop={"status": "ok"}, **stop)]
    added = [line("PostToolUse", configured, stepIdx=7, error="", tool={"status": "ok"},
                  toolCall={"id": "d", "name": "read_file", "args": "[redacted]"}),
             call(5, record=6), call(8, 1),
             line("Stop", configured, stop={"status": "ok"}, **stop)]
    gen_in = [{"role": "tool", "content": "TOOL-OUTPUT-SENTINEL"}]
    gen_out = {"content": "probe-ok"}
    first_rows = [row(root, "AGENT", ROOT_NAME),
                  row(tool_id(CID, "c"), "TOOL", "read_file", root, tool="ok", step=2),
                  row(generation_id(CID, 1), "GENERATION", "agy-model-call", root, "m", usage(1),
                      input=gen_in, output=gen_out),
                  row(generation_id(CID, 3), "GENERATION", "agy-model-call", root, "m", usage(3),
                      input=gen_in, output=gen_out),
                  row("c" * 16, "SPAN", "agy-turn-end", root, reason="NO_TOOL_CALL", number=0)]
    added_rows = [row(tool_id(CID, "d"), "TOOL", "read_file", root, tool="ok", step=7),
                  row(generation_id(CID, 5), "GENERATION", "agy-model-call", root, "m", usage(6),
                      input=gen_in, output=gen_out),
                  row(generation_id(CID, 8), "GENERATION", "agy-model-call", root, "m", usage(8),
                      input=gen_in, output=gen_out),
                  row("g" * 16, "SPAN", "agy-turn-end", root, reason="NO_TOOL_CALL", number=0)]
    replayed = [line("PostInvocation", configured, {"status": "unavailable", "reason": reason},
                     invocationNum=0, initialNumSteps=step, conversationId=FRESH)
                for step, (_, reason) in zip(replay_steps(), UNTRUSTED)]
    read = {"status": 200, "read": "v2", "visible_after_s": 1.0, **SESSION_HELD}
    lines = deepcopy(opening) + deepcopy(added)   # as read back: one log, sliced per launch
    return {
        "lines": lines,
        "raw": b"".join(json.dumps(item).encode() + b"\n" for item in lines),
        "taps": [{"event": item["hook"], "rc": 0, "ms": 120, "stdout": b"{}\n", "stderr": b""}
                 for item in lines],
        "snapshots": [[], [item["hook"] for item in opening], [item["hook"] for item in opening],
                      [item["hook"] for item in lines]],
        "exits": [0, 0], "replies": {"tool": True, "resume": True}, "first": lines[:len(opening)],
        "resumed": CID, "calls": {step: dict(held[step]) for step in (1, 3, 6, 8)}, "kinds": resume_kinds(),
        "replay": {"lines": replayed, "root": "/tmp/agy-langfuse-gate.x/resume/replay",
                   "raw": b"".join(json.dumps(item).encode() + b"\n" for item in replayed),
                   "taps": [{"rc": 0, "stdout": b"{}\n", "stderr": b""} for _ in replayed]},
        "before": {"cid": CID, "rows": deepcopy(first_rows), **read} if configured else None,
        "lf": {"cid": CID, "rows": deepcopy(first_rows) + deepcopy(added_rows), **read}
        if configured else None,
        "rootless": {"cid": FRESH, "rows": [
            row(generation_id(FRESH, step), "GENERATION", "agy-model-call", root_id(FRESH), "m",
                {}, "WARNING", "unavailable", cid=FRESH) for step in replay_steps()], **read,
            "session_traces": [uuid.UUID(FRESH).hex]}
        if configured else None,
    }


def mutations():
    healthy = [
        ("session.completed", lambda e: e.__setitem__("exit", 124)),
        ("session.completed", lambda e: e["replies"].__setitem__("fail", False)),
        ("log.shape", lambda e: e["lines"][0].__setitem__("stdout", "x")),
        ("log.timestamp", lambda e: e["lines"][2].__setitem__("ts", "yesterday")),
        ("log.timestamp", lambda e: e["lines"][2].__setitem__("ts", "2026-11-23T18:00:00.000001Z")),
        ("log.event-name", lambda e: e["lines"][1]["payload"].__setitem__("hookEventName", "Stop")),
        ("log.conversation", lambda e: e["lines"][1]["payload"].__setitem__("conversationId", "other")),
        ("log.allow-list", lambda e: e["lines"][2]["payload"].__setitem__("workspacePaths", ["/x"])),
        ("log.allow-list", lambda e: e["lines"][3]["payload"]["toolCall"].__setitem__("output", "x")),
        ("log.metadata-only", lambda e: e["lines"][1]["payload"].__setitem__("lastUserInput", "alpha-one")),
        ("log.metadata-only", lambda e: e.__setitem__("raw", e["raw"] + b"probe-target\n")),
        ("log.metadata-only", lambda e: e["lines"][3]["payload"].__setitem__("error", "exit status 1")),
        ("log.metadata-only", lambda e: e["lines"][7]["payload"].__setitem__(
            "error", "probe-missing.txt: not found")),
        ("log.shape", lambda e: e["lines"][2].__setitem__("tool", {"status": "ok"})),
        ("log.shape", lambda e: e["lines"][7].pop("tool")),
        ("log.shape", lambda e: e["lines"][2].pop("stop")),
        ("stop.ended", lambda e: e["lines"][2].__setitem__("stop", "ok")),
        ("stop.ended", lambda e: e["lines"][2]["stop"].__setitem__("status", "error")),
        ("stop.ended", lambda e: e["lines"][2].__setitem__("stop", {"status": "unavailable"})),
        ("stop.ended", lambda e: e["lines"][2]["payload"].__setitem__("terminationReason", "USER_CANCELED")),
        ("stop.ended", lambda e: e["lines"][6]["payload"].__setitem__("error", "[redacted 19ch]")),
        ("stop.ended", lambda e: e["lines"][10]["payload"].pop("executionNum")),
        ("dispatch.session-start", lambda e: e["snapshots"][3].append("SessionStart")),
        ("dispatch.turn-1", lambda e: e["snapshots"][1].append("PostToolUse")),
        ("dispatch.turn-2", lambda e: e["snapshots"][2].pop()),
        ("dispatch.turn-3", lambda e: e["snapshots"][3].pop()),
        ("dispatch.turn-3", lambda e: e["snapshots"][2].append("PostToolUse")),
        ("dispatch.turn-3", lambda e: e["lines"][7]["payload"]["toolCall"].__setitem__("name", "list_dir")),
        ("dispatch.all-four", lambda e: [e["snapshots"][3].remove("PostToolUse") for _ in range(2)]),
        ("tap.count", lambda e: e["taps"].pop()),
        ("tap.exit-zero", lambda e: e["taps"][4].__setitem__("rc", 1)),
        ("tap.stdout", lambda e: e["taps"][4].__setitem__("stdout", b"{}\nnoise\n")),
        ("tap.stderr", lambda e: e["taps"][4].__setitem__("stderr", b"Traceback")),
        ("log.shape", lambda e: e["lines"][1].pop("usage")),
        ("log.shape", lambda e: e["lines"][2].__setitem__("usage", {"status": "unavailable"})),
        ("transcript.records", lambda e: e.__setitem__("calls", None)),
        ("transcript.records", lambda e: [e["calls"].pop(key) for key in (1, 3, 5, 7)]),
        ("usage.matched", lambda e: e["lines"][1]["usage"].__setitem__("input", 0)),
        ("usage.matched", lambda e: e["lines"][4]["usage"].__setitem__("cacheRead", 0)),
        ("usage.matched", lambda e: e["lines"][1]["usage"].__setitem__(
            "cacheRead", e["calls"][3]["cacheRead"])),
        ("usage.matched", lambda e: e["lines"][1].__setitem__(
            "usage", {"status": "unavailable", "reason": "no-record"})),
        ("usage.matched", lambda e: e["lines"][1]["usage"].__setitem__("model", "other")),
        ("usage.matched", lambda e: e["lines"][4]["payload"].__setitem__("initialNumSteps", 5)),
        ("usage.matched", lambda e: e["calls"].__setitem__(7, e["calls"][5])),
        ("usage.matched", lambda e: [e["lines"].pop(index) for index in (9, 8, 5, 4)]
         + [e["calls"].pop(key) for key in (3, 5, 7, 9)]),
        ("usage.unavailable", lambda e: e["replay"]["lines"][0]["usage"].__setitem__("status", "ok")),
        ("usage.unavailable", lambda e: e["replay"]["lines"][1]["usage"].__setitem__(
            "reason", "unreadable")),
        ("usage.unavailable", lambda e: e["replay"]["lines"][2]["usage"].__setitem__("input", 0)),
        ("usage.unavailable", lambda e: e["replay"]["taps"][0].__setitem__("rc", 1)),
        ("usage.unavailable", lambda e: e["replay"]["taps"][1].__setitem__("stdout", b"{}\nnoise\n")),
        ("usage.unavailable", lambda e: e["replay"]["taps"][2].__setitem__("stderr", b"Traceback")),
        ("usage.unavailable", lambda e: e["replay"]["lines"].pop()),
        ("usage.unavailable", lambda e: e["replay"]["taps"].pop()),
        ("usage.unavailable", lambda e: e["replay"]["lines"][0]["payload"].__setitem__(
            "transcriptPath", "/x")),
        ("usage.unavailable", lambda e: e["replay"].__setitem__(
            "raw", e["replay"]["raw"] + e["replay"]["root"].encode())),
        ("usage.unavailable", lambda e: e["replay"]["lines"][1]["payload"].__setitem__(
            "initialNumSteps", 5)),
        ("usage.unavailable", lambda e: e["replay"]["lines"][2].__setitem__("stdout", "{}")),
        ("tool.status", lambda e: e["lines"][3]["tool"].__setitem__("status", "failed")),
        ("tool.status", lambda e: e["lines"][7]["tool"].__setitem__("status", "ok")),
        ("tool.status", lambda e: e["lines"][3].pop("tool")),
        ("tool.step-correlated", lambda e: e["lines"].pop(3)),
        ("tool.status", lambda e: e["lines"][7]["payload"].__setitem__("error", "")),
        ("tool.status", lambda e: e["lines"][7]["payload"].__setitem__("error", "[redacted 0ch]")),
        ("tool.status", lambda e: e["lines"][3]["payload"].__setitem__("error", "[redacted 5ch]")),
        ("tool.step-correlated", lambda e: e.__setitem__("kinds", None)),
        ("tool.step-correlated", lambda e: e["kinds"].pop(8)),
        ("tool.step-correlated", lambda e: e["kinds"][8].__setitem__("type", "PLANNER_RESPONSE")),
        ("tool.step-correlated", lambda e: e["kinds"][4].__setitem__("source", "USER_EXPLICIT")),
        ("tool.step-correlated", lambda e: e["lines"][7]["payload"].__setitem__("stepIdx", 9)),
        ("tool.step-correlated", lambda e: e["lines"][7]["payload"].__setitem__("stepIdx", "8")),
        ("tool.step-correlated", lambda e: e["lines"][7]["payload"].__setitem__("stepIdx", 4)),
        ("tool.step-correlated", lambda e: e["kinds"][8].__setitem__("status", "DONE")),
        ("tool.step-correlated", lambda e: e["kinds"][4].__setitem__("status", "ERROR")),
    ]
    unconfigured = [
        ("send.unconfigured", lambda e: e["lines"][0].__setitem__("send", "unconfigured")),
        ("send.unconfigured", lambda e: e["lines"][1].__setitem__("send", dict(SENT))),
        ("send.unconfigured", lambda e: e["lines"][1]["send"].__setitem__("status", "timeout")),
        ("send.unconfigured", lambda e: e["lines"][1]["send"].__setitem__("attempts", 2)),
        ("send.unconfigured", lambda e: e["replay"]["lines"][0].__setitem__("send", dict(SENT))),
    ]
    exported = [
        ("send.ok", lambda e: e["lines"][0].__setitem__("send", "unconfigured")),
        ("lf.one-trace", lambda e: e["lf"].__setitem__("session_traces", [])),
        ("lf.one-trace", lambda e: e["lf"]["session_traces"].append("0" * 32)),
        ("lf.one-trace", lambda e: e["lf"].__setitem__("session_status", 404)),
        ("lf.pricing", lambda e: e["lf"]["rows"][1].__setitem__("costDetails", {"input": 0.01})),
        ("lf.pricing", lambda e: e["lf"]["rows"][1]["metadata"].__setitem__("pricingSource", "config")),
        ("lf.no-secrets", lambda e: e["lf"].__setitem__("leaked", ["secretKey"])),
        ("send.ok", lambda e: e["lines"][1]["send"].__setitem__("status", "timeout")),
        ("send.ok", lambda e: e["lines"][2].__setitem__("send", {"status": "ok", "attempts": 2, "ms": 5})),
        ("lf.trace", lambda e: e["lf"]["rows"][2].__setitem__("traceId", "0" * 32)),
        ("lf.trace", lambda e: e["lf"]["rows"].clear()),
        ("lf.root", lambda e: e["lf"]["rows"][0].__setitem__("parentObservationId", "x" * 16)),
        ("lf.root", lambda e: e["lf"]["rows"][1].__setitem__("parentObservationId", "other")),
        ("lf.root", lambda e: e["lf"]["rows"].append(row("h" * 16, "AGENT", ROOT_NAME))),
        ("lf.session", lambda e: e["lf"]["rows"][3].__setitem__("sessionId", "other")),
        ("lf.session", lambda e: e["lf"]["rows"][3].__setitem__("traceName", "other")),
        ("lf.observations", lambda e: e["lf"]["rows"][5].__setitem__("type", "SPAN")),
        ("lf.observations", lambda e: e["lf"]["rows"].pop()),
        ("lf.observations", lambda e: e["lf"]["rows"][3].__setitem__("name", "write_file")),
        ("lf.model", lambda e: e["lf"]["rows"][11].__setitem__("model", "other")),
        ("lf.usage", lambda e: e["lf"]["rows"][1].__setitem__("model", "other")),
        ("lf.content", lambda e: e["lf"]["rows"][11].__setitem__("output", "probe-ok")),
        ("lf.content", lambda e: e["lf"]["rows"][7].__setitem__(
            "statusMessage", "probe-missing.txt: not found")),
        ("lf.content", lambda e: [e["lf"]["rows"][1].pop(key) for key in ("input", "output")]),
        ("hook.time-bounded", lambda e: e["taps"][4].__setitem__("ms", 12_000)),
        ("hook.time-bounded", lambda e: e["taps"][4].__setitem__("ms", None)),
        ("send.ok", lambda e: e["replay"]["lines"][0]["send"].__setitem__("status", "timeout")),
        ("lf.generation-id", lambda e: e["lf"]["rows"][1].__setitem__("id", "0" * 16)),
        ("lf.generation-id", lambda e: e["lf"]["rows"][1].__setitem__("id", generation_id(CID, 9))),
        ("lf.generation-id", lambda e: e["lf"]["rows"].pop(11)),
        ("lf.usage", lambda e: e["lf"]["rows"][1]["usageDetails"].__setitem__("input", 0)),
        ("lf.usage", lambda e: e["lf"]["rows"][4]["usageDetails"].__setitem__("cacheRead", 0)),
        ("lf.usage", lambda e: e["lf"]["rows"][1]["usageDetails"].pop("cacheRead")),
        ("lf.usage", lambda e: e["lf"]["rows"][5].__setitem__("usageDetails", {})),
        ("lf.usage", lambda e: e["lf"]["rows"][5].__setitem__("usageDetails", None)),
        ("lf.usage", lambda e: e["lf"]["rows"][5].__setitem__("model", "other")),
        ("lf.usage", lambda e: e["lf"]["rows"][1]["usageDetails"].__setitem__("total", 1)),
        ("lf.usage", lambda e: e["lf"]["rows"][1]["usageDetails"].__setitem__("thinking", 5)),
        ("lf.usage", lambda e: e["lf"]["rows"][1].__setitem__("level", "WARNING")),
        ("lf.unavailable", lambda e: e["lf"]["rows"][11]["usageDetails"].__setitem__("input", 1200)),
        ("lf.unavailable", lambda e: e["lf"]["rows"][12]["usageDetails"].__setitem__("cacheRead", 0)),
        ("lf.unavailable", lambda e: e["lf"]["rows"][11].__setitem__("level", "DEFAULT")),
        ("lf.unavailable", lambda e: e["lf"]["rows"][12]["metadata"].pop("captureStatus")),
        ("lf.unavailable", lambda e: e["lf"]["rows"][2].__setitem__("level", "WARNING")),
        ("lf.unavailable", lambda e: e["lf"]["rows"].pop(13)),
        ("lf.tool", lambda e: e["lf"]["rows"][7]["metadata"].__setitem__("toolStatus", "ok")),
        ("lf.tool", lambda e: e["lf"]["rows"][7]["metadata"].pop("toolStatus")),
        ("lf.tool", lambda e: e["lf"]["rows"][3]["metadata"].__setitem__("stepIdx", 5)),
        ("lf.tool", lambda e: e["lf"]["rows"][3]["metadata"].pop("stepIdx")),
        ("lf.tool", lambda e: e["lf"]["rows"][3]["metadata"].__setitem__("stepIdx", 4.0)),
        ("lf.tool", lambda e: e["lf"]["rows"][7].__setitem__("level", "DEFAULT")),
        ("lf.tool", lambda e: e["lf"]["rows"][3].__setitem__("level", "ERROR")),
        ("lf.outcome", lambda e: e["lf"]["rows"][2].__setitem__("level", "ERROR")),
        ("lf.tool", lambda e: e["lf"]["rows"][7].__setitem__("id", "0" * 16)),
        ("lf.tool", lambda e: e["lf"]["rows"][7].__setitem__("type", "SPAN")),
        ("lf.tool", lambda e: e["lines"].pop(3)),
        ("lf.tool", lambda e: e["lf"]["rows"][3].__setitem__("level", "DEBUG")),
        ("lf.outcome", lambda e: e["lf"]["rows"][2]["metadata"].__setitem__(
            "terminationReason", "USER_CANCELED")),
        ("lf.outcome", lambda e: e["lf"]["rows"][6]["metadata"].__setitem__("executionNum", 1)),
        ("lf.outcome", lambda e: e["lf"]["rows"][10]["metadata"].pop("executionNum")),
        ("lf.outcome", lambda e: e["lf"]["rows"][6]["metadata"].pop("terminationReason")),
        ("lf.outcome", lambda e: e["lf"]["rows"][2].__setitem__("level", "ERROR")),
        ("lf.outcome", lambda e: e["lf"]["rows"][10].__setitem__("statusMessage", STOP_MESSAGE)),
        ("lf.outcome", lambda e: e["lf"]["rows"].pop(2)),
        ("lf.content", lambda e: e["lf"]["rows"][2].__setitem__("statusMessage", "stopped")),
        ("lf.content", lambda e: e["lf"]["rows"][1].__setitem__("statusMessage", STOP_MESSAGE)),
    ]
    broken = [
        ("session.undisturbed", lambda e: e.__setitem__("exit", 1)),
        ("fault.effective", lambda e: e["lines"].append({"hook": "Stop"})),
        ("fault.effective", lambda e: e["taps"].pop(3)),
        ("fault.exit-zero", lambda e: e["taps"][0].__setitem__("rc", 1)),
        ("fault.stderr", lambda e: e["taps"][1].__setitem__("stderr", b"Traceback")),
        ("fault.stdout", lambda e: e["taps"][2].__setitem__("stdout", b"{}\n")),
        ("fault.stdout", lambda e: e["taps"][3].__setitem__("stdout", b"{}")),
    ]
    unsent = [("send.unconfigured", lambda e: e["lines"][0].__setitem__("send", dict(SENT)))]
    error = [
        ("error.session-ended", lambda e: e.__setitem__("exit", 1)),
        ("error.dispatch", lambda e: e["lines"].append(dict(e["lines"][1]))),
        ("error.dispatch", lambda e: e["lines"].pop(0)),
        ("error.dispatch", lambda e: e["lines"].extend([dict(e["lines"][0], hook="PostInvocation")] * 2)),
        ("error.stated", lambda e: e["lines"][1]["stop"].__setitem__("status", "error")),
        ("error.stated", lambda e: e["lines"][1].pop("stop")),
        ("error.stated", lambda e: e["lines"][1]["payload"].__setitem__("terminationReason", "ERROR")),
        ("error.stated", lambda e: e["lines"][1]["payload"].__setitem__("error", "[redacted 19ch]")),
        ("error.stated", lambda e: e["lines"][1]["payload"].pop("executionNum")),
        ("replay.error-stated", lambda e: e["replay"]["lines"][0]["stop"].__setitem__("status", "ok")),
        ("replay.error-stated", lambda e: e["replay"]["lines"][0]["payload"].__setitem__(
            "terminationReason", INJECT_REASON)),
        ("replay.error-stated", lambda e: e["replay"]["lines"][0]["payload"].__setitem__("error", "")),
        ("replay.error-stated", lambda e: e["replay"]["lines"][0]["payload"].__setitem__(
            "error", REPLAY_TEXT)),
        ("replay.error-stated", lambda e: e["replay"]["taps"][0].__setitem__("rc", 1)),
        ("replay.error-stated", lambda e: e["replay"]["taps"][0].__setitem__("stdout", b"{}\nnoise\n")),
        ("replay.error-stated", lambda e: e["replay"]["taps"][0].__setitem__("stderr", b"Traceback")),
        ("replay.error-stated", lambda e: e["replay"]["lines"].pop()),
        ("replay.error-stated", lambda e: e["replay"]["taps"].pop()),
        ("replay.error-stated", lambda e: e["replay"]["lines"][0].__setitem__("stdout", "{}")),
        ("replay.error-stated", lambda e: e["replay"]["lines"][0]["payload"].__setitem__(
            "transcriptPath", "/x")),
        ("replay.error-stated", lambda e: e["replay"].__setitem__(
            "raw", e["replay"]["raw"] + e["replay"]["root"].encode())),
        ("error.forwarded-none", lambda e: e.__setitem__("raw", e["raw"] + INJECT_TEXT.encode())),
        ("error.forwarded-none", lambda e: e["replay"].__setitem__(
            "raw", e["replay"]["raw"] + REPLAY_TEXT.encode())),
        ("log.shape", lambda e: e["lines"][1].__setitem__("usage", {})),
        ("log.metadata-only", lambda e: e["lines"][1]["payload"].__setitem__("error", INJECT_TEXT)),
        ("tap.exit-zero", lambda e: e["taps"][1].__setitem__("rc", 1)),
        ("tap.stdout", lambda e: e["taps"][1].__setitem__("stdout", b'{"decision":"continue"}\n')),
        ("tap.count", lambda e: e["taps"].pop()),
    ]
    exported_error = [
        ("send.ok", lambda e: e["lines"][0].__setitem__("send", dict(UNSENT))),
        ("lf.one-trace", lambda e: e["lf"]["session_traces"].append("0" * 32)),
        ("lf.pricing", lambda e: e["lf"]["rows"][1].__setitem__("costDetails", {"input": 0.01})),
        ("lf.pricing", lambda e: e["lf"]["rows"][1]["metadata"].__setitem__("pricingSource", "config")),
        ("lf.no-secrets", lambda e: e["lf"].__setitem__("leaked", ["host"])),
        ("send.ok", lambda e: e["replay"]["lines"][0].__setitem__("send", dict(UNSENT))),
        ("send.ok", lambda e: e["lines"][0]["send"].__setitem__("attempts", 2)),
        ("lf.trace", lambda e: e["lf"]["rows"][2].__setitem__("traceId", "0" * 32)),
        ("lf.observations", lambda e: e["lf"]["rows"].pop()),
        ("lf.root", lambda e: e["lf"]["rows"][2].__setitem__("parentObservationId", "x" * 16)),
        ("lf.session", lambda e: e["lf"]["rows"][1].__setitem__("sessionId", "other")),
        ("lf.observations", lambda e: e["lf"]["rows"][2].__setitem__("type", "GENERATION")),
        ("lf.outcome", lambda e: e["lf"]["rows"][2].__setitem__("level", "DEFAULT")),
        ("lf.outcome", lambda e: e["lf"]["rows"][1].__setitem__("level", "ERROR")),
        ("lf.outcome", lambda e: e["lf"]["rows"][2].__setitem__("statusMessage", "terminated")),
        ("lf.outcome", lambda e: e["lf"]["rows"][2]["metadata"].pop("terminationReason")),
        ("lf.outcome", lambda e: e["lf"]["rows"][2]["metadata"].__setitem__("executionNum", 0)),
        ("lf.outcome", lambda e: e["lf"]["rows"][1]["metadata"].__setitem__("executionNum", 1)),
        ("lf.error", lambda e: e["lf"]["rows"][0].__setitem__("level", "ERROR")),
        ("lf.forwarded", lambda e: e["lf"]["rows"][2].__setitem__("statusMessage", INJECT_TEXT)),
        ("lf.forwarded", lambda e: e["lf"]["rows"][2].pop("statusMessage")),
        ("lf.forwarded", lambda e: (
            e["stated"].__setitem__("error", "provider exploded, GATE-KEPT-SENTINEL"),
            e["lf"]["rows"][2].__setitem__("statusMessage", e["stated"]["error"]))),
    ]
    resumed = [
        ("session.completed", lambda e: e["exits"].__setitem__(1, 1)),
        ("session.completed", lambda e: e["replies"].__setitem__("resume", False)),
        ("log.shape", lambda e: e["lines"][6].__setitem__("stdout", "x")),
        ("log.metadata-only", lambda e: e["lines"][6]["payload"].__setitem__(
            "lastUserInput", "probe-again")),
        ("log.conversation", lambda e: e["lines"][6]["payload"].__setitem__("conversationId", "other")),
        ("resume.dispatch-first", lambda e: e["snapshots"][1].pop()),
        ("resume.dispatch-first", lambda e: e["snapshots"][1].append("SessionStart")),
        ("resume.dispatch-resumed", lambda e: e["snapshots"][3].append("SessionStart")),
        ("resume.dispatch-resumed", lambda e: e["snapshots"][3].pop()),
        ("resume.dispatch-resumed", lambda e: e["snapshots"][3].append("PostToolUse")),
        ("resume.same-conversation", lambda e: e["lines"][6]["payload"].__setitem__(
            "conversationId", FRESH)),
        ("resume.continues-steps", lambda e: e["lines"][6]["payload"].__setitem__("initialNumSteps", 3)),
        ("resume.continues-steps", lambda e: e["lines"][5]["payload"].__setitem__("stepIdx", 2)),
        ("resume.each-unit-once", lambda e: e["lines"].append(deepcopy(e["lines"][0]))),
        ("resume.each-unit-once", lambda e: e["lines"].append(deepcopy(e["lines"][1]))),
        ("resume.each-unit-once", lambda e: e["lines"][6]["payload"].__setitem__("initialNumSteps", 1)),
        ("resume.each-unit-once", lambda e: e["lines"][5]["payload"]["toolCall"].__setitem__("id", "c")),
        ("tap.exit-zero", lambda e: e["taps"][6].__setitem__("rc", 1)),
        ("tap.count", lambda e: e["taps"].pop()),
        ("stop.ended", lambda e: e["lines"][8]["stop"].__setitem__("status", "error")),
        ("usage.matched", lambda e: e["lines"][6]["usage"].__setitem__("input", 0)),
        ("usage.matched", lambda e: e["calls"].pop(6)),
        ("usage.matched", lambda e: e["kinds"][5].__setitem__("type", "GENERIC")),
        ("usage.matched", lambda e: e["kinds"][5].__setitem__("source", "MODEL")),
        ("usage.unavailable", lambda e: e["replay"]["lines"][0]["usage"].__setitem__("status", "ok")),
    ]
    # One clause each: a hook a launch dispatched twice, a line that names no unit, an empty launch.
    resumed += [
        ("resume.dispatch-first", lambda e: e["snapshots"][1].pop(1)),
        ("resume.dispatch-first", lambda e: e["snapshots"][1].pop(3)),
        ("resume.dispatch-first", lambda e: e["first"][1]["payload"].pop("toolCall")),
        ("resume.dispatch-first", lambda e: e["first"][1]["payload"]["toolCall"].__setitem__("name", "list_dir")),
        ("resume.dispatch-resumed", lambda e: e["snapshots"][3].append("Stop")),
        ("resume.dispatch-resumed", lambda e: e["snapshots"][3].pop(7)),
        ("resume.dispatch-resumed", lambda e: e["lines"][5]["payload"].pop("toolCall")),
        ("resume.dispatch-resumed", lambda e: e["lines"][5]["payload"]["toolCall"].__setitem__("name", "list_dir")),
        ("resume.same-conversation", lambda e: e.__setitem__("first", list(e["lines"]))),
        ("resume.same-conversation", lambda e: [line["payload"].__setitem__("conversationId", FRESH)
                                                 for line in e["lines"]]),
        ("resume.continues-steps", lambda e: e.__setitem__("first", [e["lines"][0], e["lines"][4]])),
        ("resume.continues-steps", lambda e: e.__setitem__("lines", e["lines"][:5])),
        ("resume.continues-steps", lambda e: e["lines"][6]["payload"].__setitem__("initialNumSteps", "5")),
        ("resume.each-unit-once", lambda e: [line.__setitem__("payload", None) for line in e["lines"]]),
    ]
    exported_resume = [
        ("send.ok", lambda e: e["lines"][6]["send"].__setitem__("status", "timeout")),
        ("lf.one-trace", lambda e: e["lf"]["session_traces"].append("0" * 32)),
        ("lf.one-trace", lambda e: e["lf"].__setitem__("session_traces", [])),
        ("lf.pricing", lambda e: e["lf"]["rows"][1].__setitem__("costDetails", {"input": 0.01})),
        ("lf.pricing", lambda e: e["lf"]["rows"][1]["metadata"].__setitem__("pricingSource", "config")),
        ("lf.no-secrets", lambda e: e["lf"].__setitem__("leaked", ["publicKey"])),
        ("lf.rootless", lambda e: e["rootless"].__setitem__("leaked", ["host"])),
        ("send.ok", lambda e: e["replay"]["lines"][0].__setitem__("send", dict(UNSENT))),
        ("send.ok", lambda e: e["lines"][0]["send"].__setitem__("attempts", 2)),
        ("lf.trace", lambda e: e["lf"]["rows"][6].__setitem__("traceId", "0" * 32)),
        ("lf.root", lambda e: e["lf"]["rows"][6].__setitem__("parentObservationId", "x" * 16)),
        ("lf.session", lambda e: e["lf"]["rows"][6].__setitem__("sessionId", "other")),
        ("lf.observations", lambda e: e["lf"]["rows"][5].__setitem__("type", "SPAN")),
        ("lf.content", lambda e: [e["lf"]["rows"][6].pop(key) for key in ("input", "output")]),
        ("lf.outcome", lambda e: e["lf"]["rows"][8]["metadata"].__setitem__(
            "terminationReason", "USER_CANCELED")),
        ("lf.resume.unchanged", lambda e: e["before"]["rows"][2].__setitem__(
            "startTime", "2026-11-24T18:00:09.000000Z")),
        ("lf.resume.unchanged", lambda e: e["lf"]["rows"][2].__setitem__(
            "endTime", "2026-11-24T18:00:09.000000Z")),
        ("lf.resume.unchanged", lambda e: e["lf"]["rows"].pop(2)),
        ("lf.resume.unchanged", lambda e: e["before"]["rows"].append(deepcopy(e["before"]["rows"][0]))),
        ("lf.resume.unchanged", lambda e: e["before"].__setitem__("status", 404)),
        ("lf.resume.new-units", lambda e: e["lf"]["rows"].insert(2, deepcopy(e["lf"]["rows"][2]))),
        ("lf.resume.new-units", lambda e: e["lf"]["rows"].pop(6)),
        ("lf.resume.new-units", lambda e: e["lf"]["rows"][6].__setitem__("type", "SPAN")),
        ("lf.resume.new-units", lambda e: e["lf"]["rows"][6].__setitem__("id", "0" * 16)),
        ("lf.resume.new-units", lambda e: e["lf"]["rows"][5].__setitem__("id", "0" * 16)),
        ("lf.resume.generations", lambda e: e["lf"]["rows"][6]["usageDetails"].__setitem__("input", 0)),
        ("lf.resume.generations", lambda e: e["lf"]["rows"][2].__setitem__("model", "other")),
        ("lf.rootless", lambda e: e["rootless"]["rows"].pop()),
        ("lf.rootless", lambda e: e["rootless"].__setitem__("status", 404)),
        ("lf.rootless", lambda e: e["rootless"]["rows"][0].__setitem__("sessionId", "other")),
        ("lf.rootless", lambda e: e["rootless"]["rows"][1].__setitem__("traceName", "other")),
        ("lf.rootless", lambda e: e["rootless"]["rows"][2].__setitem__("traceId", uuid.UUID(CID).hex)),
        ("lf.rootless", lambda e: e["rootless"]["rows"][0].__setitem__("level", "DEFAULT")),
        ("lf.rootless", lambda e: e["rootless"]["rows"][1].__setitem__("usageDetails", {"input": 0})),
        ("lf.rootless", lambda e: e["rootless"]["rows"][2]["metadata"].pop("captureStatus")),
        ("lf.rootless", lambda e: e["rootless"]["rows"].append(
            row(root_id(FRESH), "AGENT", ROOT_NAME, cid=FRESH))),
        ("lf.rootless", lambda e: e["rootless"]["rows"][0].__setitem__("output", "probe-ok")),
        ("lf.rootless", lambda e: e.__setitem__("rootless", None)),
    ]
    # One clause each: a second read that shows nothing, a unit exported twice, a row of another type.
    exported_resume += [
        ("lf.resume.unchanged", lambda e: e["before"]["rows"].clear()),
        ("lf.resume.new-units", lambda e: e["lf"].__setitem__("cid", "not-a-uuid")),
        ("lf.resume.new-units", lambda e: e["lf"]["rows"][8].__setitem__("type", "AGENT")),
        ("lf.resume.generations", lambda e: e["lines"][6]["payload"].__setitem__("initialNumSteps", "7")),
        ("lf.resume.generations", lambda e: e["lf"]["rows"].insert(6, deepcopy(e["lf"]["rows"][6]))),
        ("lf.rootless", lambda e: e["rootless"]["rows"].append(deepcopy(e["rootless"]["rows"][0]))),
        ("lf.rootless", lambda e: e["rootless"]["rows"][0].__setitem__("id", "0" * 16)),
        ("lf.rootless", lambda e: e["rootless"]["rows"][0].__setitem__("type", "SPAN")),
        ("lf.rootless", lambda e: e["rootless"]["rows"][0].__setitem__("output", "x")),
        ("lf.rootless", lambda e: e["rootless"]["rows"][0].__setitem__("name", "probe-target")),
    ]
    # Every field the first read showed, changed on one row of the second read.
    exported_resume += [("lf.resume.unchanged", lambda e, key=key: rewrite(
        e["lf"]["rows"][1], key, altered(field(e["lf"]["rows"][1], key))))
                        for key in ROW_KEYS + SHOWN_KEYS]
    return [("healthy", healthy + unconfigured, good_healthy(False), healthy_checks),
            ("healthy+langfuse", healthy + exported, good_healthy(True), healthy_checks),
            ("broken", broken, good_broken(), broken_checks),
            ("error", error + unsent, good_error(False), error_checks),
            ("error+langfuse", error + exported_error, good_error(True), error_checks),
            ("resume", resumed + unsent, good_resume(False), resume_checks),
            ("resume+langfuse", resumed + exported_resume, good_resume(True), resume_checks)]


# agy 1.5.16 first-run screens, reduced to the bytes the walk relies on
# (transcribed from recorded renders; no conversation content exists there).
FRAME_BOOT = (b"Welcome to \x1b[1mAntigravity CLI\x1b[m\r\n  Signing in...\r\n"
              b"\x1b[90m dim: press Enter to continue\x1b[m\r\n"
              b"\x1b[32;1m[Next]\x1b[m \x1b[90;22m Navigate\x1b[m "
              b"\x1b[94menter\x1b[m \x1b[90;22m Confirm\x1b[m")
FRAME_TOS = (b"\x1b[1mTerms of Service & Data Use\x1b[m\r\nAI coding agents are known to have certain security risks.\r\n"
             b"\x1b[94m> [x] Yes, I agree to help improve Antigravity CLI by allowing\r\n"
             b"Google to collect and use my Interactions data.\r\n\r\n"
             b"\x1b[34;1m[Previous]\x1b[m      \x1b[32;1m[Done]\x1b[m\r\n"
             b"\x1b[29;24H\x1b[90mToggle\x1b[m")
FRAME_UNCHECK = b"\x1b[15;6H ]\r    "
FRAME_TABS = (b"\x1b[26;3H> \x1b[34;7m Previous \x1b[m\x1b[29;24H\x1b[90mConfirm\x1b[m",
              b"\x1b[26;3H  \x1b[34;1m[Previous]\x1b[m    > \x1b[32;7m Done \x1b[m",
              b"\x1b[15;3H> \x1b[26;19H  \x1b[32;1m[Done]\x1b[m\n\n\n\x08\x08\x08"
              b"\x1b[29;24H\x1b[90mToggle\x1b[m")
FRAME_TRUST = (b"\x1b[33;1mAccessing workspace:\x1b[m\r\n\x1b[1m/tmp/x/workspace\x1b[m\r\n\n"
               b"Do you trust the contents of this project?\r\n"
               b"\x1b[94m> Yes, I trust this folder\x1b[m\r\n\x1b[90mNo, exit\x1b[m")
FRAME_COMPOSER = (b"\x1b[90mAuto mode: edits & safe commands auto-approved (shift+tab to cycle)\x1b[m"
                  b"\r\n\x1b[36;181H\x1b[2mGemini 4 Neon\x1b[m")

# A scripted terminal for --selftest: it answers Enter, Space, and Tab with
# the frames above and records every key it received.
FAKE_TUI = """
import sys, tty
tty.setraw(0)  # agy puts the terminal in raw mode; so must the script
keys, boot, enters, space, tabs = {keys!r}, {boot!r}, {enters!r}, {space!r}, {tabs!r}
out = sys.stdout.buffer
def emit(frame):
    out.write(frame)
    out.flush()
emit(boot)
enters_sent = tabs_sent = 0
while True:
    key = sys.stdin.buffer.read(1)
    if not key:
        break
    with open(keys, "ab") as handle:
        handle.write(key)
    if key == b"\\r" and enters_sent < len(enters):
        emit(enters[enters_sent])
        enters_sent += 1
    elif key == b" ":
        emit(space)
    elif key == b"\\t":
        emit(tabs[tabs_sent % len(tabs)])
        tabs_sent += 1
"""


def replay_walk(boot, enters, space=b"", tabs=(b"",)):
    """Drive reach_composer() against the scripted TUI: (error, keys sent)."""
    Tui.quiet_scale = 0.2
    with tempfile.TemporaryDirectory() as tmp:
        keys = Path(tmp, "keys")
        source = FAKE_TUI.format(keys=str(keys), boot=boot, enters=enters,
                                 space=space, tabs=tabs)
        tui = Tui([sys.executable, "-c", source], tmp, Path(tmp, "render.log"))
        try:
            try:
                tui.reach_composer()
                error = None
            except GateError as caught:
                error = str(caught)
        finally:
            Tui.quiet_scale = 1.0
            tui.close()
        return error, keys.read_bytes() if keys.exists() else b""


def walk_checks():
    """The onboarding walk must send the right keys, or none at all."""
    screens = (FRAME_TOS, FRAME_TRUST, FRAME_COMPOSER)
    cases = [
        ("walk.reaches-composer", FRAME_BOOT, screens, FRAME_UNCHECK, FRAME_TABS,
         None, b"\r \t\t\r\r"),
        ("walk.sends-nothing-at-sign-in",
         b"  Signing in...\r\n\x1b[1mSign in with Google\x1b[m\r\n  > Open browser\r\n",
         screens, FRAME_UNCHECK, FRAME_TABS, "sign-in screen", b""),
        ("walk.never-confirms-a-checked-box", FRAME_BOOT, screens, b"", FRAME_TABS,
         "could not uncheck", b"\r "),
        ("walk.never-presses-enter-until-done-has-focus", FRAME_BOOT, screens, FRAME_UNCHECK,
         (FRAME_TABS[0],) * 3, "could not focus [Done]", b"\r \t\t\t\t\t"),
        ("walk.stops-when-a-screen-ignores-the-key", FRAME_BOOT, (b"",) * 3,
         FRAME_UNCHECK, FRAME_TABS, "rendered nothing", b"\r"),
    ]
    results = []
    for name, boot, enters, space, tabs, expected_error, expected_keys in cases:
        error, keys = replay_walk(boot, enters, space, tabs)
        error_ok = error is None if expected_error is None else expected_error in (error or "")
        results.append(check(name, error_ok and keys == expected_keys,
                             f"error={error!r} keys={keys!r}"))
    return results


def selftest():
    """Good evidence must pass; each mutation must fail its named check."""
    survivors = []
    for scenario, cases, good, run in mutations():
        bad = [item["name"] for item in run(deepcopy(good)) if not item["ok"]]
        print(f"{scenario}: good evidence -> {'accepted' if not bad else 'REJECTED ' + str(bad)}")
        survivors += [(scenario, "good", name) for name in bad]
        for expected, mutate in cases:
            evidence = deepcopy(good)
            mutate(evidence)
            failed = [item["name"] for item in run(evidence) if not item["ok"]]
            detected = expected in failed
            survivors += [] if detected else [(scenario, "mutation", expected)]
            print(f"{scenario}: {expected:22} -> {'rejected' if detected else 'NOT DETECTED'}"
                  f"  failed={failed}")
    good = good_healthy()
    expected = {"counts": {"SessionStart": 1, "PostInvocation": 5, "Stop": 3, "PostToolUse": 2},
                "tap_counts": {"SessionStart": 1, "PostInvocation": 5, "Stop": 3, "PostToolUse": 2}}
    summary = summarize(good["snapshots"], good["taps"])
    item = check("summary.counts-the-whole-session-once", summary == expected, f"summary={summary}")
    survivors += [] if item["ok"] else [("summary", item["name"])]
    print(f"{'ok  ' if item['ok'] else 'FAIL'} {item['name']}  {item['detail']}")
    for item in walk_checks():
        survivors += [] if item["ok"] else [("walk", item["name"])]
        print(f"{'ok  ' if item['ok'] else 'FAIL'} {item['name']}  {item['detail']}")
    print("selftest:", "PASS" if not survivors else f"FAIL {survivors}")
    return 0 if not survivors else 1


# ---- entry point ----------------------------------------------------------

def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--selftest", action="store_true")
    parser.add_argument("--accept-onboarding", action="store_true")
    parser.add_argument("--scenario", choices=("healthy", "broken", "error", "resume"))
    parser.add_argument("--keep", action="store_true")
    parser.add_argument("--human", action="store_true")
    parser.add_argument("--langfuse-config", metavar="PATH")
    parser.add_argument("--langfuse-env", action="store_true")
    parser.add_argument("--preflight", action="store_true")
    args = parser.parse_args(argv)
    if args.selftest:
        return selftest()

    repo = Path(__file__).resolve().parents[1]
    plugin = repo / "plugin"
    hook, langfuse = None, None
    if args.langfuse_config:
        hook = hook_module(plugin)
        try:
            langfuse = load_langfuse(args.langfuse_config, hook)
        except GateError as error:
            print(error, file=sys.stderr)
            return 2
    if args.langfuse_env and not langfuse:
        parser.error("--langfuse-env needs --langfuse-config")
    if args.preflight:
        if not langfuse:
            parser.error("--preflight needs --langfuse-config")
        check = preflight(hook, langfuse[1])
        print(json.dumps(check, sort_keys=True))
        return 0 if check.get("health") == 200 and check.get("projects") == 200 else 1
    if not args.accept_onboarding:
        parser.error("--accept-onboarding is required: a live run completes agy's first-run "
                     "screens inside the sandbox and spends model calls")

    agy_path = shutil.which("agy")
    if not agy_path:
        print("agy is not on PATH", file=sys.stderr)
        return 2
    version = subprocess.run([agy_path, "--version"], capture_output=True, text=True).stdout.strip()
    if version != AGY_VERSION:
        print(f"agy {version} found; this gate is pinned to {AGY_VERSION}", file=sys.stderr)
        return 2
    try:
        check_bundle(plugin)
    except GateError as error:
        print(error, file=sys.stderr)
        return 2

    scratch = Path(tempfile.mkdtemp(prefix="agy-langfuse-gate."))
    scenarios = [args.scenario] if args.scenario else ["healthy", "broken", "error", "resume"]
    report = {"agy": version, "scratch": str(scratch), "scenarios": {},
              "langfuse_config": str(langfuse[0]) if langfuse else None,
              "langfuse_via": None if not langfuse else "env" if args.langfuse_env else "file"}
    for name in scenarios:
        try:
            report["scenarios"][name] = run_scenario(name, plugin, scratch, agy_path,
                                                     hook, langfuse, args.langfuse_env)
        except GateError as error:
            report["scenarios"][name] = {"verdict": "error", "error": str(error)}
    passed = all(item["verdict"] == "pass" for item in report["scenarios"].values())
    (scratch / "report.json").write_text(json.dumps(report, indent=1, sort_keys=True) + "\n")

    if args.human:
        if report["langfuse_via"]:
            print(f"langfuse config by {'environment' if args.langfuse_env else 'file'}")
        for name, result in report["scenarios"].items():
            print(f"[{name}] {result['verdict']}" + (f": {result['error']}" if "error" in result else ""))
            for item in result.get("checks", []):
                print(f"  {'ok  ' if item['ok'] else 'FAIL'} {item['name']}  {item['detail']}")
            if result.get("langfuse"):
                lf = result["langfuse"]
                kinds = dict(Counter(row.get("type") for row in lf["rows"]))
                print(f"  langfuse: read={lf['read']} status={lf['status']} "
                      f"rows={len(lf['rows'])} {kinds} visible_after={lf['visible_after_s']}s "
                      f"traces_of_session={len(lf['session_traces'] or [])} "
                      f"leaked={lf['leaked']} rows_with_cost={lf['cost']['rows_with_cost']}")
                print(f"  trace id {lf['trace_id']}  session id {lf['session_id']}")
            for label in ("usage", "replayed", "tools", "stops", "replayed_stops"):
                for item in result.get(label, []):
                    print(f"  {label}: " + json.dumps(item, sort_keys=True))
            if "slowest_hook_ms" in result:
                print(f"  slowest hook: {result['slowest_hook_ms']} ms")
            if result.get("resumed"):
                print("  resumed: " + json.dumps(result["resumed"], sort_keys=True))
            if result.get("rootless"):
                lost = result["rootless"]
                print(f"  rootless: status={lost['status']} read={lost['read']} rows={len(lost['rows'])}"
                      f"  conversation {lost['conversation']}")
    if passed and not args.keep:
        shutil.rmtree(scratch)
        report["scratch"] = None
    else:
        print(f"scratch kept: {scratch}", file=sys.stderr)
    print(json.dumps(report, indent=1, sort_keys=True))
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
