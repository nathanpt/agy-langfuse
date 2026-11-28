"""Behavior tests for plugin/hook.py.

Each test runs the real file, or a scratch copy of it where a test needs a
shorter time budget, and checks what agy sees: exit code, stdout, stderr,
and the plugin log. The export tests talk to a stub Langfuse on 127.0.0.1.

The hook is always started as a process with an environment built from
scratch: no LANGFUSE_* variable, and HOME and XDG_CONFIG_HOME inside the
test's own directory. A real config on the machine that runs the tests can
therefore never be read, even by a copy of the hook that falls back to the
config file.
"""

import base64
import contextlib
import importlib.util
import json
import os
import re
import shutil
import socket
import ssl
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HOOK = Path(__file__).resolve().parents[1] / "plugin" / "hook.py"
EVENTS = ("SessionStart", "PostInvocation", "PostToolUse", "Stop")
EMPTY_RESPONSE = (0, b"{}\n", b"")  # exit code, stdout, stderr
ISO_TS = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{6}Z$")
PATH_KEYS = ("cwd", "workspacePaths", "transcriptPath", "artifactDirectoryPath")
LINE_KEYS = {"hook", "ts", "payload", "send"}
UNCONFIGURED = {"status": "unconfigured", "attempts": 0, "ms": 0}
CID = "11111111-2222-4333-8444-555555555555"
CID_HEX = "11111111222243338444555555555555"
TRACE_NAME = "agy-conversation"
SPAN_KEYS = {"traceId", "spanId", "name", "startTimeUnixNano", "endTimeUnixNano", "attributes"}
SAFE_ATTRIBUTES = {"langfuse.session.id", "langfuse.trace.name", "langfuse.observation.type",
                   "langfuse.observation.model.name", "langfuse.observation.usage_details",
                   "langfuse.observation.level", "langfuse.observation.metadata.captureStatus",
                   "langfuse.observation.metadata.toolStatus", "langfuse.observation.metadata.stepIdx",
                   "langfuse.observation.status_message",
                   "langfuse.observation.metadata.terminationReason",
                   "langfuse.observation.metadata.executionNum",
                   "langfuse.observation.input", "langfuse.observation.output",
                   "langfuse.trace.input", "langfuse.observation.metadata.contentTruncated",
                   "langfuse.observation.cost_details",
                   "langfuse.observation.metadata.pricingSource"}


def transcript(*records):
    """Transcript lines as agy writes them: one JSON object per line."""
    return b"".join(json.dumps(record).encode() + b"\n" for record in records)


def response(step, model="record-model", input=9550, output=96, cache=0, **change):
    """The transcript record of model call `step`, holding text that must never leave."""
    record = {"step_index": step, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE",
              "created_at": "2026-11-24T23:36:15Z", "model": model, "input_tokens": input,
              "cache_read_tokens": cache, "output_tokens": output,
              "content": "CONTENT-SENTINEL the reply", "thinking": "THINKING-SENTINEL",
              "tool_calls": [{"name": "write_file", "args": "ARGS-SENTINEL"}]}
    record.update(change)
    return record


def invocation(step, path, **extra):
    """A PostInvocation payload for model call `step` whose transcript is `path`."""
    body = payload("PostInvocation", invocationNum=0, initialNumSteps=step, **extra)
    body["transcriptPath"] = str(path)
    return body


def payload(event, **extra):
    """A realistic agy hook payload for `event`, with path fields."""
    base = {"conversationId": CID, "hookEventName": event, "modelName": "model-x",
            "lastUserInput": "hello", "cwd": "/home/user/secret-project",
            "workspacePaths": ["/home/user/secret-project"],
            "transcriptPath": "/home/user/secret-project/t.jsonl",
            "artifactDirectoryPath": "/home/user/secret-project/artifacts"}
    base.update(extra)
    return base


def encoded(body):
    return json.dumps(body).encode()


def attribute(span, key):
    for item in span["attributes"]:
        if item["key"] == key:
            return item["value"]["stringValue"]
    return None


class Stub(BaseHTTPRequestHandler):
    """A Langfuse stand-in: records each request and answers from a script.

    POST answers come from `script`, one (status, body) per request; "hang"
    never answers. GET answers come from `pages`, keyed by path prefix, one
    (status, body) per request, then 404.
    """

    protocol_version = "HTTP/1.1"
    requests = []
    script = []
    pages = {}

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        type(self).requests.append({"method": "POST", "path": self.path, "headers": self.headers,
                                    "body": self.rfile.read(length)})
        answer = type(self).script.pop(0) if type(self).script else (200, b"{}")
        if answer == "hang":
            time.sleep(5)
            return
        self.respond(*answer)

    def do_GET(self):
        type(self).requests.append({"method": "GET", "path": self.path, "headers": self.headers,
                                    "body": b""})
        route = next((prefix for prefix in type(self).pages
                      if self.path.startswith(prefix)), None)
        answers = type(self).pages.get(route) if route is not None else None
        self.respond(*(answers.pop(0) if answers else (404, b'{"error":"not found"}')))

    def respond(self, status, body):
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class Quiet(ThreadingHTTPServer):
    """A failed TLS handshake is an expected event here, not a traceback."""

    def handle_error(self, request, client_address):
        pass


def start_stub(context=None):
    server = Quiet(("127.0.0.1", 0), Stub)
    if context is not None:
        server.socket = context.wrap_socket(server.socket, server_side=True,
                                            do_handshake_on_connect=False)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server


def stop_stub(server):
    server.shutdown()
    server.server_close()


class HookCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.cwd = Path(self._tmp.name)

    def env(self, **extra):
        """HOME and the config dir sit inside the test directory: nothing leaves this machine."""
        env = {"PATH": "/usr/bin:/bin", "HOME": str(self.cwd),
               "XDG_CONFIG_HOME": str(self.cwd / "xdg")}
        env.update(extra)
        return env

    def run_hook(self, *args, data=b"", cwd=None, config=None):
        proc = subprocess.run([str(HOOK), *args], cwd=cwd or self.cwd, input=data,
                              env=self.env(**(config or {})), capture_output=True, timeout=10)
        self.assertEqual((proc.returncode, proc.stdout, proc.stderr), EMPTY_RESPONSE)
        return proc

    def lines(self, cwd=None):
        path = (cwd or self.cwd) / "hooklog.ndjson"
        return [json.loads(line) for line in path.read_text().splitlines()]

    def sent(self):
        return [line["send"] for line in self.lines()]

    def write(self, name, data):
        path = self.cwd / name
        path.write_bytes(data)
        return path

    def usage(self):
        """The `usage` record of each PostInvocation line, in order."""
        return [line["usage"] for line in self.lines() if line["hook"] == "PostInvocation"]


    def stop(self):
        """The `stop` record of each Stop line, in order."""
        return [line["stop"] for line in self.lines() if line["hook"] == "Stop"]


