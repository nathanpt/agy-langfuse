#!/usr/bin/env python3
"""Hook for the agy CLI, with full-content Langfuse export (ADR-0006).

Every invocation answers {} on stdout and exits 0. For a recognized event
it appends one diagnostic line to hooklog.ndjson next to this script:
{"hook": <event>, "ts": <UTC ISO 8601>, "payload": <metadata-only view>,
"send": <what became of the Langfuse export>}. The log keeps its
metadata-only view: prompts, tool arguments, error text, and paths are
never written to it — the log holds markers with lengths, never the text.

When Langfuse is configured, the hook also exports one OpenTelemetry span
(OTLP over HTTP, JSON) to the self-hosted server: SessionStart sends the
same trace. Identifiers stay small — strings of at most 256 characters,
integers no larger than 2^53 - 1. Captured content is bounded separately:
one text field is cut at MAX_CONTENT characters, a span's captured text in
total at MAX_CONTENT_TOTAL, and a cut is marked on the span, never silent.
Langfuse v4 does not deduplicate re-sent ids, so every span is built once,
with fixed ids and timestamps; only its delivery is repeated.

PostInvocation is one model call. Its span carries the token usage of that
call and its content, both read from the transcript record with the same
step index: the context added since the previous model call as input
(the prompt, tool results, a resume's system message), and the reply, its
tool calls, and its thinking as output. The first invocation of a resumed
conversation gets a system message under that index, so its record sits
one step later. agy documents no usage for interactive sessions, so that
record is an internal format: when it is missing, late, unreadable, or not
shaped as expected, the usage is unknown and the content stays off the
span. The span is then sent as a warning without any usage, never with
zeros, and the PostInvocation log line says so.

PostToolUse is one tool call. Its span carries the step index agy gave
the call and whether the call failed, which is what the payload's `error`
field states, plus the call's arguments and its result or error text from
the transcript and the payload. The log keeps only the length. A failed
call is exported at level ERROR.

Stop is the end of one execution of the agent's loop. Its span carries
the termination reason and the execution number agy states, and the
newest reply the transcript holds as its output. agy states an error
twice, by the reason ERROR and by an `error` that is not empty; either
one exports the span at level ERROR, with the error text agy sent as the
status message — the fixed sentence only when agy sent none. The log
keeps only the length.

SessionStart carries the first prompt as the trace input.

Any failure inside the handler is swallowed, so the hook cannot block,
alter, or disturb a session.
"""

import base64
import hashlib
import http.client
import json
import os
import socket
import ssl
import stat
import sys
import threading
import time
import uuid
from datetime import datetime, timezone
from urllib.parse import urlsplit

EVENTS = ("SessionStart", "PostInvocation", "PostToolUse", "Stop")
LOG_NAME = "hooklog.ndjson"
RESPONSE = b"{}\n"
STDIN_KEEP = 1 << 20      # bytes of stdin held in memory
STDIN_CHUNK = 1 << 16     # read size; the rest is drained, not stored
MAX_STRING = 256          # longer strings are not metadata we know
MAX_CONTENT = 1 << 16     # chars of one captured text field; past it the field is cut
MAX_CONTENT_TOTAL = 1 << 18   # chars of captured content per span; past it fields are cut

# Transcript reader: the one undocumented format this plugin reads. A model
# call's record is matched by its step index; its counters and model feed
# the usage, its content fields the generation's input and output
# (ADR-0006). Everything stays bounded here.
TAIL_KEEP = 1 << 22       # bytes read from the end of the transcript
MAX_COUNTER = 1 << 53     # beyond it a number is not exact in JSON consumers
COUNTERS = {"input_tokens": "input", "output_tokens": "output",
            "cache_read_tokens": "cacheRead"}
MAX_TOOL_CALLS = 16       # tool_calls beyond this in one answer are cut

STOP_ERROR_MESSAGE = "agy ended this execution with an error; agy sent no error text"

