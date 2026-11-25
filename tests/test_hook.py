"""Behavior tests for plugin/hook.py.

Each test runs the real file, or imports it for the cases that need its
time knobs, and checks what agy sees: exit code, stdout, stderr, and the
plugin log. The export tests talk to a stub Langfuse on 127.0.0.1. Every
run uses a controlled environment, so a real config on the machine that
runs the tests can never be reached.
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
from unittest import mock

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
                   "langfuse.observation.model.name"}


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
        """No LANGFUSE_* variable and an empty config dir: nothing leaves this machine."""
        env = {"PATH": "/usr/bin:/bin", "XDG_CONFIG_HOME": str(self.cwd / "xdg")}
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
                self.assertEqual(set(line), LINE_KEYS)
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
        self.assertTrue(all(set(line) == LINE_KEYS for line in lines))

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

    def test_sent_span_never_contains_prompt_args_output_error_or_paths(self):
        bodies = {
            "SessionStart": payload("SessionStart", lastUserInput="PROMPT-SENTINEL one"),
            "PostInvocation": payload("PostInvocation", initialNumSteps=7,
                                      lastUserInput="PROMPT-SENTINEL two",
                                      transcriptPath="/home/user/PATH-SENTINEL/t.jsonl"),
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
        log = (self.cwd / "hooklog.ndjson").read_text()
        for text in wire, log:
            for secret in ("PROMPT-SENTINEL", "ARG-SENTINEL", "OUTPUT-SENTINEL", "ERROR-SENTINEL",
                           "PATH-SENTINEL", "/home/user", "FUTURE-SENTINEL"):
                self.assertNotIn(secret, text)
        for _, span in self.spans():
            self.assertTrue({item["key"] for item in span["attributes"]} <= SAFE_ATTRIBUTES,
                            "only identifiers and fixed names are exported")

    def write_config(self, host, mode=0o600):
        path = self.cwd / "xdg" / "agy-langfuse" / "config.json"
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
        started = time.monotonic()
        run_in_process(self, "Stop", encoded(SAMPLES["Stop"]),
                       self.configured(), ATTEMPT_SECONDS=0.2)
        outcome = self.lines()[0]["send"]
        self.assertEqual((outcome["status"], outcome["attempts"]), ("timeout", 2))
        self.assertLess(time.monotonic() - started, 3, "delivery is bounded by its budget")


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


def run_in_process(case, event, data, env, **knobs):
    """Run the imported hook's main() with `env`, `data` on stdin, and `knobs` applied."""
    hook = load_hook_module()
    for name, value in knobs.items():
        setattr(hook, name, value)
    cwd = os.getcwd()
    os.chdir(case.cwd)
    try:
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch.object(sys, "argv", ["hook.py", event]), \
                stdin_from(data), captured_fd(1) as out, captured_fd(2) as err:
            hook.main()
            stdout, stderr = out(), err()
    finally:
        os.chdir(cwd)
    case.assertEqual((stdout, stderr), (b"{}\n", b""))


def load_hook_module():
    sys.dont_write_bytecode = True  # keep plugin/ free of __pycache__
    spec = importlib.util.spec_from_file_location("hook_under_test", HOOK)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@contextlib.contextmanager
def stdin_from(data):
    """Feed `data` on descriptor 0."""
    source = tempfile.TemporaryFile()
    source.write(data)
    source.seek(0)
    saved = os.dup(0)
    os.dup2(source.fileno(), 0)
    try:
        yield
    finally:
        os.dup2(saved, 0)
        os.close(saved)
        source.close()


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