class LogContent(HookCase):
    def test_valid_event_logs_hook_ts_and_metadata_payload(self):
        samples = {
            "SessionStart": payload("SessionStart"),
            "PostInvocation": payload("PostInvocation", invocationNum=0, initialNumSteps=1),
            "PostToolUse": payload("PostToolUse", stepIdx=4, error="",
                                   toolCall={"id": "call_1", "name": "read_file",
                                             "args": {"TargetFile": "x"}}),
            "Stop": payload("Stop", executionNum=0, terminationReason="NO_TOOL_CALL", error="",
                            fullyIdle=True, continuationActive=False),
        }
        for event in EVENTS:
            self.run_hook(event, data=encoded(samples[event]))

        lines = self.lines()
        self.assertEqual([line["hook"] for line in lines], list(EVENTS))
        for line, event in zip(lines, EVENTS):
            with self.subTest(event=event):
                extra = ({"usage"} if event == "PostInvocation" else {"tool"} if event == "PostToolUse"
                         else {"stop"} if event == "Stop" else set())
                self.assertEqual(set(line), LINE_KEYS | extra)
                if event == "PostInvocation":
                    self.assertEqual(line["usage"], {"status": "unavailable", "reason": "unreadable"},
                                     "the sample names a transcript that does not exist")
                if event == "PostToolUse":
                    self.assertEqual(line["tool"], {"status": "ok"}, "the sample's error field is empty")
                if event == "Stop":
                    self.assertEqual(line["stop"], {"status": "ok"},
                                     "the sample states no error: NO_TOOL_CALL and an empty error")
                self.assertRegex(line["ts"], ISO_TS)
                datetime.fromisoformat(line["ts"])  # must be a real instant
                self.assertEqual(line["send"], UNCONFIGURED)
                expected = {key: value for key, value in samples[event].items()
                            if key not in PATH_KEYS}
                expected["lastUserInput"] = "[redacted 5ch]"
                if event == "PostToolUse":
                    expected["toolCall"] = {"id": "call_1", "name": "read_file",
                                            "args": "[redacted]"}
                self.assertEqual(line["payload"], expected)

        stamps = [line["ts"] for line in lines]
        self.assertEqual(stamps, sorted(stamps), "timestamps must never go backwards")
        mode = stat.S_IMODE(os.stat(self.cwd / "hooklog.ndjson").st_mode)
        self.assertEqual(mode, 0o600, "the log is private to the user")

    def test_prompt_tool_args_and_error_text_never_reach_the_log(self):
        prompt, error = "PROMPT-SENTINEL please", "ERROR-SENTINEL: boom"
        body = payload("PostToolUse", stepIdx=2, error=error, lastUserInput=prompt,
                       toolCall={"id": "call_9", "name": "write_file",
                                 "args": {"TargetFile": "ARG-SENTINEL.txt",
                                          "Content": "OUTPUT-SENTINEL"}})
        self.run_hook("PostToolUse", data=encoded(body))

        raw = (self.cwd / "hooklog.ndjson").read_text()
        for secret in ("PROMPT-SENTINEL", "ARG-SENTINEL", "OUTPUT-SENTINEL", "ERROR-SENTINEL"):
            self.assertNotIn(secret, raw)
        view = self.lines()[0]["payload"]
        self.assertEqual(view["lastUserInput"], "[redacted %dch]" % len(prompt))
        self.assertEqual(view["toolCall"], {"id": "call_9", "name": "write_file",
                                            "args": "[redacted]"})
        self.assertEqual(view["error"], "[redacted %dch]" % len(error))
        self.assertEqual(self.lines()[0]["tool"], {"status": "failed"})

    def test_paths_and_unknown_keys_are_not_logged(self):
        body = payload("Stop", executionNum=0, terminationReason="NO_TOOL_CALL",
                       fullyIdle=True, continuationActive=False,
                       futureField="FUTURE-SENTINEL", nested={"secret": "NESTED-SENTINEL"})
        self.run_hook("Stop", data=encoded(body))

        raw = (self.cwd / "hooklog.ndjson").read_text()
        for text in ("secret-project", "/home/user", "FUTURE-SENTINEL", "NESTED-SENTINEL"):
            self.assertNotIn(text, raw)
        self.assertEqual(set(self.lines()[0]["payload"]),
                         {"conversationId", "hookEventName", "modelName", "lastUserInput",
                          "executionNum", "terminationReason", "fullyIdle", "continuationActive"})

    def test_wrong_typed_or_oversized_fields_are_dropped(self):
        body = payload("PostInvocation", invocationNum=True, initialNumSteps="1",
                       conversationId=123, modelName="m" * 257)
        self.run_hook("PostInvocation", data=encoded(body))
        self.assertEqual(self.lines()[0]["payload"],
                         {"hookEventName": "PostInvocation", "lastUserInput": "[redacted 5ch]"})

        body = payload("PostToolUse", stepIdx=1, toolCall="not-a-dict")
        self.run_hook("PostToolUse", data=encoded(body))
        self.assertNotIn("toolCall", self.lines()[1]["payload"])

    def test_integer_beyond_the_exact_json_range_or_below_zero_is_not_logged(self):
        # An integer leaves as a JSON number, so it is held to the bound the transcript
        # counters already have: a 41-digit executionNum was logged as a 41-digit number.
        bodies = [payload("Stop", executionNum=2 ** 53 - 1, terminationReason="NO_TOOL_CALL"),
                  payload("Stop", executionNum=2 ** 53, terminationReason="NO_TOOL_CALL"),
                  payload("Stop", executionNum=10 ** 40, terminationReason="NO_TOOL_CALL"),
                  payload("Stop", executionNum=-1, terminationReason="NO_TOOL_CALL"),
                  payload("PostInvocation", invocationNum=0, initialNumSteps=2 ** 53)]
        for body in bodies:
            self.run_hook(body["hookEventName"], data=encoded(body))

        views = [line["payload"] for line in self.lines()]
        self.assertEqual([view.get("executionNum") for view in views[:4]],
                         [2 ** 53 - 1, None, None, None],
                         "only an integer that is exact as a JSON number and not negative is logged")
        self.assertNotIn("initialNumSteps", views[4])
        self.assertEqual([view.get("terminationReason") for view in views[:4]], ["NO_TOOL_CALL"] * 4,
                         "the other fields of the line are kept")


class ToolStatus(HookCase):
    """A PostToolUse line states whether its tool call failed; the error text stays out."""

    def test_status_is_what_the_error_field_states(self):
        call = {"id": "call_1", "name": "read_file", "args": {"TargetFile": "ARG-SENTINEL"}}
        failed = "ERROR-SENTINEL: exit status 1"
        cases = [(payload("PostToolUse", stepIdx=4, error="", toolCall=call), "ok"),
                 (payload("PostToolUse", stepIdx=4, toolCall=call), "ok"),   # absent, as documented
                 (payload("PostToolUse", stepIdx=4, error=None, toolCall=call), "ok"),
                 (payload("PostToolUse", stepIdx=4, error=failed, toolCall=call), "failed"),
                 (payload("PostToolUse", stepIdx=4, error=1, toolCall=call), "failed"),
                 (payload("PostToolUse", stepIdx=4, error={"code": 1}, toolCall=call), "failed")]
        for body, _ in cases:
            self.run_hook("PostToolUse", data=encoded(body))
        self.run_hook("PostToolUse", data=b"{not json")   # payload: null

        lines = self.lines()
        self.assertEqual([line.get("tool") for line in lines],
                         [{"status": status} for _, status in cases] + [{"status": "unavailable"}])
        self.assertEqual([line["payload"].get("error") for line in lines[:-1]],
                         ["", None, None, "[redacted %dch]" % len(failed), None, None],
                         "an error that is not a string is not written at all")
        raw = (self.cwd / "hooklog.ndjson").read_text()
        self.assertNotIn("SENTINEL", raw)
        self.assertNotIn("code", raw)


class StopStatus(HookCase):
    """A Stop line states whether agy ended the execution with an error; the error text stays out."""

    def test_status_is_what_the_reason_and_the_error_field_state(self):
        ended, text = "ERROR-SENTINEL: provider exploded", "ERROR-SENTINEL: boom"
        cases = [(payload("Stop", executionNum=0, terminationReason="NO_TOOL_CALL", error=""), "ok"),
                 (payload("Stop", executionNum=0, terminationReason="NO_TOOL_CALL"), "ok"),   # no error
                 (payload("Stop", executionNum=0, terminationReason="NO_TOOL_CALL", error=None), "ok"),
                 (payload("Stop", executionNum=0, terminationReason="USER_CANCELED", error=None), "ok"),
                 (payload("Stop", executionNum=0, terminationReason="ERROR", error=ended), "error"),
                 (payload("Stop", executionNum=0, terminationReason="ERROR"), "error"),   # the reason alone
                 (payload("Stop", executionNum=0, terminationReason="TERMINAL_CUSTOM_HOOK", error=text),
                  "error"),   # a non-empty error alone
                 (payload("Stop", executionNum=0, terminationReason="NO_TOOL_CALL", error=1), "error"),
                 (payload("Stop", executionNum=0, error={"code": 1}), "error")]
        for body, _ in cases:
            self.run_hook("Stop", data=encoded(body))
        self.run_hook("Stop", data=b"{not json")   # payload: null

        lines = self.lines()
        self.assertEqual([line["stop"] for line in lines],
                         [{"status": status} for _, status in cases] + [{"status": "unavailable"}])
        self.assertEqual([line["payload"].get("error") for line in lines[:-1]],
                         ["", None, None, None, "[redacted %dch]" % len(ended), None,
                          "[redacted %dch]" % len(text), None, None],
                         "an error that is not a string is not written at all")
        raw = (self.cwd / "hooklog.ndjson").read_text()
        self.assertNotIn("SENTINEL", raw)
        self.assertNotIn("code", raw)