# Payload keys copied per event, each with the exact type it must have.
COMMON_KEYS = {"conversationId": str, "hookEventName": str, "modelName": str}
EVENT_KEYS = {
    "SessionStart": {},
    "PostInvocation": {"invocationNum": int, "initialNumSteps": int},
    "PostToolUse": {"stepIdx": int},
    "Stop": {"executionNum": int, "terminationReason": str,
             "fullyIdle": bool, "continuationActive": bool},
}

# Langfuse export. No endpoint and no key is built in: an unconfigured
# hook opens no connection at all.
ENV_KEYS = ("LANGFUSE_PUBLIC_KEY", "LANGFUSE_SECRET_KEY", "LANGFUSE_BASE_URL")
CONFIG_FILE = "agy-langfuse/config.json"   # under XDG_CONFIG_HOME, else ~/.config
CONFIG_KEEP = 1 << 12
OTEL_PATH = "/api/public/otel/v1/traces"
USER_AGENT = "agy-langfuse"
ATTEMPTS = 2
ATTEMPT_SECONDS = 4.0     # both attempts must fit the 10 s registered hook timeout
RESPONSE_KEEP = 1 << 16
TRACE_NAME = "agy-conversation"


def hidden(text):
    """Marker that keeps the length and drops the content."""
    return "[redacted %dch]" % len(text)


def known(value):
    """A short string that can serve as an identifier; None otherwise."""
    return value if type(value) is str and 0 < len(value) <= MAX_STRING else None


def count(value):
    """A non-negative integer that is exact as a JSON number; None otherwise.

    The bound the transcript counters have (MAX_COUNTER): an index or a step
    below zero or beyond it is not an identifier the hook will write.
    """
    return value if type(value) is int and 0 <= value < MAX_COUNTER else None


def project(event, payload):
    """Return the metadata-only view of a hook payload."""
    view = {}
    for key, kind in {**COMMON_KEYS, **EVENT_KEYS[event]}.items():
        value = payload.get(key)
        if (type(value) is kind and (kind is not str or len(value) <= MAX_STRING)
                and (kind is not int or count(value) is not None)):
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


def tool_status(payload):
    """What a PostToolUse payload states about its tool call.

    agy documents `error` as present when the tool failed and sends an
    empty string when it did not: absent, null, or empty is "ok", anything
    else is "failed". Without a payload nothing was stated.
    """
    if payload is None:
        return {"status": "unavailable"}
    error = payload.get("error")
    return {"status": "ok" if error is None or error == "" else "failed"}


def stop_status(payload):
    """What a Stop payload states about how its execution ended.

    agy states an error twice: by the termination reason ERROR and by an
    `error` that is present when the loop stopped due to one and an empty
    string otherwise. Either one makes the ending an "error"; with neither
    it is "ok". Without a payload nothing was stated.
    """
    if payload is None:
        return {"status": "unavailable"}
    error = payload.get("error")
    stated = payload.get("terminationReason") == "ERROR" or not (error is None or error == "")
    return {"status": "error" if stated else "ok"}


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


# ---- transcript reader -----------------------------------------------------

def unknown(reason):
    """The usage of a model call whose transcript record cannot be trusted."""
    return {"status": "unavailable", "reason": reason}


def read_tail(path):
    """Return the last TAIL_KEEP bytes of `path`, or None.

    None when the file cannot be read or is not a regular file. A first
    line cut by the bound is left out: agy has not finished writing it.
    """
    fd, cut = None, False
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            return None
        cut = info.st_size > TAIL_KEEP
        if cut:
            os.lseek(fd, info.st_size - TAIL_KEEP, os.SEEK_SET)
        data = os.read(fd, TAIL_KEEP)
    except (OSError, ValueError):
        return None
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
    if cut:
        data = data[data.find(b"\n") + 1:]
    return data


def parse_records(data):
    """Every complete JSON-object line in the tail, oldest first.

    An unterminated last line is still being written, so it is never read.
    """
    records = []
    end = data.rfind(b"\n") + 1
    while end:
        start = data.rfind(b"\n", 0, end - 1) + 1
        try:
            record = json.loads(data[start:end])
        except ValueError:
            record = None
        if type(record) is dict:
            records.append(record)
        end = start
    records.reverse()
    return records


def call_record(records, step):
    """The newest record at `step`, or the one after an inserted system step."""
    record = None
    for candidate in records:
        if type(candidate.get("step_index")) is int and candidate["step_index"] == step:
            record = candidate   # keep walking: the newest occurrence counts
    if system_message(record):   # the step agy inserted: the call's record is the next one
        record = None
        for candidate in records:
            if type(candidate.get("step_index")) is int and candidate["step_index"] == step + 1:
                record = candidate
    return record


def system_message(record):
    """Whether agy inserted a system message under this invocation's step index."""
    return type(record) is dict and (record.get("source"), record.get("type")) == (
        "SYSTEM", "SYSTEM_MESSAGE")


def budget():
    """A fresh per-span content budget: (take, state).

    take(text) admits `text` cut to MAX_CONTENT and to the span's remaining
    MAX_CONTENT_TOTAL, counts what it admits, and marks any cut. Empty and
    non-string values are None; a field cut to nothing is None too.
    """
    state = {"used": 0, "truncated": False}

    def take(text):
        if type(text) is not str or text == "":
            return None
        room = min(MAX_CONTENT, max(MAX_CONTENT_TOTAL - state["used"], 0))
        if len(text) > room:
            state["truncated"] = True
            text = text[:room]
            if not text:
                return None
        state["used"] += len(text)
        return text

    return take, state


# The context records that feed a generation's input, with the role each
# one plays: the prompt, a resume's system message, a tool result.
GENERATION_INPUT_ROLES = {("USER_EXPLICIT", "USER_INPUT"): "user",
                          ("SYSTEM", "SYSTEM_MESSAGE"): "system",
                          ("MODEL", "GENERIC"): "tool"}


def generation_content(records, call):
    """The generation's input and output from the transcript, or None.

    input: every context record added after the previous model call and
    before this one, oldest first. output: the call record's content,
    thinking, and tool_calls. Fields that are not there are omitted;
    every text is taken from the span's budget and a cut is marked.
    """
    take, state = budget()
    messages = []
    for record in records:
        if record is call:
            break   # everything from here is this call's own answer
        kind = (record.get("source"), record.get("type"))
        if kind == ("MODEL", "PLANNER_RESPONSE"):
            messages = []   # a previous call's own answer is not this call's input
            continue
        role = GENERATION_INPUT_ROLES.get(kind)
        if role is None:
            continue
        text = take(record.get("content"))
        if text is None and role == "tool":
            text = take(record.get("error"))   # a failed call's text is content
        if text is not None:
            messages.append({"role": role, "content": text})
    output = {}
    for field, key in (("content", "content"), ("thinking", "thinking")):
        text = take(call.get(field))
        if text is not None:
            output[key] = text
    calls = call.get("tool_calls")
    if type(calls) is list and calls:
        tools = []
        for entry in calls[:MAX_TOOL_CALLS]:
            if type(entry) is not dict:
                continue
            item = {}
            name = known(entry.get("name"))
            if name:
                item["name"] = name
            args = entry.get("args")
            if type(args) is str and args:
                text = take(args)
                if text is not None:
                    item["args"] = text
            if item:
                tools.append(item)
        if tools:
            output["toolCalls"] = tools
        if len(calls) > MAX_TOOL_CALLS:
            state["truncated"] = True
    result = {}
    if messages:
        result["input"] = messages
    if output:
        result["output"] = output
    if state["truncated"]:
        result["truncated"] = True
    return result or None


def transcript_records(payload):
    """Every complete record in the transcript's tail, oldest first."""
    path = (payload or {}).get("transcriptPath")
    data = read_tail(path) if type(path) is str and path else None
    return parse_records(data) if data is not None else []