class Usage(HookCase):
    """PostInvocation reads one model call's transcript record. Unknown is never zero."""

    def test_each_model_call_logs_the_usage_of_its_own_record(self):
        path = self.write("transcript_full.jsonl", transcript(
            {"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "status": "DONE",
             "content": "PROMPT-SENTINEL"},
            response(1, input=11945, output=258),
            {"step_index": 2, "source": "MODEL", "type": "GENERIC", "status": "DONE",
             "content": "TOOL-OUTPUT-SENTINEL"},
            response(3, input=2334, output=2073, cache=29459)))
        for step in (1, 3, 1):
            self.run_hook("PostInvocation", data=encoded(invocation(step, path)))

        first = {"status": "ok", "input": 11945, "output": 258, "cacheRead": 0, "model": "record-model"}
        self.assertEqual(self.usage(), [first, {"status": "ok", "input": 2334, "output": 2073,
                                                "cacheRead": 29459, "model": "record-model"}, first])
        raw = (self.cwd / "hooklog.ndjson").read_text()
        for secret in ("SENTINEL", "/home/user"):
            self.assertNotIn(secret, raw)

    def test_usage_is_unknown_whenever_the_record_cannot_be_trusted(self):
        no_counter = response(1)
        del no_counter["cache_read_tokens"]
        folder = self.cwd / "folder.jsonl"
        folder.mkdir()
        cases = [
            ("absent file", None, 1, "unreadable"),
            ("a directory", folder, 1, "unreadable"),
            ("empty transcript", b"", 1, "no-record"),
            ("record of another step", transcript(response(2)), 1, "no-record"),
            ("record still being written", transcript(response(1)).rstrip(b"\n"), 1, "no-record"),
            ("line cut short", b'{"step_index":1,"input_tokens":9550,\n', 1, "no-record"),
            ("line is not an object", b'[{"step_index":1}]\n', 1, "no-record"),
            ("bytes that are not UTF-8", b'{"step_index":1,"content":"\xff"}\n', 1, "no-record"),
            ("step index is a string", transcript(response("1")), 1, "no-record"),
            ("step index is a bool", transcript(response(True)), 1, "no-record"),
            ("step index is a float", transcript(response(1.0)), 1, "no-record"),
            ("cache read is missing", transcript(no_counter), 1, "drifted"),
        ] + [(what, transcript(response(1, **change)), 1, "drifted") for what, change in (
            ("status is not DONE", {"status": "ERROR"}),
            ("not a model record", {"source": "USER_EXPLICIT"}),
            ("not a planner response", {"type": "GENERIC"}),
            ("input is a string", {"input": "9550"}),
            ("output is a float", {"output": 96.0}),
            ("cache read is a bool", {"cache": True}),
            ("input is negative", {"input": -1}),
            ("counter is not exact as a JSON number", {"input": 1 << 53}),
        )]

        def placed(data):
            if data is None:
                return self.cwd / "absent.jsonl"
            return data if isinstance(data, Path) else self.write("t.jsonl", data)

        for name, data, step, _ in cases:
            with self.subTest(case=name):
                self.run_hook("PostInvocation", data=encoded(invocation(step, placed(data))))
        self.assertEqual(self.usage(), [{"status": "unavailable", "reason": reason}
                                        for _, _, _, reason in cases])

    def test_no_record_is_taken_without_a_usable_step_in_the_payload(self):
        path = self.write("t.jsonl", transcript(response(1)))
        no_path = invocation(1, path)
        del no_path["transcriptPath"]                                       # no transcript path
        bodies = [payload("PostInvocation", invocationNum=0),               # no initialNumSteps
                  invocation("1", path), invocation(True, path), invocation(-1, path), no_path]
        for body in bodies:
            self.run_hook("PostInvocation", data=encoded(body))
        self.run_hook("PostInvocation", data=b"{not json")                    # payload: null
        self.assertEqual(self.usage(), [{"status": "unavailable", "reason": "no-key"}] * 4
                         + [{"status": "unavailable", "reason": "unreadable"},
                            {"status": "unavailable", "reason": "no-key"}])

    def test_newest_record_for_the_step_is_the_one_that_counts(self):
        older, newer = response(1, input="9550"), response(1, input=11945, output=258)
        self.run_hook("PostInvocation", data=encoded(invocation(
            1, self.write("t.jsonl", transcript(older, {"step_index": 2}, newer)))))
        self.run_hook("PostInvocation", data=encoded(invocation(
            1, self.write("t2.jsonl", transcript(newer, older)))))
        self.assertEqual(self.usage(), [
            {"status": "ok", "input": 11945, "output": 258, "cacheRead": 0, "model": "record-model"},
            {"status": "unavailable", "reason": "drifted"}])

    def test_first_call_of_a_resumed_conversation_reads_the_record_after_the_inserted_system_step(self):
        # Observed on agy 1.5.16: the first invocation of a resumed conversation
        # gets a system message under its initialNumSteps, and the model's
        # record lands one step later.
        system = {"step_index": 5, "source": "SYSTEM", "type": "SYSTEM_MESSAGE", "status": "DONE",
                  "content": "SYSTEM-SENTINEL"}
        other = {**system, "source": "MODEL", "type": "GENERIC"}
        unknown = {"status": "unavailable", "reason": "no-record"}
        cases = [
            ("system step, then the record",
             transcript(system, response(6, input=2319, output=148, cache=8558)),
             {"status": "ok", "input": 2319, "output": 148, "cacheRead": 8558, "model": "record-model"}),
            ("system step, record still being written",
             transcript(system, response(6)).rstrip(b"\n"), unknown),
            ("system step, nothing after it", transcript(system), unknown),
            ("two steps inserted", transcript(system, system, response(7)), unknown),
            ("system step, then a failed call", transcript(system, response(6, status="ERROR")),
             {"status": "unavailable", "reason": "drifted"}),
            ("another kind of step, then a record", transcript(other, response(6)),
             {"status": "unavailable", "reason": "drifted"}),
            ("a user step, then a record", transcript({**system, "source": "USER_EXPLICIT",
                                                        "type": "USER_INPUT"}, response(6)),
             {"status": "unavailable", "reason": "drifted"}),
        ]
        for name, data, _ in cases:
            with self.subTest(case=name):
                self.run_hook("PostInvocation", data=encoded(
                    invocation(5, self.write("t.jsonl", data))))
        self.assertEqual(self.usage(), [expected for _, _, expected in cases])
        self.assertNotIn("SYSTEM-SENTINEL", (self.cwd / "hooklog.ndjson").read_text())

    def test_model_is_the_payload_one_only_when_the_record_has_none(self):
        path = self.write("t.jsonl", transcript(response(1, model=None)))
        self.run_hook("PostInvocation", data=encoded(invocation(1, path, modelName="payload-model")))
        self.run_hook("PostInvocation", data=encoded(invocation(1, path, modelName="m" * 257)))
        self.assertEqual(self.usage(), [
            {"status": "ok", "input": 9550, "output": 96, "cacheRead": 0, "model": "payload-model"},
            {"status": "ok", "input": 9550, "output": 96, "cacheRead": 0}])

    def test_transcript_that_cannot_be_opened_does_not_delay_the_hook(self):
        os.mkfifo(self.cwd / "transcript_full.jsonl")  # no writer: opening it must not block
        started = time.monotonic()
        self.run_hook("PostInvocation",
                      data=encoded(invocation(1, self.cwd / "transcript_full.jsonl")))
        self.assertLess(time.monotonic() - started, 3)
        self.assertEqual(self.usage(), [{"status": "unavailable", "reason": "unreadable"}])

    def test_only_the_tail_of_a_long_transcript_is_read(self):
        self.assertEqual(HOOK.read_text().count("TAIL_KEEP = 1 << 22"), 1)
        tail = 1 << 22
        later = transcript(*[{"step_index": 10 + index, "content": "x" * 1000} for index in range(4300)])
        self.assertGreater(len(later), tail)
        call = response(1, input=11945, output=258)
        unknown = {"status": "unavailable", "reason": "no-record"}
        known = {"status": "ok", "input": 11945, "output": 258, "cacheRead": 0, "model": "record-model"}
        cases = [("record before the tail", transcript(call) + later, unknown),
                 ("first line cut by the bound", later + transcript(call), known),
                 ("record longer than the tail",
                  transcript(response(1, content="x" * tail)), unknown)]
        for name, data, _ in cases:
            with self.subTest(case=name):
                self.run_hook("PostInvocation", data=encoded(invocation(1, self.write("t.jsonl", data))))
        self.assertEqual(self.usage(), [expected for _, _, expected in cases])


class Response(HookCase):
    def test_invalid_argument_logs_nothing_and_answers_empty_object(self):
        for args in ([], ["Stop", "extra"], ["Unexpected"], ["stop"], ["PreToolUse"]):
            with self.subTest(args=args):
                self.run_hook(*args, data=encoded(payload("Stop")))
        self.assertFalse((self.cwd / "hooklog.ndjson").exists())

    def test_unparsable_stdin_logs_null_payload_and_answers_empty_object(self):
        bad = (b"", b"{not json", b"[1, 2]", b'{"conversationId":', b"\xff\xfe")
        for data in bad:
            with self.subTest(data=data):
                self.run_hook("Stop", data=data)
        lines = self.lines()
        self.assertEqual([line["payload"] for line in lines], [None] * len(bad))
        self.assertTrue(all(set(line) == LINE_KEYS | {"stop"} for line in lines),
                        "a Stop line states what agy said about the ending: here, nothing")

    def test_closed_stdin_logs_null_payload_and_answers_empty_object(self):
        proc = subprocess.run(["/bin/sh", "-c", '"$1" "$2" <&-', "sh", str(HOOK), "Stop"],
                              cwd=self.cwd, env=self.env(), capture_output=True, timeout=10)
        self.assertEqual((proc.returncode, proc.stdout, proc.stderr), EMPTY_RESPONSE)
        self.assertEqual(self.lines()[0]["payload"], None)

    def test_oversized_stdin_is_drained_and_logged_as_null_payload(self):
        big = encoded(payload("Stop", lastUserInput="x" * (3 << 20)))
        self.assertGreater(len(big), 1 << 20)
        proc = subprocess.Popen([str(HOOK), "Stop"], cwd=self.cwd, env=self.env(),
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE)
        # A write fails with BrokenPipeError if the hook exits before
        # draining stdin; that is the regression this test protects.
        for offset in range(0, len(big), 1 << 16):
            proc.stdin.write(big[offset:offset + (1 << 16)])
        proc.stdin.close()
        out, err = proc.communicate(timeout=10)
        self.assertEqual((proc.returncode, out, err), EMPTY_RESPONSE)
        self.assertEqual(self.lines()[0]["payload"], None)

    def test_unwritable_log_leaves_response_unchanged(self):
        os.mkfifo(self.cwd / "hooklog.ndjson")  # no reader: the hook must not block
        self.run_hook("Stop", data=encoded(payload("Stop")))

        other = self.cwd / "dir-in-the-way"
        (other / "hooklog.ndjson").mkdir(parents=True)
        self.run_hook("PostInvocation", data=encoded(payload("PostInvocation")))

    @unittest.skipIf(os.geteuid() == 0, "root ignores directory permissions")
    def test_read_only_log_directory_leaves_response_unchanged(self):
        locked = self.cwd / "locked"
        locked.mkdir()
        os.chmod(locked, 0o500)
        self.addCleanup(os.chmod, locked, 0o700)
        self.run_hook("Stop", data=encoded(payload("Stop")), cwd=locked)
        self.assertFalse((locked / "hooklog.ndjson").exists())

    def test_closed_stdout_still_exits_zero_and_logs(self):
        proc = subprocess.run(["/bin/sh", "-c", '"$1" "$2" >&-', "sh", str(HOOK), "Stop"],
                              cwd=self.cwd, env=self.env(), input=encoded(payload("Stop")),
                              capture_output=True, timeout=10)
        self.assertEqual((proc.returncode, proc.stdout, proc.stderr), (0, b"", b""))
        self.assertEqual(len(self.lines()), 1)

    def test_unexpected_handler_error_is_swallowed(self):
        hook = load_hook_module()

        def broken(argv):
            raise RuntimeError("intentionally broken handler")

        hook.handle = broken
        with captured_fd(1) as out, captured_fd(2) as err:
            hook.main()
            stdout, stderr = out(), err()
        self.assertEqual(stdout, b"{}\n")
        self.assertEqual(stderr, b"", "a swallowed error leaves no traceback")