def capture_for(payload):
    """What the transcript holds for one model call: (usage, content).

    usage is {"status": "ok", "input", "output", "cacheRead", "model"} for
    a DONE PLANNER_RESPONSE record whose step_index is initialNumSteps and
    whose counters are all non-negative integers. agy puts a system message
    under the first invocation of a resumed conversation, so the call's
    record then sits one step later. The model is the record's, and the
    hook payload's only when the record has none. Anything else is
    unknown(reason): never filled in, estimated, or set to zero.

    content is the generation's input and output (ADR-0006): what the call
    added and what it answered. It is None whenever the usage is unknown:
    an untrusted record yields no content either.
    """
    payload = payload or {}
    step = payload.get("initialNumSteps")
    if count(step) is None:
        return unknown("no-key"), None
    path = payload.get("transcriptPath")
    data = read_tail(path) if type(path) is str and path else None
    if data is None:
        return unknown("unreadable"), None
    records = parse_records(data)
    record = call_record(records, step)
    if record is None:
        return unknown("no-record"), None
    if (record.get("source"), record.get("type"), record.get("status")) != (
            "MODEL", "PLANNER_RESPONSE", "DONE"):
        return unknown("drifted"), None
    usage = {"status": "ok"}
    for field, key in COUNTERS.items():
        value = record.get(field)
        if type(value) is not int or not 0 <= value < MAX_COUNTER:
            return unknown("drifted"), None
        usage[key] = value
    model = known(record.get("model")) or known(payload.get("modelName"))
    if model:
        usage["model"] = model
    return usage, generation_content(records, record)


def tool_content(payload, records):
    """A tool call's arguments and its result or error text, or None.

    input: the toolCall.args — a JSON object or array as agy sent it, or a
    string's parsed object or array, else {"args": <the raw string>}; cut
    args that no longer parse keep the cut text. output: when the payload
    states a failure, its error text; otherwise the GENERIC record at the
    payload's stepIdx, its content, or its error text when the record
    failed. Every text is taken from the span's budget.
    """
    take, state = budget()
    call = (payload or {}).get("toolCall")
    call = call if type(call) is dict else {}
    input_value = None
    args = call.get("args")
    if type(args) is dict or type(args) is list:
        text = take(json.dumps(args, ensure_ascii=False))
        if text is not None:
            try:
                parsed = json.loads(text)
            except ValueError:
                parsed = None
            input_value = parsed if type(parsed) in (dict, list) else {"args": text}
    elif type(args) is str and args:
        text = take(args)
        if text is not None:
            try:
                parsed = json.loads(text)
            except ValueError:
                parsed = None
            input_value = parsed if type(parsed) in (dict, list) else {"args": text}
    output_value = {}
    if tool_status(payload)["status"] == "failed":
        error = (payload or {}).get("error")
        text = take(error) if type(error) is str else None
        if text is not None:
            output_value["error"] = text
    step = (payload or {}).get("stepIdx")
    if not output_value and count(step) is not None:
        record = None
        for candidate in records:
            if type(candidate.get("step_index")) is int and candidate["step_index"] == step:
                record = candidate
        if record is not None and (record.get("source"), record.get("type")) == (
                "MODEL", "GENERIC"):
            text = take(record.get("content"))
            if text is not None:
                output_value["content"] = text
            elif record.get("status") == "ERROR":
                text = take(record.get("error"))
                if text is not None:
                    output_value["error"] = text
    result = {}
    if input_value is not None:
        result["input"] = input_value
    if output_value:
        result["output"] = output_value
    if state["truncated"]:
        result["truncated"] = True
    return result or None


def stop_content(records):
    """The newest reply the transcript holds, or None.

    The turn ending carries what the conversation last answered: the
    newest PLANNER_RESPONSE record that has a content field.
    """
    take, state = budget()
    for record in reversed(records):
        if (record.get("source"), record.get("type")) == ("MODEL", "PLANNER_RESPONSE"):
            text = take(record.get("content"))
            if text is not None:
                result = {"output": {"content": text}}
                if state["truncated"]:
                    result["truncated"] = True
                return result
    return None


# ---- Langfuse export -------------------------------------------------------

def read_config_document(environ):
    """(document, None) or (None, reason): the one read of the config file.

    The file must be a regular file private to the user (mode 0600) and
    must parse as a JSON object; its first CONFIG_KEEP bytes are read.
    Both load_config and load_prices come through here.
    """
    path = os.path.join(environ.get("XDG_CONFIG_HOME")
                        or os.path.expanduser("~/.config"), CONFIG_FILE)
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    except OSError:
        return None, "unconfigured"
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) & 0o077:
            return None, "bad-config"   # keys readable by others are refused
        data = os.read(fd, CONFIG_KEEP)
    finally:
        os.close(fd)
    try:
        document = json.loads(data)
    except ValueError:
        return None, "bad-config"
    if type(document) is dict:
        return document, None
    return None, "bad-config"


def load_config(environ):
    """Return (settings, None), or (None, reason) when the hook must not send.

    A complete set of the three environment variables wins; otherwise the
    0600 file CONFIG_FILE under XDG_CONFIG_HOME (default ~/.config) is used.
    """
    values = [environ.get(key) for key in ENV_KEYS]
    if all(type(value) is str and value for value in values):
        return parse_config(values[2], values[0], values[1])
    document, reason = read_config_document(environ)
    if document is None:
        return None, reason
    values = tuple(document.get(key) if type(document) is dict else None
                   for key in ("host", "publicKey", "secretKey"))
    if not all(type(value) is str and value for value in values):
        return None, "bad-config"
    return parse_config(*values)


PRICE_COMPONENTS = ("input", "output", "cacheRead")
PRICE_TOP = 1e12            # per million tokens; beyond any real price
PRICING_SOURCE = "config"   # the provenance label the family uses for config


def load_prices(environ):
    """The operator's declared list prices, or {} (ADR-0007).

    The config file's `prices` map: one entry per model slug, pricing
    components in USD per million tokens. An entry that is not a map of
    finite non-negative numbers over the known components is ignored — a
    wrong price must never disturb an export. The environment form carries
    no prices: when the three environment variables win, the session is
    unpriced, exactly as load_config picks its form.
    """
    values = [environ.get(key) for key in ENV_KEYS]
    if all(type(value) is str and value for value in values):
        return {}
    document, _ = read_config_document(environ)
    if document is None:
        return {}
    prices = document.get("prices")
    if type(prices) is not dict:
        return {}
    resolved = {}
    for slug, entry in prices.items():
        if type(slug) is not str or type(entry) is not dict:
            continue
        priced = {component: entry[component] for component in PRICE_COMPONENTS
                  if type(entry.get(component)) in (int, float)
                  and not isinstance(entry.get(component), bool)
                  and 0 <= entry[component] <= PRICE_TOP}
        if priced and len(priced) == len(entry):
            resolved[slug.lower()] = priced
    return resolved


def price_for(model, prices):
    """The priced components for a model slug, or None: exact, case-insensitive."""
    if type(model) is not str:
        return None
    return prices.get(model.lower())


def cost_for(usage, prices):
    """The list-price cost of one model call, or None (ADR-0007).

    usage is capture_for()'s trusted result; prices is load_prices()'s map.
    Every component the call used must have a price — input and output
    always, cacheRead too when the call read cache — so an unpriced
    component means no estimate, never a guessed one. Components and their
    total are USD: tokens x price / 1_000_000, rounded to 8 decimals.
    """
    if not usage or usage.get("status") != "ok":
        return None
    price = price_for(usage.get("model"), prices)
    if price is None or "input" not in price or "output" not in price:
        return None
    cache_read = usage.get("cacheRead") or 0
    if cache_read > 0 and "cacheRead" not in price:
        return None
    raw = {"input": usage["input"] * price["input"] / 1e6,
           "output": usage["output"] * price["output"] / 1e6}
    if "cacheRead" in price:
        raw["cacheRead"] = cache_read * price["cacheRead"] / 1e6
    cost = {key: round(value, 8) for key, value in raw.items()}
    cost["total"] = round(sum(raw.values()), 8)
    return cost


def parse_config(host, public_key, secret_key):
    """Return (settings, None) for a valid endpoint, else (None, "bad-config")."""
    try:
        parts = urlsplit(host)
        port = parts.port
    except ValueError:
        return None, "bad-config"
    if (parts.scheme not in ("http", "https") or not parts.hostname
            or parts.username is not None or parts.password is not None
            or parts.query or parts.fragment or any(c.isspace() for c in host)
            or ":" in public_key):
        return None, "bad-config"
    return (parts.scheme, parts.hostname, port, parts.netloc,
            parts.path.rstrip("/"), public_key, secret_key), None