SAMPLES = {
    "SessionStart": payload("SessionStart"),
    "PostInvocation": payload("PostInvocation", invocationNum=0, initialNumSteps=3),
    "PostToolUse": payload("PostToolUse", stepIdx=2, error="",
                           toolCall={"id": "call_1", "name": "read_file",
                                     "args": {"TargetFile": "x"}}),
    "Stop": payload("Stop", executionNum=0, terminationReason="NO_TOOL_CALL", error="",
                    fullyIdle=True, continuationActive=False),
}


class Export(HookCase):
    """The hook against a stub Langfuse that speaks plain HTTP."""

    @classmethod
    def setUpClass(cls):
        cls.server = start_stub()
        cls.url = "http://127.0.0.1:%d" % cls.server.server_address[1]

    @classmethod
    def tearDownClass(cls):
        stop_stub(cls.server)

    def setUp(self):
        super().setUp()
        Stub.requests, Stub.script, Stub.pages = [], [], {}

    def configured(self, **extra):
        return {"LANGFUSE_PUBLIC_KEY": "pk-lf-test", "LANGFUSE_SECRET_KEY": "sk-lf-test",
                "LANGFUSE_BASE_URL": self.url, **extra}

    def spans(self):
        """The one span of each request the stub received."""
        spans = []
        for request in Stub.requests:
            self.assertEqual(request["path"], "/api/public/otel/v1/traces")
            resource, = json.loads(request["body"])["resourceSpans"]
            scope, = resource["scopeSpans"]
            self.assertEqual(len(scope["spans"]), 1, "a hook exports exactly one span")
            spans.append((resource, scope["spans"][0]))
        return spans

    def test_root_and_later_spans_share_one_trace_and_its_session(self):
        for event in EVENTS:
            self.run_hook(event, data=encoded(SAMPLES[event]), config=self.configured())

        exported = self.spans()
        self.assertEqual(len(exported), 4)
        resource, root = exported[0]
        self.assertEqual([item["key"] for item in resource["resource"]["attributes"]],
                         ["service.name"])
        self.assertRegex(root["spanId"], r"^[0-9a-f]{16}$")
        self.assertNotIn("parentSpanId", root, "the conversation span is the root")
        self.assertEqual((root["name"], attribute(root, "langfuse.observation.type")),
                         (TRACE_NAME, "agent"))
        for (resource, span), event in zip(exported[1:], EVENTS[1:]):
            with self.subTest(event=event):
                self.assertEqual(set(span), SPAN_KEYS | {"parentSpanId"})
                self.assertEqual(span["parentSpanId"], root["spanId"])
        self.assertEqual([span["name"] for _, span in exported[1:]],
                         ["agy-model-call", "read_file", "agy-turn-end"])
        self.assertEqual([attribute(span, "langfuse.observation.type") for _, span in exported[1:]],
                         ["generation", "tool", "span"])
        self.assertEqual(attribute(exported[1][1], "langfuse.observation.model.name"), "model-x")
        for _, span in exported:
            self.assertEqual(span["traceId"], CID_HEX, "the trace id is the conversationId")
            self.assertEqual(attribute(span, "langfuse.session.id"), CID)
            self.assertEqual(attribute(span, "langfuse.trace.name"), TRACE_NAME)
            self.assertRegex(span["startTimeUnixNano"], r"^\d{19}$")
            self.assertEqual(span["endTimeUnixNano"], span["startTimeUnixNano"])

        headers = Stub.requests[0]["headers"]
        token = base64.b64encode(b"pk-lf-test:sk-lf-test").decode()
        self.assertEqual(headers.get("Authorization"), "Basic " + token)
        self.assertEqual(headers.get("Content-Type"), "application/json")
        self.assertEqual(headers.get("x-langfuse-ingestion-version"), "4")
        self.assertEqual(headers.get("User-Agent"), "agy-langfuse")
        for outcome in self.sent():
            self.assertEqual((outcome["status"], outcome["attempts"]), ("ok", 1))

    def test_span_ids_are_stable_where_the_payload_has_a_stable_key(self):
        runs = [("SessionStart", SAMPLES["SessionStart"]), ("SessionStart", SAMPLES["SessionStart"]),
                ("PostInvocation", SAMPLES["PostInvocation"]),
                ("PostInvocation", SAMPLES["PostInvocation"]),
                ("PostInvocation", payload("PostInvocation", initialNumSteps=5)),
                ("PostToolUse", SAMPLES["PostToolUse"]),
                ("PostToolUse", payload("PostToolUse", stepIdx=9, toolCall=SAMPLES["PostToolUse"]["toolCall"])),
                ("PostToolUse", payload("PostToolUse", stepIdx=2, toolCall={"id": "call_2", "name": "read_file"})),
                ("PostToolUse", payload("PostToolUse", stepIdx=4)),
                ("PostToolUse", payload("PostToolUse", stepIdx=4)),
                ("PostToolUse", payload("PostToolUse", stepIdx=5)),
                ("Stop", SAMPLES["Stop"]), ("Stop", SAMPLES["Stop"])]
        for event, body in runs:
            self.run_hook(event, data=encoded(body), config=self.configured())
        ids = [span["spanId"] for _, span in self.spans()]
        root, sessions, generations, tools, stops = ids[0], ids[0:2], ids[2:5], ids[5:11], ids[11:13]
        self.assertEqual(sessions[0], sessions[1], "the root id follows the conversation")
        self.assertEqual(generations[0], generations[1], "a model call is keyed by its step")
        self.assertNotEqual(generations[0], generations[2])
        self.assertEqual(tools[0], tools[1], "a tool call is keyed by its call id, not its step")
        self.assertNotEqual(tools[0], tools[2])
        self.assertEqual(tools[3], tools[4], "without a call id the step keys the span")
        self.assertNotEqual(tools[3], tools[5])
        self.assertNotEqual(stops[0], stops[1], "Stop has no stable key, so ids never collide")
        for _, span in self.spans()[2:]:
            self.assertEqual(span["parentSpanId"], root)
        units = {sessions[0], generations[0], generations[2], tools[0], tools[2], tools[3],
                 tools[5], stops[0], stops[1]}
        self.assertEqual(len(units), 9, "distinct units never share an id")

    def test_sent_span_carries_the_content_but_never_paths_or_unknown_keys(self):
        bodies = {
            "SessionStart": payload("SessionStart", lastUserInput="PROMPT-SENTINEL one"),
            "PostInvocation": payload("PostInvocation", initialNumSteps=7,
                                      lastUserInput="PROMPT-SENTINEL two",
                                      transcriptPath=str(self.write("t.jsonl", transcript(response(
                                          7, content="REPLY-SENTINEL", thinking="THINKING-SENTINEL",
                                          tool_calls=[{"name": "write_file",
                                                       "args": "ARGS-SENTINEL"}]))))),
            "PostToolUse": payload("PostToolUse", stepIdx=4, error="ERROR-SENTINEL: exit 1",
                                   lastUserInput="PROMPT-SENTINEL three",
                                   toolCall={"id": "call_3", "name": "write_file",
                                             "args": {"TargetFile": "ARG-SENTINEL.txt",
                                                      "Content": "OUTPUT-SENTINEL"}}),
            "Stop": payload("Stop", executionNum=0, terminationReason="ERROR",
                            error="ERROR-SENTINEL: provider exploded",
                            lastUserInput="PROMPT-SENTINEL four", futureField="FUTURE-SENTINEL"),
        }
        for event, body in bodies.items():
            self.run_hook(event, data=encoded(body), config=self.configured())

        wire = b"".join(request["body"] for request in Stub.requests).decode()
        for carried in ("PROMPT-SENTINEL one", "REPLY-SENTINEL", "THINKING-SENTINEL",
                        "ARGS-SENTINEL", "ARG-SENTINEL.txt", "OUTPUT-SENTINEL",
                        "ERROR-SENTINEL: exit 1", "ERROR-SENTINEL: provider exploded"):
            self.assertIn(carried, wire, "the session's content is captured (ADR-0006)")
        for secret in ("PATH-SENTINEL", "/home/user", "FUTURE-SENTINEL", self.cwd.name):
            self.assertNotIn(secret, wire, "paths and unknown keys are not content")
        log = (self.cwd / "hooklog.ndjson").read_text()
        for secret in ("PROMPT-SENTINEL", "ARG-SENTINEL", "OUTPUT-SENTINEL", "ERROR-SENTINEL",
                       "REPLY-SENTINEL", "THINKING-SENTINEL", "PATH-SENTINEL", "/home/user",
                       "FUTURE-SENTINEL", self.cwd.name):
            self.assertNotIn(secret, log, "the log stays metadata-only")
        for _, span in self.spans():
            self.assertTrue({item["key"] for item in span["attributes"]} <= SAFE_ATTRIBUTES,
                            "only known attribute keys are exported")

    def test_tool_call_carries_its_name_status_and_step(self):
        call = {"id": "call_1", "name": "read_file", "args": {"TargetFile": "ARG-SENTINEL"}}
        bodies = [payload("PostToolUse", stepIdx=4, error="", toolCall=call),
                  payload("PostToolUse", stepIdx=8, error="ERROR-SENTINEL: not found",
                          toolCall=dict(call, id="call_2")),
                  payload("PostToolUse", toolCall=dict(call, id="call_3")),   # no step to correlate
                  payload("PostToolUse", stepIdx=True, toolCall=dict(call, id="call_4")),
                  payload("PostToolUse", stepIdx=4.0, toolCall=dict(call, id="call_5")),
                  payload("PostToolUse", stepIdx=-1, toolCall=dict(call, id="call_6")),
                  payload("PostToolUse", stepIdx=2 ** 53 - 1, toolCall=dict(call, id="call_7")),
                  payload("PostToolUse", stepIdx=2 ** 53, toolCall=dict(call, id="call_8")),
                  payload("PostToolUse", stepIdx=10 ** 40, toolCall=dict(call, id="call_9"))]
        for body in bodies:
            self.run_hook("PostToolUse", data=encoded(body), config=self.configured())

        exported = [span for _, span in self.spans()]
        self.assertEqual([span["name"] for span in exported], ["read_file"] * 9)
        self.assertEqual([attribute(span, "langfuse.observation.type") for span in exported],
                         ["tool"] * 9)
        self.assertEqual([attribute(span, "langfuse.observation.metadata.toolStatus")
                          for span in exported], ["ok", "failed"] + ["ok"] * 7)
        self.assertEqual([attribute(span, "langfuse.observation.metadata.stepIdx") for span in exported],
                         ["4", "8", None, None, None, None, "9007199254740991", None, None],
                         "a step is exported only as a non-negative integer that is exact as a JSON number")
        self.assertEqual([attribute(span, "langfuse.observation.level") for span in exported],
                         [None, "ERROR"] + [None] * 7)
        wire = b"".join(request["body"] for request in Stub.requests)
        self.assertIn(b"ARG-SENTINEL", wire, "the arguments are captured (ADR-0006)")
        self.assertIn(b"ERROR-SENTINEL", wire, "a failure's error text is captured")

    def test_turn_end_carries_the_reason_and_the_execution_number_agy_states(self):
        bodies = [payload("Stop", executionNum=0, terminationReason="NO_TOOL_CALL", error=""),
                  payload("Stop", executionNum=3, terminationReason="MAX_INVOCATIONS"),
                  payload("Stop", executionNum=0, terminationReason="m" * 257),
                  payload("Stop", executionNum=0, terminationReason=None),
                  payload("Stop", executionNum=0, terminationReason=["ERROR"]),
                  payload("Stop", executionNum=True, terminationReason="NO_TOOL_CALL"),
                  payload("Stop", executionNum="0", terminationReason="NO_TOOL_CALL"),
                  payload("Stop", executionNum=0.0, terminationReason="NO_TOOL_CALL"),
                  payload("Stop", executionNum=-1, terminationReason="NO_TOOL_CALL"),
                  payload("Stop", terminationReason="NO_TOOL_CALL"),
                  payload("Stop", executionNum=2 ** 53 - 1, terminationReason="NO_TOOL_CALL"),
                  payload("Stop", executionNum=2 ** 53, terminationReason="NO_TOOL_CALL"),
                  payload("Stop", executionNum=10 ** 40, terminationReason="NO_TOOL_CALL")]
        for body in bodies:
            self.run_hook("Stop", data=encoded(body), config=self.configured())

        exported = [span for _, span in self.spans()]
        self.assertEqual([attribute(span, "langfuse.observation.type") for span in exported],
                         ["span"] * len(bodies))
        self.assertEqual([attribute(span, "langfuse.observation.metadata.terminationReason")
                          for span in exported],
                         ["NO_TOOL_CALL", "MAX_INVOCATIONS", None, None, None] + ["NO_TOOL_CALL"] * 8,
                         "a reason that is not a short string is not exported")
        self.assertEqual([attribute(span, "langfuse.observation.metadata.executionNum")
                          for span in exported],
                         ["0", "3", "0", "0", "0"] + [None] * 5 + ["9007199254740991", None, None],
                         "an execution number is exported only as a non-negative integer "
                         "that is exact as a JSON number")
        self.assertEqual([attribute(span, "langfuse.observation.level") for span in exported],
                         [None] * len(bodies), "an ending without a stated error is not flagged")
        self.assertEqual([attribute(span, "langfuse.observation.status_message")
                          for span in exported], [None] * len(bodies))

    def test_ending_with_an_error_exports_the_text_agy_sent(self):
        ended, long_text = "ERROR-SENTINEL: provider exploded", "ERROR-SENTINEL: " + "x" * 5000
        bodies = [payload("Stop", executionNum=0, terminationReason="ERROR", error=ended),
                  payload("Stop", executionNum=1, terminationReason="TERMINAL_CUSTOM_HOOK",
                          error=long_text),
                  payload("Stop", executionNum=0, terminationReason="ERROR"),   # the reason alone
                  payload("Stop", executionNum=0, terminationReason="NO_TOOL_CALL", error=None)]
        for body in bodies:
            self.run_hook("Stop", data=encoded(body), config=self.configured())

        exported = [span for _, span in self.spans()]
        self.assertEqual([attribute(span, "langfuse.observation.level") for span in exported],
                         ["ERROR", "ERROR", "ERROR", None])
        messages = [attribute(span, "langfuse.observation.status_message") for span in exported]
        self.assertEqual(messages, [ended, long_text, load_hook_module().STOP_ERROR_MESSAGE, None],
                         "the text agy sent, the fixed sentence only when agy sent none")
        self.assertEqual([attribute(span, "langfuse.observation.metadata.terminationReason")
                          for span in exported],
                         ["ERROR", "TERMINAL_CUSTOM_HOOK", "ERROR", "NO_TOOL_CALL"],
                         "the reason is agy's, whatever made the ending an error")
        wire = b"".join(request["body"] for request in Stub.requests)
        self.assertIn(b"ERROR-SENTINEL: provider exploded", wire)
        self.assertIn(b"x" * 5000, wire)
        self.assertNotIn("ERROR-SENTINEL", (self.cwd / "hooklog.ndjson").read_text())
        self.assertEqual(self.stop(), [{"status": "error"}] * 3 + [{"status": "ok"}])

    def test_generation_carries_the_usage_and_model_of_its_record(self):
        path = self.write("transcript_full.jsonl", transcript(
            response(1, input=11945, output=258, cache=7493), response(3, input=2334, output=2073)))
        for step in (1, 3):
            self.run_hook("PostInvocation", data=encoded(invocation(step, path)), config=self.configured())

        details = ('{"input":11945,"output":258,"cacheRead":7493}', '{"input":2334,"output":2073,"cacheRead":0}')
        for (resource, span), expected in zip(self.spans(), details):
            with self.subTest(span=span["spanId"]):
                self.assertEqual(attribute(span, "langfuse.observation.usage_details"), expected)
                self.assertEqual(attribute(span, "langfuse.observation.model.name"), "record-model")
                self.assertIsNone(attribute(span, "langfuse.observation.level"))
                self.assertIsNone(attribute(span, "langfuse.observation.metadata.captureStatus"))
        self.assertEqual([outcome["status"] for outcome in self.sent()], ["ok", "ok"])
        wire = b"".join(request["body"] for request in Stub.requests)
        self.assertIn(b"CONTENT-SENTINEL the reply", wire, "the reply is captured (ADR-0006)")
        self.assertIn(b"THINKING-SENTINEL", wire)
        self.assertIn(b"ARGS-SENTINEL", wire)

    def test_generation_whose_record_cannot_be_trusted_is_a_warning_without_usage(self):
        call = response(1)
        trusted = invocation(1, self.write("good.jsonl", transcript(call)))
        untrusted = [invocation(1, self.cwd / "absent.jsonl"),
                     invocation(1, self.write("drifted.jsonl", transcript(response(1, input="9550")))),
                     invocation(2, self.write("t.jsonl", transcript(call)))]
        for body in [trusted] + untrusted:
            self.run_hook("PostInvocation", data=encoded(body), config=self.configured())

        exported = [span for _, span in self.spans()]
        self.assertEqual(len(exported), 4, "an unknown record never drops the generation")
        good, warnings = exported[0], exported[1:]
        self.assertEqual([span["spanId"] for span in warnings[:2]], [good["spanId"]] * 2,
                         "the id follows the step, never the record")
        self.assertNotEqual(warnings[2]["spanId"], good["spanId"])
        for span in warnings:
            with self.subTest(span=span["spanId"]):
                keys = [item["key"] for item in span["attributes"]]
                self.assertNotIn("langfuse.observation.usage_details", keys, "unknown is never a zero")
                self.assertEqual(attribute(span, "langfuse.observation.level"), "WARNING")
                self.assertEqual(attribute(span, "langfuse.observation.metadata.captureStatus"),
                                 "unavailable")
                self.assertEqual(attribute(span, "langfuse.observation.model.name"), "model-x")
                self.assertEqual(span["parentSpanId"], good["parentSpanId"])
        self.assertEqual([outcome["status"] for outcome in self.sent()], ["ok"] * 4)

    def test_a_crashing_transcript_reader_still_exports_the_generation_as_unknown(self):
        broken = Path(self._tmp.name, "crashing", "hook.py")   # the same hook, a reader that raises
        broken.parent.mkdir()
        marker = "def capture_for(payload):\n"
        self.assertEqual(HOOK.read_text().count(marker), 1)
        broken.write_text(HOOK.read_text().replace(
            marker, marker + '    raise RuntimeError("READER-SENTINEL crashed")\n'))
        broken.chmod(0o755)
        proc = subprocess.run([str(broken), "PostInvocation"], cwd=self.cwd,
                              env=self.env(**self.configured()),
                              input=encoded(SAMPLES["PostInvocation"]), capture_output=True, timeout=10)
        self.assertEqual((proc.returncode, proc.stdout, proc.stderr), EMPTY_RESPONSE)
        self.assertEqual(self.sent()[0]["status"], "ok")
        self.assertEqual(self.lines()[0]["usage"], {"status": "unavailable", "reason": "failed"})
        span = self.spans()[0][1]
        self.assertEqual(attribute(span, "langfuse.observation.level"), "WARNING")
        self.assertIsNone(attribute(span, "langfuse.observation.usage_details"))
        self.assertNotIn("READER-SENTINEL", (self.cwd / "hooklog.ndjson").read_text())

    def write_config(self, host, mode=0o600, where="xdg"):
        """A config file under XDG_CONFIG_HOME (default), else under $HOME/.config."""
        path = self.cwd / where / "agy-langfuse" / "config.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"host": host, "publicKey": "pk-lf-file",
                                    "secretKey": "sk-lf-file"}))
        path.chmod(mode)

    def used_key(self, request):
        token = request["headers"].get("Authorization").split(" ", 1)[1]
        return base64.b64decode(token).decode().split(":", 1)[0]

    def test_env_config_wins_and_file_config_is_used_when_env_is_incomplete(self):
        self.write_config(self.url)
        env = {"LANGFUSE_PUBLIC_KEY": "pk-lf-env", "LANGFUSE_SECRET_KEY": "sk-lf-env",
               "LANGFUSE_BASE_URL": self.url}

        self.run_hook("Stop", data=encoded(SAMPLES["Stop"]))               # the file alone
        self.run_hook("Stop", data=encoded(SAMPLES["Stop"]),               # incomplete env
                      config={"LANGFUSE_PUBLIC_KEY": "pk-lf-env"})
        self.run_hook("Stop", data=encoded(SAMPLES["Stop"]), config=env)   # complete env
        self.assertEqual([self.used_key(request) for request in Stub.requests],
                         ["pk-lf-file", "pk-lf-file", "pk-lf-env"])

        Stub.requests = []
        self.write_config(self.url, mode=0o644)     # keys readable by others
        self.run_hook("Stop", data=encoded(SAMPLES["Stop"]))
        self.write_config("langfuse.example")       # no scheme: no endpoint
        self.run_hook("Stop", data=encoded(SAMPLES["Stop"]))
        self.assertEqual(Stub.requests, [], "a refused file sends nothing")
        self.assertEqual([outcome["status"] for outcome in self.sent()[3:]], ["bad-config"] * 2)

    def test_unconfigured_hook_opens_no_connection_and_logs_the_reason(self):
        for event in EVENTS:
            self.run_hook(event, data=encoded(SAMPLES[event]))
        self.assertEqual(Stub.requests, [])
        self.assertEqual(self.sent(), [UNCONFIGURED] * 4)

    def test_keys_without_a_host_send_nothing_there_is_no_default_endpoint(self):
        """The host is required: keys alone name no server, and none is assumed."""
        incomplete = [{"LANGFUSE_PUBLIC_KEY": "pk-lf-test", "LANGFUSE_SECRET_KEY": "sk-lf-test"},
                      {"LANGFUSE_BASE_URL": self.url},
                      {**self.configured(), "LANGFUSE_BASE_URL": ""},
                      {**self.configured(), "LANGFUSE_SECRET_KEY": ""}]
        for config in incomplete:
            self.run_hook("Stop", data=encoded(SAMPLES["Stop"]), config=config)
        self.assertEqual(Stub.requests, [], "an incomplete environment is no configuration")
        self.assertEqual(self.sent(), [UNCONFIGURED] * 4)

    def test_an_invalid_environment_is_refused_and_never_falls_back_to_the_file(self):
        """Stated but malformed: nothing is sent, and the file's server is not used instead."""
        self.write_config(self.url)
        origin = "127.0.0.1:%d" % self.server.server_address[1]
        refused = [("langfuse.example", "pk-lf-test", "sk-lf-test"),          # no scheme
                   ("ftp://" + origin, "pk-lf-test", "sk-lf-test"),           # not http(s)
                   ("http://pk:sk@" + origin, "pk-lf-test", "sk-lf-test"),    # credentials
                   ("http://" + origin + "/?x=1", "pk-lf-test", "sk-lf-test"),    # a query
                   ("http://" + origin + "/#top", "pk-lf-test", "sk-lf-test"),    # a fragment
                   ("http://127.0.0.1\t:%d" % self.server.server_address[1],
                    "pk-lf-test", "sk-lf-test"),                         # a tab urlsplit drops
                   ("https://langfuse.example ", "pk-lf-test", "sk-lf-test"),   # a space, no port
                   (self.url, "pk:l", "sk-lf-test")]                        # would split the token
        for host, public_key, secret_key in refused:
            self.run_hook("Stop", data=encoded(SAMPLES["Stop"]), config={
                "LANGFUSE_PUBLIC_KEY": public_key, "LANGFUSE_SECRET_KEY": secret_key,
                "LANGFUSE_BASE_URL": host})
        self.assertEqual(Stub.requests, [], "a refused environment sends nothing")
        self.assertEqual([outcome["status"] for outcome in self.sent()],
                         ["bad-config"] * len(refused))

    def test_a_config_file_must_be_private_complete_and_name_an_http_s_origin(self):
        """Each rule of the file refuses on its own; a refused file still leaves exit 0."""
        origin = "127.0.0.1:%d" % self.server.server_address[1]
        refused = [(self.url, 0o640), (self.url, 0o604), (self.url, 0o610),  # group or other bits
                   ("", 0o600), (None, 0o600),                                 # no host
                   ("ftp://" + origin, 0o600), ("http://pk:sk@" + origin, 0o600)]
        for host, mode in refused:
            self.write_config(host, mode=mode)
            self.run_hook("Stop", data=encoded(SAMPLES["Stop"]))
        self.assertEqual(Stub.requests, [], "a refused file sends nothing")
        self.assertEqual([outcome["status"] for outcome in self.sent()],
                         ["bad-config"] * len(refused))

        self.write_config(self.url, mode=0o400)                # owner-read-only is still private
        self.write_config(self.url, mode=0o400, where=".config")
        self.run_hook("Stop", data=encoded(SAMPLES["Stop"]))
        self.run_hook("Stop", data=encoded(SAMPLES["Stop"]),   # no XDG_CONFIG_HOME: ~/.config
                      config={"XDG_CONFIG_HOME": ""})
        self.assertEqual([self.used_key(request) for request in Stub.requests], ["pk-lf-file"] * 2)
        self.assertEqual([outcome["status"] for outcome in self.sent()[len(refused):]], ["ok"] * 2)

    def test_payload_without_a_uuid_conversation_id_or_stable_key_sends_nothing(self):
        cases = [("SessionStart", payload("SessionStart", conversationId="cid-1")),
                 ("SessionStart", payload("SessionStart", conversationId=123)),
                 ("Stop", payload("Stop", conversationId=None)),
                 ("PostInvocation", payload("PostInvocation", initialNumSteps=None)),
                 ("PostInvocation", payload("PostInvocation", initialNumSteps="3")),
                 ("PostInvocation", payload("PostInvocation", initialNumSteps=True)),
                 ("PostToolUse", payload("PostToolUse"))]
        for event, body in cases:
            self.run_hook(event, data=encoded(body), config=self.configured())
        self.assertEqual(Stub.requests, [])
        self.assertEqual([outcome["status"] for outcome in self.sent()],
                         ["no-conversation"] * 3 + ["no-key"] * 4)

    def test_http_500_is_retried_once_with_identical_bytes(self):
        Stub.script = [(500, b"boom-SENTINEL"), (200, b"{}")]
        self.run_hook("Stop", data=encoded(SAMPLES["Stop"]), config=self.configured())
        first, second = Stub.requests
        self.assertEqual((first["body"], first["headers"].get("Authorization")),
                         (second["body"], second["headers"].get("Authorization")))
        outcome = self.sent()[0]
        self.assertEqual((outcome["status"], outcome["attempts"]), ("ok", 2))
        self.assertNotIn("boom-SENTINEL", (self.cwd / "hooklog.ndjson").read_text(),
                         "the server's error text is content")

    def test_http_500_twice_fails_open_without_a_third_attempt(self):
        Stub.script = [(502, b""), (503, b"")]
        self.run_hook("Stop", data=encoded(SAMPLES["Stop"]), config=self.configured())
        self.assertEqual(len(Stub.requests), 2)
        self.assertEqual((self.sent()[0]["status"], self.sent()[0]["attempts"]), ("http-503", 2))

    def test_http_401_is_not_retried(self):
        Stub.script = [(401, b'{"error":"Unauthorized"}')]
        self.run_hook("Stop", data=encoded(SAMPLES["Stop"]), config=self.configured())
        self.assertEqual(len(Stub.requests), 1)
        self.assertEqual(self.sent()[0]["status"], "http-401")

    def test_rejected_span_in_a_200_response_is_reported(self):
        Stub.script = [(200, b'{"partialSuccess":{"rejectedSpans":1,"errorMessage":"REASON-SENTINEL"}}')]
        self.run_hook("Stop", data=encoded(SAMPLES["Stop"]), config=self.configured())
        self.assertEqual(len(Stub.requests), 1)
        self.assertEqual(self.sent()[0]["status"], "rejected")
        self.assertNotIn("REASON-SENTINEL", (self.cwd / "hooklog.ndjson").read_text())

    def test_get_through_the_transport_carries_no_export_headers(self):
        hook = load_hook_module()
        Stub.pages = {"/api/public/health": [(200, b'{"data":[]}')]}
        settings, _ = hook.parse_config(self.url, "pk-lf-test", "sk-lf-test")
        status, data = hook.exchange(settings, "GET", "/api/public/health", None,
                                     time.monotonic() + 5)
        self.assertEqual((status, json.loads(data)), (200, {"data": []}))
        request, = Stub.requests
        self.assertEqual((request["method"], request["path"]), ("GET", "/api/public/health"))
        token = base64.b64encode(b"pk-lf-test:sk-lf-test").decode()
        self.assertEqual(request["headers"].get("Authorization"), "Basic " + token)
        self.assertIsNone(request["headers"].get("Content-Type"))
        self.assertIsNone(request["headers"].get("x-langfuse-ingestion-version"))

    def test_closed_port_fails_open_as_unreachable(self):
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        started = time.monotonic()
        self.run_hook("Stop", data=encoded(SAMPLES["Stop"]),
                      config=self.configured(LANGFUSE_BASE_URL="http://127.0.0.1:%d" % port))
        outcome = self.sent()[0]
        self.assertEqual((outcome["status"], outcome["attempts"]), ("unreachable", 2))
        self.assertLess(time.monotonic() - started, 3, "a refused connection is not waited on")

    def test_silent_server_fails_open_within_the_time_budget(self):
        Stub.script = ["hang", "hang"]
        quick = Path(self._tmp.name, "quick", "hook.py")   # the same hook, a shorter attempt
        quick.parent.mkdir()
        source = HOOK.read_text()
        self.assertEqual(source.count("ATTEMPT_SECONDS = 4.0"), 1)
        quick.write_text(source.replace("ATTEMPT_SECONDS = 4.0", "ATTEMPT_SECONDS = 0.2"))
        quick.chmod(0o755)
        started = time.monotonic()
        proc = subprocess.run([str(quick), "Stop"], cwd=self.cwd, env=self.env(**self.configured()),
                              input=encoded(SAMPLES["Stop"]), capture_output=True, timeout=10)
        self.assertEqual((proc.returncode, proc.stdout, proc.stderr), EMPTY_RESPONSE)
        outcome = self.lines()[0]["send"]
        self.assertEqual((outcome["status"], outcome["attempts"]), ("timeout", 2))
        self.assertLess(time.monotonic() - started, 3, "delivery is bounded by its budget")


class ContentCapture(Export):
    """Full content capture (ADR-0006): what the session said is on the span,
    cut when it must be, marked whenever it was cut, never in the log."""

    def test_generation_input_is_the_context_added_since_the_previous_call(self):
        path = self.write("transcript_full.jsonl", transcript(
            {"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "status": "DONE",
             "content": "PROMPT-SENTINEL"},
            response(1, input=11945, output=258),
            {"step_index": 2, "source": "MODEL", "type": "GENERIC", "status": "DONE",
             "content": "TOOL-OUTPUT-SENTINEL"},
            response(3, input=2334, output=2073, cache=29459)))
        for step in (1, 3):
            self.run_hook("PostInvocation", data=encoded(invocation(step, path)),
                          config=self.configured())

        first, second = [span for _, span in self.spans()]
        self.assertEqual(json.loads(attribute(first, "langfuse.observation.input")),
                         [{"role": "user", "content": "PROMPT-SENTINEL"}])
        self.assertEqual(json.loads(attribute(first, "langfuse.observation.output")),
                         {"content": "CONTENT-SENTINEL the reply", "thinking": "THINKING-SENTINEL",
                          "toolCalls": [{"name": "write_file", "args": "ARGS-SENTINEL"}]})
        self.assertEqual(json.loads(attribute(second, "langfuse.observation.input")),
                         [{"role": "tool", "content": "TOOL-OUTPUT-SENTINEL"}],
                         "only what this call added: the previous call's answer is not input again")
        self.assertEqual(json.loads(attribute(second, "langfuse.observation.output")),
                         {"content": "CONTENT-SENTINEL the reply", "thinking": "THINKING-SENTINEL",
                          "toolCalls": [{"name": "write_file", "args": "ARGS-SENTINEL"}]})
        self.assertNotIn("SENTINEL", (self.cwd / "hooklog.ndjson").read_text(),
                         "the log stays metadata-only")

    def test_tool_observation_carries_args_and_the_recorded_result(self):
        path = self.write("transcript_full.jsonl", transcript(
            response(1, tool_calls=[{"name": "read_file", "args": "{\"path\": \"a.txt\"}"}]),
            {"step_index": 2, "source": "MODEL", "type": "GENERIC", "status": "DONE",
             "content": "TOOL-RESULT-SENTINEL"}))
        body = payload("PostToolUse", stepIdx=2, error="", transcriptPath=str(path),
                       toolCall={"id": "call_1", "name": "read_file", "args": "{\"path\": \"a.txt\"}"})
        self.run_hook("PostToolUse", data=encoded(body), config=self.configured())

        span = self.spans()[0][1]
        self.assertEqual(json.loads(attribute(span, "langfuse.observation.input")), {"path": "a.txt"})
        self.assertEqual(json.loads(attribute(span, "langfuse.observation.output")),
                         {"content": "TOOL-RESULT-SENTINEL"})

    def test_a_failed_tool_call_exports_the_error_text_agy_sent(self):
        body = payload("PostToolUse", stepIdx=8, error="TOOL-ERROR-SENTINEL: exit 1",
                       toolCall={"id": "call_2", "name": "run_command", "args": "ls -la"})
        self.run_hook("PostToolUse", data=encoded(body), config=self.configured())

        span = self.spans()[0][1]
        self.assertEqual(json.loads(attribute(span, "langfuse.observation.input")),
                         {"args": "ls -la"}, "args that are not JSON ride as the raw string")
        self.assertEqual(json.loads(attribute(span, "langfuse.observation.output")),
                         {"error": "TOOL-ERROR-SENTINEL: exit 1"})
        self.assertEqual(attribute(span, "langfuse.observation.level"), "ERROR")

    def test_the_first_prompt_is_the_trace_input(self):
        self.run_hook("SessionStart",
                      data=encoded(payload("SessionStart", lastUserInput="FIRST-PROMPT-SENTINEL")),
                      config=self.configured())

        self.assertEqual(attribute(self.spans()[0][1], "langfuse.trace.input"),
                         "FIRST-PROMPT-SENTINEL")

    def test_turn_end_carries_the_newest_reply(self):
        path = self.write("transcript_full.jsonl", transcript(
            response(1, content="EARLY-SENTINEL"), response(3, content="FINAL-REPLY-SENTINEL")))
        body = payload("Stop", executionNum=0, terminationReason="NO_TOOL_CALL",
                       transcriptPath=str(path))
        self.run_hook("Stop", data=encoded(body), config=self.configured())

        self.assertEqual(json.loads(attribute(self.spans()[0][1], "langfuse.observation.output")),
                         {"content": "FINAL-REPLY-SENTINEL"}, "the newest reply that has content")

    def test_content_is_cut_and_the_cut_is_marked(self):
        path = self.write("transcript_full.jsonl", transcript(
            {"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "status": "DONE",
             "content": "y" * ((1 << 16) + 5)},
            response(1, content="z" * (1 << 16))))
        self.run_hook("PostInvocation", data=encoded(invocation(1, path)), config=self.configured())

        span = self.spans()[0][1]
        self.assertEqual(attribute(span, "langfuse.observation.metadata.contentTruncated"), "true")
        self.assertEqual(len(json.loads(attribute(span, "langfuse.observation.input"))[0]["content"]),
                         1 << 16, "a field is cut to MAX_CONTENT, never dropped")
        self.assertEqual(len(json.loads(attribute(span, "langfuse.observation.output"))["content"]),
                         1 << 16, "a field within its own cap is kept whole")

    def test_a_span_captures_at_most_max_content_total(self):
        records = [{"step_index": index, "source": "USER_EXPLICIT", "type": "USER_INPUT",
                    "status": "DONE", "content": "m" * (1 << 16)} for index in range(5)]
        path = self.write("transcript_full.jsonl", transcript(*records, response(5)))
        self.run_hook("PostInvocation", data=encoded(invocation(5, path)), config=self.configured())

        span = self.spans()[0][1]
        self.assertEqual(attribute(span, "langfuse.observation.metadata.contentTruncated"), "true")
        input_value = json.loads(attribute(span, "langfuse.observation.input"))
        self.assertEqual(len(input_value), 4, "captured text stops at MAX_CONTENT_TOTAL")
        self.assertEqual(sum(len(message["content"]) for message in input_value), 1 << 18)

    def test_non_ascii_content_travels_as_utf8(self):
        path = self.write("transcript_full.jsonl", transcript(
            {"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "status": "DONE",
             "content": "hällö wörld ✓ 日本語"},
            response(1)))
        self.run_hook("PostInvocation", data=encoded(invocation(1, path)), config=self.configured())

        wire = b"".join(request["body"] for request in Stub.requests)
        self.assertIn("hällö wörld ✓ 日本語".encode("utf-8"), wire)