def attr(key, value):
    return {"key": key, "value": {"stringValue": value}}


def content_attributes(attributes, content):
    """Append the input/output attributes of captured `content`, and the
    truncation marker when any text was cut to fit."""
    for key, name in (("input", "langfuse.observation.input"),
                      ("output", "langfuse.observation.output")):
        if content.get(key) is not None:
            attributes.append(attr(name, json.dumps(content[key], ensure_ascii=False,
                                                     separators=(",", ":"))))
    if content.get("truncated"):
        attributes.append(attr("langfuse.observation.metadata.contentTruncated", "true"))


def stable_id(seed):
    """16 hex characters: an OpenTelemetry span id re-derived from `seed`."""
    return hashlib.sha256(b"agy-langfuse:" + seed).hexdigest()[:16]


def span_for(event, payload, now, usage=None, content=None, cost=None):
    """Return (span, None), or (None, reason) when the event cannot be keyed.

    The trace id is the conversationId as UUID hex. Ids are re-derived from
    what the payload fixes for the unit, so a repeated delivery of this
    span keeps the same id; Stop has no such field, so its id is random.
    `usage` and `content` are capture_for()'s result, for a PostInvocation;
    `content` is tool_content()/stop_content()'s for the other events, and
    `cost` is cost_for()'s, for a PostInvocation.
    """
    cid = known((payload or {}).get("conversationId"))
    if cid is None:
        return None, "no-conversation"
    try:
        uid = uuid.UUID(cid)
    except ValueError:
        return None, "no-conversation"
    cid = str(uid)
    root = stable_id(b"root:" + cid.encode())
    common = [attr("langfuse.session.id", cid), attr("langfuse.trace.name", TRACE_NAME)]
    kind = "langfuse.observation.type"
    span = {"traceId": uid.hex, "startTimeUnixNano": str(now), "endTimeUnixNano": str(now)}

    if event == "SessionStart":
        attributes = common + [attr(kind, "agent")]
        take, state = budget()
        prompt = take((payload or {}).get("lastUserInput"))
        if prompt is not None:   # the first prompt is the trace input
            attributes.append(attr("langfuse.trace.input", prompt))
            if state["truncated"]:
                attributes.append(attr("langfuse.observation.metadata.contentTruncated",
                                       "true"))
        span.update(spanId=root, name=TRACE_NAME, attributes=attributes)
        return span, None

    span["parentSpanId"] = root
    if event == "PostInvocation":
        step = payload.get("initialNumSteps")
        if count(step) is None:
            return None, "no-key"
        span.update(spanId=stable_id(b"generation:%s:%d" % (cid.encode(), step)),
                    name="agy-model-call", attributes=common + [attr(kind, "generation")])
        model = (usage or {}).get("model") or known(payload.get("modelName"))
        if model:
            span["attributes"].append(attr("langfuse.observation.model.name", model))
        if usage and usage["status"] == "ok":
            span["attributes"].append(attr("langfuse.observation.usage_details", json.dumps(
                {key: usage[key] for key in COUNTERS.values()}, separators=(",", ":"))))
        else:   # unknown is a warning without usage, never a zero
            span["attributes"] += [attr("langfuse.observation.level", "WARNING"),
                                   attr("langfuse.observation.metadata.captureStatus",
                                        "unavailable")]
        if cost:   # the operator's declared list prices, labeled (ADR-0007)
            span["attributes"] += [attr("langfuse.observation.cost_details",
                                        json.dumps(cost, separators=(",", ":"))),
                                   attr("langfuse.observation.metadata.pricingSource",
                                        PRICING_SOURCE)]
        if content:
            content_attributes(span["attributes"], content)
    elif event == "PostToolUse":
        call = payload.get("toolCall")
        call = call if type(call) is dict else {}
        call_id, step = known(call.get("id")), payload.get("stepIdx")
        if call_id:
            span_id = stable_id(b"tool:%s:%s" % (cid.encode(), call_id.encode()))
        elif count(step) is not None:
            span_id = stable_id(b"tool-step:%s:%d" % (cid.encode(), step))
        else:
            return None, "no-key"
        span.update(spanId=span_id, name=known(call.get("name")) or "agy-tool-call",
                    attributes=common + [attr(kind, "tool")])
        if count(step) is not None:   # joins the transcript record of this step
            span["attributes"].append(attr("langfuse.observation.metadata.stepIdx", str(step)))
        status = tool_status(payload)["status"]
        span["attributes"].append(attr("langfuse.observation.metadata.toolStatus", status))
        if status == "failed":   # the level Langfuse flags, as in this stack's other plugins
            span["attributes"].append(attr("langfuse.observation.level", "ERROR"))
        if content:
            content_attributes(span["attributes"], content)
    else:  # Stop
        span.update(spanId=os.urandom(8).hex(), name="agy-turn-end",
                    attributes=common + [attr(kind, "span")])
        stated = known(payload.get("terminationReason"))
        if stated:   # the ExecutorTerminationReason name, as agy sends it
            span["attributes"].append(attr("langfuse.observation.metadata.terminationReason",
                                           stated))
        number = payload.get("executionNum")
        if count(number) is not None:
            span["attributes"].append(attr("langfuse.observation.metadata.executionNum",
                                           str(number)))
        if stop_status(payload)["status"] == "error":   # the level Langfuse flags
            error = (payload or {}).get("error")
            take, state = budget()
            message = take(error) if type(error) is str else None
            if message is None:   # agy stated the error but sent no text
                message = STOP_ERROR_MESSAGE
            span["attributes"] += [attr("langfuse.observation.level", "ERROR"),
                                   attr("langfuse.observation.status_message", message)]
            if state["truncated"]:
                span["attributes"].append(attr(
                    "langfuse.observation.metadata.contentTruncated", "true"))
        if content:
            content_attributes(span["attributes"], content)
    return span, None