class Pricing(Export):
    """Config-declared list prices turn trusted usage into labeled cost (ADR-0007).

    The file is the pricing surface: the environment form carries no prices.
    A used component without a price means no estimate, never a guessed one.
    """

    def write_prices(self, prices):
        config_dir = self.cwd / "xdg" / "agy-langfuse"
        config_dir.mkdir(parents=True, exist_ok=True)
        path = config_dir / "config.json"
        document = {"host": self.url, "publicKey": "pk-lf-test", "secretKey": "sk-lf-test"}
        if prices is not None:
            document["prices"] = prices
        path.write_text(json.dumps(document))
        path.chmod(0o600)

    def run_generation(self, prices=None, env_config=False, **change):
        path = self.write("transcript_full.jsonl", transcript(response(1, **change)))
        if prices is not None:
            self.write_prices(prices)
        self.run_hook("PostInvocation", data=encoded(invocation(1, path)),
                      config=self.configured() if env_config else {})

    def test_a_priced_generation_carries_its_cost_and_the_source_label(self):
        self.run_generation({"record-model": {"input": 2.0, "output": 8.0}})

        span = self.spans()[0][1]
        self.assertEqual(json.loads(attribute(span, "langfuse.observation.cost_details")),
                         {"input": 0.0191, "output": 0.000768, "total": 0.019868},
                         "9550 input and 96 output tokens at 2.0 and 8.0 USD per million")
        self.assertEqual(attribute(span, "langfuse.observation.metadata.pricingSource"), "config")

    def test_a_priced_cache_read_is_a_component_of_the_cost(self):
        self.run_generation({"record-model": {"input": 2.0, "output": 8.0, "cacheRead": 0.5}},
                            cache=7493)

        self.assertEqual(json.loads(attribute(self.spans()[0][1],
                                              "langfuse.observation.cost_details")),
                         {"input": 0.0191, "output": 0.000768, "cacheRead": 0.0037465,
                          "total": 0.0236145})

    def test_an_unpriced_cache_read_means_no_estimate(self):
        self.run_generation({"record-model": {"input": 2.0, "output": 8.0}}, cache=7493)

        span = self.spans()[0][1]
        self.assertIsNone(attribute(span, "langfuse.observation.cost_details"),
                          "cacheRead is used but unpriced: no estimate, not a wrong one")
        self.assertIsNone(attribute(span, "langfuse.observation.metadata.pricingSource"))
        self.assertEqual(attribute(span, "langfuse.observation.usage_details"),
                         '{"input":9550,"output":96,"cacheRead":7493}',
                         "the usage still travels")

    def test_an_unpriced_model_and_a_malformed_entry_mean_no_cost(self):
        self.run_generation({"other-model": {"input": 2.0, "output": 8.0}})
        self.assertIsNone(attribute(self.spans()[0][1], "langfuse.observation.cost_details"))

        self.run_generation({"record-model": "cheap"})
        self.run_generation({"record-model": {"input": 2.0, "output": "eight"}})
        self.run_generation({"record-model": {"input": -1.0, "output": 8.0}})
        for _, span in self.spans()[1:]:
            self.assertIsNone(attribute(span, "langfuse.observation.cost_details"),
                              "malformed entries are ignored fail-open")
        self.assertEqual([outcome["status"] for outcome in self.sent()], ["ok"] * 4)

    def test_the_environment_form_carries_no_prices(self):
        self.run_generation({"record-model": {"input": 2.0, "output": 8.0}}, env_config=True)

        span = self.spans()[0][1]
        self.assertIsNone(attribute(span, "langfuse.observation.cost_details"),
                          "the file is the pricing surface; env-configured sessions are unpriced")

    def test_unknown_usage_and_other_events_never_carry_cost(self):
        self.write_prices({"record-model": {"input": 2.0, "output": 8.0}})
        self.run_hook("PostInvocation",
                      data=encoded(invocation(1, self.cwd / "absent.jsonl")), config={})
        self.run_hook("PostToolUse",
                      data=encoded(payload("PostToolUse", stepIdx=4, error="",
                                           toolCall={"id": "c", "name": "read_file",
                                                     "args": "x"})), config={})
        self.run_hook("Stop", data=encoded(payload("Stop", executionNum=0,
                                                   terminationReason="NO_TOOL_CALL")), config={})

        for span in [span for _, span in self.spans()]:
            self.assertIsNone(attribute(span, "langfuse.observation.cost_details"))
            self.assertIsNone(attribute(span, "langfuse.observation.metadata.pricingSource"))
        self.assertEqual([attribute(span, "langfuse.observation.level")
                          for _, span in self.spans()], ["WARNING", None, None])