def otlp_body(span):
    """One span in an OTLP/HTTP JSON ExportTraceServiceRequest.

    UTF-8, not ASCII: captured content is whatever the session said.
    """
    return json.dumps({"resourceSpans": [{
        "resource": {"attributes": [attr("service.name", USER_AGENT)]},
        "scopeSpans": [{"scope": {"name": USER_AGENT}, "spans": [span]}],
    }]}, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def resolve(host, port, deadline):
    """Addresses for `host`, or [] when name resolution outlives the deadline."""
    found = []

    def lookup():
        try:
            found.extend(socket.getaddrinfo(host, port, 0, socket.SOCK_STREAM))
        except OSError:
            pass   # reported by the caller as an unreachable endpoint

    worker = threading.Thread(target=lookup, daemon=True)
    worker.start()
    worker.join(max(deadline - time.monotonic(), 0))
    return found if not worker.is_alive() else []


def connect(host, port, deadline):
    """A TCP connection made before `deadline`; raises OSError or TimeoutError."""
    failure = None
    for family, kind, _, _, address in resolve(host, port, deadline):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        sock = socket.socket(family, kind)
        sock.settimeout(remaining)
        try:
            sock.connect(address)
            return sock
        except OSError as error:
            sock.close()   # refused or unreachable: try the next address
            failure = error
    raise failure or TimeoutError("no address answered before the deadline")


def exchange(settings, method, route, body, deadline):
    """One request to `route`, finished before `deadline`. Returns (status, response bytes).

    A None `body` sends no payload and no export headers. Raises
    TimeoutError, ssl.SSLError, OSError, or http.client.HTTPException.
    Nothing here reads proxy variables, follows redirects, or skips
    certificate checks.
    """
    scheme, host, port, netloc, base, public_key, secret_key = settings
    sock = connect(host, port or (443 if scheme == "https" else 80), deadline)
    try:
        if scheme == "https":
            sock.settimeout(max(deadline - time.monotonic(), 0.001))
            secure = ssl.create_default_context().wrap_socket(sock, server_hostname=host)
            sock.close()
            sock = secure
        token = base64.b64encode(f"{public_key}:{secret_key}".encode()).decode("ascii")
        head = (f"{method} {base}{route} HTTP/1.1\r\nHost: {netloc}\r\n"
                f"User-Agent: {USER_AGENT}\r\nAuthorization: Basic {token}\r\n"
                "Accept: application/json\r\n"
                + ("Content-Type: application/json\r\nx-langfuse-ingestion-version: 4\r\n"
                   if body is not None else "")
                + f"Content-Length: {len(body or b'')}\r\nConnection: close\r\n\r\n")
        sock.settimeout(max(deadline - time.monotonic(), 0.001))
        sock.sendall(head.encode("ascii") + (body or b""))
        response = http.client.HTTPResponse(sock)
        response.begin()
        return response.status, response.read(RESPONSE_KEEP)
    finally:
        sock.close()


def rejected(data):
    """True when a 2xx response reports spans Langfuse did not take."""
    try:
        return json.loads(data)["partialSuccess"]["rejectedSpans"] > 0
    except (ValueError, KeyError, TypeError):
        return False


def send(settings, body):
    """Deliver `body`: at most ATTEMPTS tries of the same bytes. Never raises.

    A 2xx, a 4xx, or a certificate failure ends the delivery at once: the
    first is done and the other two would fail identically.
    """
    started = time.monotonic()
    outcome = {"status": "failed", "attempts": 0, "ms": 0}
    budget = started + ATTEMPTS * ATTEMPT_SECONDS
    for attempt in range(1, ATTEMPTS + 1):
        outcome["attempts"] = attempt
        again = True
        try:
            code, data = exchange(settings, "POST", OTEL_PATH, body,
                                  min(started + attempt * ATTEMPT_SECONDS, budget))
            outcome["status"] = ("rejected" if rejected(data) else "ok") if 200 <= code < 300 \
                else "http-%d" % code
            again = code == 408 or code == 429 or code >= 500
        except TimeoutError:
            outcome["status"] = "timeout"
        except ssl.SSLError:
            outcome["status"] = "tls"
            again = False
        except OSError:
            outcome["status"] = "unreachable"
        except http.client.HTTPException:
            outcome["status"] = "failed"
            again = False
        if not again:
            break
    outcome["ms"] = int((time.monotonic() - started) * 1000)
    return outcome


def deliver(event, payload, usage=None, content=None):
    """Build this event's span once and export it. Return the `send` record."""
    settings, reason = load_config(os.environ)
    if settings is None:
        return {"status": reason, "attempts": 0, "ms": 0}
    cost = cost_for(usage, load_prices(os.environ))
    span, reason = span_for(event, payload, time.time_ns(), usage, content, cost)
    if span is None:
        return {"status": reason, "attempts": 0, "ms": 0}
    return send(settings, otlp_body(span))


# ---- handler ---------------------------------------------------------------

def log_line(event, view, outcome, usage=None, tool=None, stop=None):
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f") + "Z"
    line = {"hook": event, "ts": stamp, "payload": view, "send": outcome}
    if usage is not None:   # PostInvocation only
        line["usage"] = usage
    if tool is not None:    # PostToolUse only
        line["tool"] = tool
    if stop is not None:    # Stop only
        line["stop"] = stop
    return json.dumps(line, sort_keys=True, separators=(",", ":")) + "\n"


def handle(argv):
    """Do the handler's work. Failures propagate; main() owns them."""
    if len(argv) != 1 or argv[0] not in EVENTS:
        return
    event = argv[0]
    payload = parse(read_stdin())
    usage, tool, stop, content = None, None, None, None
    if event == "PostInvocation":
        try:
            usage, content = capture_for(payload)
        except Exception:
            usage, content = unknown("failed"), None
    if event == "PostToolUse":
        tool = tool_status(payload)
        try:
            content = tool_content(payload, transcript_records(payload))
        except Exception:
            content = None
    if event == "Stop":
        stop = stop_status(payload)
        try:
            content = stop_content(transcript_records(payload))
        except Exception:
            content = None
    try:
        outcome = deliver(event, payload, usage, content)
    except Exception:
        outcome = {"status": "failed", "attempts": 0, "ms": 0}
    append(log_line(event, None if payload is None else project(event, payload), outcome,
                    usage, tool, stop))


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