class ExportTls(HookCase):
    """The same hook over HTTPS: only a certificate the system trusts is accepted."""

    @classmethod
    def setUpClass(cls):
        openssl = shutil.which("openssl")
        if not openssl:
            raise unittest.SkipTest("openssl is needed to mint a test certificate")
        cls._dir = tempfile.TemporaryDirectory()
        cls.cert, key = Path(cls._dir.name, "cert.pem"), Path(cls._dir.name, "key.pem")
        subprocess.run([openssl, "req", "-x509", "-newkey", "rsa:2048", "-nodes",
                        "-keyout", str(key), "-out", str(cls.cert), "-subj", "/CN=localhost",
                        "-days", "1", "-addext", "subjectAltName=IP:127.0.0.1"],
                       check=True, capture_output=True, timeout=60)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(cls.cert, key)
        cls.server = start_stub(context)
        cls.url = "https://127.0.0.1:%d" % cls.server.server_address[1]

    @classmethod
    def tearDownClass(cls):
        stop_stub(cls.server)
        cls._dir.cleanup()

    def setUp(self):
        super().setUp()
        Stub.requests, Stub.script, Stub.pages = [], [], {}

    def configured(self, **extra):
        return {"LANGFUSE_PUBLIC_KEY": "pk-lf-test", "LANGFUSE_SECRET_KEY": "sk-lf-test",
                "LANGFUSE_BASE_URL": self.url, **extra}

    def test_https_export_trusts_only_a_certificate_the_system_trusts(self):
        self.run_hook("Stop", data=encoded(SAMPLES["Stop"]), config=self.configured())
        self.assertEqual(Stub.requests, [], "an untrusted certificate ends the handshake")
        self.assertEqual((self.sent()[0]["status"], self.sent()[0]["attempts"]), ("tls", 1))

        self.run_hook("Stop", data=encoded(SAMPLES["Stop"]),
                      config=self.configured(SSL_CERT_FILE=str(self.cert)))
        self.assertEqual(len(Stub.requests), 1, "a trusted certificate carries the export")
        self.assertEqual(self.sent()[1]["status"], "ok")


def load_hook_module():
    sys.dont_write_bytecode = True  # keep plugin/ free of __pycache__
    spec = importlib.util.spec_from_file_location("hook_under_test", HOOK)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@contextlib.contextmanager
def captured_fd(fd):
    """Redirect descriptor `fd` to a temporary file; yields a reader."""
    target = tempfile.TemporaryFile()
    saved = os.dup(fd)
    os.dup2(target.fileno(), fd)
    try:
        yield lambda: (target.seek(0), target.read())[1]
    finally:
        os.dup2(saved, fd)
        os.close(saved)
        target.close()


if __name__ == "__main__":
    unittest.main()
