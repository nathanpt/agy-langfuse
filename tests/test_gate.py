"""Behavior tests for the readers in probes/live_gate.py.

The gate's checks are proven offline by its --selftest. These tests run
the code that talks to a Langfuse server — the read-only preflight and the
trace query — against the stub on 127.0.0.1 from test_hook.py, and the code
that reads a session transcript, so that the first live run does not spend
model calls to find a bug there. Two tests run the real hook for a whole
session — one left to end on its own, one that ended with an error — and
let the gate's checks judge its log and its export; one runs the gate's
error injector itself. Two enter the real bwrap sandbox, each with the
configuration handed in one of the two ways the gate supports — a mounted
file, or agy's environment — so that a live run spends no model calls on
finding a defect there.
"""

import base64
import contextlib
import importlib.util
import io
import json
import shutil
import socket
import stat
import sys
import subprocess
import tempfile
import time
import unittest
import uuid
from pathlib import Path
from unittest import mock
from urllib.parse import parse_qs, urlsplit

import test_hook
from test_hook import CID_HEX, Stub, start_stub, stop_stub

REPO = Path(__file__).resolve().parents[1]
sys.dont_write_bytecode = True  # keep probes/ free of __pycache__


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


GATE = load("gate_under_test", REPO / "probes" / "live_gate.py")
HOOK = load("hook_under_test", REPO / "plugin" / "hook.py")


def encoded(body):
    return json.dumps(body).encode()


def settings_for(url):
    return HOOK.parse_config(url, "pk-lf-test", "sk-lf-test")[0]


REFUSED_V2 = (b'{"message":"The observations v2 API is only available in a Langfuse v4 '
              b'write mode. Learn more at: https://langfuse.com/docs/v4",'
              b'"error":"LangfuseNotFoundError"}')


class Readers(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = start_stub()
        cls.url = "http://127.0.0.1:%d" % cls.server.server_address[1]
        cls.settings = settings_for(cls.url)

    @classmethod
    def tearDownClass(cls):
        stop_stub(cls.server)

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        Stub.requests, Stub.pages = [], {}

    def test_preflight_reads_version_project_and_read_path_with_get_only(self):
        Stub.pages = {
            "/api/public/health": [(200, b'{"status":"OK","version":"4.72.0"}')],
            "/api/public/projects": [(200, encoded({"data": [{"id": "proj-1",
                                                              "name": "stub-project"}]}))],
            "/api/public/v2/observations": [(200, b'{"data":[]}')],
        }
        self.assertEqual(GATE.preflight(HOOK, self.settings),
                         {"health": 200, "version": "4.72.0", "projects": 200,
                          "project": ["stub-project"], "reads": "v2"})
        paths = [(request["method"], request["path"]) for request in Stub.requests]
        self.assertEqual(paths[:2], [("GET", "/api/public/health"),
                                     ("GET", "/api/public/projects")])
        self.assertEqual(len(paths), 3)
        self.assertTrue(paths[2][1].startswith("/api/public/v2/observations?"))

    def test_preflight_reports_the_legacy_read_path_where_v2_is_refused(self):
        Stub.pages = {
            "/api/public/health": [(200, b'{"status":"OK","version":"4.72.0"}')],
            "/api/public/projects": [(200, encoded({"data": [{"name": "stub-project"}]}))],
            "/api/public/v2/observations": [(404, REFUSED_V2)],
        }
        self.assertEqual(GATE.preflight(HOOK, self.settings)["reads"], "legacy")

    def test_preflight_reports_a_refusal_without_its_text(self):
        Stub.pages = {"/api/public/health": [(401, b'{"error":"REFUSAL-SENTINEL"}')]}
        report = GATE.preflight(HOOK, self.settings)
        self.assertEqual(report, {"health": 401, "version": None})
        self.assertNotIn("REFUSAL-SENTINEL", json.dumps(report))

    def test_trace_query_is_bounded_and_polls_until_the_rows_are_visible(self):
        Stub.pages = {"/api/public/v2/observations": [(200, b'{"data":[]}'),
                                                      (200, encoded({"data": GATE.good_rows(),
                                                                     "meta": {}}))],
                      "/api/public/v2/sessions": [(200, encoded(
                          {"id": GATE.CID, "traces": [{"id": CID_HEX}]}))]}
        good = GATE.good_healthy(True)
        with mock.patch.object(time, "sleep"):
            lf = GATE.fetch_rows(HOOK, self.settings, good["lines"], since=time.time())

        self.assertEqual((lf["status"], len(lf["rows"]), lf["cid"], lf["read"]),
                         (200, 14, GATE.CID, "v2"))
        self.assertIsInstance(lf["visible_after_s"], float)
        self.assertEqual((lf["session_read"], lf["session_traces"]), ("v2", [CID_HEX]))
        reads = [request["path"] for request in Stub.requests]
        self.assertEqual(reads[-1], "/api/public/v2/sessions/" + GATE.CID)
        query = parse_qs(urlsplit(reads[-2]).query)
        self.assertEqual((query["traceId"], query["fields"], query["limit"]),
                         ([CID_HEX], [GATE.LF_FIELDS], ["100"]))
        stamp = r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z"
        self.assertRegex(query["fromStartTime"][0], "^" + stamp + "$")
        self.assertRegex(query["toStartTime"][0], "^" + stamp + "$")
        self.assertTrue(all(request["method"] == "GET" for request in Stub.requests))
        self.assertTrue(all(item["ok"] for item in GATE.healthy_checks({**good, "lf": lf})),
                        "rows as the reader returns them satisfy the Langfuse checks")

    def test_trace_query_stops_at_a_refusal_and_the_checks_fail(self):
        Stub.pages = {"/api/public/v2/observations": [(403, b"REFUSAL-SENTINEL")]}
        good = GATE.good_healthy(True)
        with mock.patch.object(time, "sleep"):
            lf = GATE.fetch_rows(HOOK, self.settings, good["lines"], since=time.time())

        self.assertEqual((lf["status"], lf["rows"], lf["read"]), (403, [], "v2"))
        self.assertNotIn("REFUSAL-SENTINEL", json.dumps(lf))
        failed = [item["name"] for item in GATE.healthy_checks({**good, "lf": lf})
                  if not item["ok"]]
        self.assertIn("lf.trace", failed)

    def legacy_trace(self):
        """A legacy GET /api/public/traces/{id} body: session and name sit on the trace."""
        return {"id": CID_HEX, "name": GATE.ROOT_NAME, "sessionId": GATE.CID,
                "observations": [{key: value for key, value in row.items()
                                  if key not in ("sessionId", "traceName")}
                                 for row in GATE.good_rows()]}

    def test_trace_query_falls_back_to_the_legacy_read_where_there_is_no_v2(self):
        Stub.pages = {"/api/public/v2/observations": [(404, REFUSED_V2)],
                      "/api/public/traces/": [(200, encoded(self.legacy_trace()))],
                      "/api/public/v2/sessions": [(404, REFUSED_V2)],
                      "/api/public/sessions/": [(200, encoded(
                          {"id": GATE.CID, "traces": [{"id": CID_HEX}]}))]}
        good = GATE.good_healthy(True)
        with mock.patch.object(time, "sleep"):
            lf = GATE.fetch_rows(HOOK, self.settings, good["lines"], since=time.time())

        self.assertEqual((lf["status"], lf["read"], len(lf["rows"])), (200, "legacy", 14))
        self.assertEqual((lf["session_read"], lf["session_traces"]), ("legacy", [CID_HEX]))
        self.assertEqual([request["path"] for request in Stub.requests][1:],
                         ["/api/public/traces/" + CID_HEX, "/api/public/v2/sessions/" + GATE.CID,
                          "/api/public/sessions/" + GATE.CID])
        self.assertTrue(all(row["sessionId"] == GATE.CID and row["traceName"] == GATE.ROOT_NAME
                            for row in lf["rows"]))
        self.assertTrue(all(item["ok"] for item in GATE.healthy_checks({**good, "lf": lf})),
                        "legacy rows as the reader maps them satisfy the Langfuse checks")

    def test_a_second_trace_for_the_conversation_fails_only_the_one_trace_check(self):
        Stub.pages = {"/api/public/v2/observations": [(200, encoded({"data": GATE.good_rows()}))],
                      "/api/public/v2/sessions": [(200, encoded(
                          {"id": GATE.CID, "traces": [{"id": CID_HEX}, {"id": "0" * 32}]}))]}
        good = GATE.good_healthy(True)
        lf = GATE.fetch_rows(HOOK, self.settings, good["lines"], since=time.time())
        failed = [item["name"] for item in GATE.healthy_checks({**good, "lf": lf})
                  if not item["ok"]]
        self.assertEqual(failed, ["lf.one-trace"], "a second trace for the session is a defect")

    def test_a_config_value_repeated_by_the_backend_is_named_and_copied_nowhere(self):
        origin, secret = self.url, "sk-lf-test"
        trace = self.legacy_trace()   # the trace repeats a key, the session's list the origin
        trace["observations"][1]["metadata"]["note"] = secret
        Stub.pages = {"/api/public/v2/observations": [(404, REFUSED_V2)],
                      "/api/public/traces/": [(200, encoded(trace))],
                      "/api/public/v2/sessions": [(404, REFUSED_V2)],
                      "/api/public/sessions/": [(200, encoded(
                          {"id": GATE.CID, "traces": [{"id": CID_HEX, "metadata": {"on": origin}}]}))]}
        good = GATE.good_healthy(True)
        lf = GATE.fetch_rows(HOOK, self.settings, good["lines"], since=time.time())
        self.assertEqual(lf["leaked"], ["host", "secretKey"])
        self.assertEqual(GATE.rows_to_keep(lf), [], "nothing of a leaking document is written")
        report = GATE.scenario_report(GATE.healthy_checks({**good, "lf": lf}), good["lines"],
                                      good["replay"], lf, good["snapshots"], good["taps"])
        failed = [item for item in report["checks"] if not item["ok"]]
        self.assertEqual([item["name"] for item in failed], ["lf.no-secrets"])
        self.assertEqual(report["langfuse"]["rows"], [])
        printed = json.dumps([report, failed])
        self.assertNotIn(secret, printed)
        self.assertNotIn(origin, printed)

    def test_trace_query_fails_when_no_read_answers(self):
        Stub.pages = {"/api/public/v2/observations": [(404, REFUSED_V2)],
                      "/api/public/traces/": [(404, b'{"message":"NOT-FOUND-SENTINEL"}')]}
        good = GATE.good_healthy(True)
        lf = GATE.fetch_rows(HOOK, self.settings, good["lines"], since=time.time())

        self.assertEqual((lf["status"], lf["read"], lf["rows"]), (404, "legacy", []))
        self.assertNotIn("NOT-FOUND-SENTINEL", json.dumps(lf))

    def test_broken_copy_fails_before_it_logs_or_exports(self):
        broken = Path(self._tmp.name, "plugin-broken")
        GATE.broken_copy(REPO / "plugin", broken)
        env = {"PATH": "/usr/bin:/bin", "HOME": self._tmp.name,
               "XDG_CONFIG_HOME": str(Path(self._tmp.name, "xdg")),
               "LANGFUSE_PUBLIC_KEY": "pk-lf-test", "LANGFUSE_SECRET_KEY": "sk-lf-test",
               "LANGFUSE_BASE_URL": self.url}
        proc = subprocess.run([str(broken / "hook.py"), "Stop"], cwd=self._tmp.name, env=env,
                              input=test_hook.encoded(test_hook.payload("Stop")),
                              capture_output=True, timeout=10)
        self.assertEqual((proc.returncode, proc.stdout, proc.stderr), (0, b"{}\n", b""))
        self.assertEqual(Stub.requests, [], "a handler that fails before its work sends nothing")
        self.assertFalse(Path(self._tmp.name, "hooklog.ndjson").exists())

    def test_an_unreachable_server_is_named_by_exception_class_only(self):
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        status, page = GATE.ask(HOOK, settings_for("http://127.0.0.1:%d" % port),
                                "/api/public/health")
        self.assertEqual((status, page), ("ConnectionRefusedError", None))



HELD = {"leaked": [], "session_status": 200, "session_read": "stub",
        "session_traces": [CID_HEX]}   # what a read of the session holds: its one trace


def as_row(span):
    """One exported span as the legacy trace read shows it (Langfuse 4.72.0)."""
    attributes = {item["key"]: item["value"].get("stringValue") for item in span["attributes"]}
    usage = attributes.get("langfuse.observation.usage_details")
    prefix = "langfuse.observation.metadata."   # each becomes a first-level metadata key
    return {"id": span["spanId"], "traceId": span["traceId"],
            "parentObservationId": span.get("parentSpanId"), "name": span["name"],
            "type": attributes["langfuse.observation.type"].upper(),
            "sessionId": attributes["langfuse.session.id"],
            "traceName": attributes["langfuse.trace.name"],
            "model": attributes.get("langfuse.observation.model.name"),
            "level": attributes.get("langfuse.observation.level") or "DEFAULT",
            "usageDetails": json.loads(usage) if usage else {},
            "input": attributes.get("langfuse.observation.input"),
            "output": attributes.get("langfuse.observation.output"),
            "statusMessage": attributes.get("langfuse.observation.status_message"),
            "metadata": {key[len(prefix):]: int(value) if value.isdigit() else value
                         for key, value in attributes.items() if key.startswith(prefix)}}


def call_record(step, input, output, cache):
    """A transcript record of one model call, shaped as agy writes it."""
    return {"step_index": step, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE",
            "created_at": "2026-11-24T23:36:15Z", "model": "record-model",
            "input_tokens": input, "cache_read_tokens": cache, "output_tokens": output,
            "content": "CONTENT-SENTINEL"}


class Transcript(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.path = Path(self._tmp.name, "transcript_full.jsonl")

    def test_model_calls_holds_the_newest_model_record_of_each_step_with_its_counters(self):
        older = dict(call_record(3, 1, 1, 1), input_tokens="1")   # superseded by a later record
        lines = [call_record(1, 9550, 96, 0),
                 {"step_index": 2, "source": "MODEL", "type": "GENERIC", "status": "DONE",
                  "input_tokens": 7},
                 older, call_record(3, 11945, 258, 7493), call_record(5, 2334, 2073, 29459)]
        self.path.write_bytes(b"not json\n"
                              + b"".join(encoded(record) + b"\n" for record in lines)
                              + encoded(call_record(6, 1, 1, 1)))   # written without its newline
        self.assertEqual(GATE.model_calls(GATE.newest_records(self.path)), {
            1: {"input": 9550, "output": 96, "cacheRead": 0, "model": "record-model"},
            3: {"input": 11945, "output": 258, "cacheRead": 7493, "model": "record-model"},
            5: {"input": 2334, "output": 2073, "cacheRead": 29459, "model": "record-model"}})

    def test_model_calls_is_none_when_the_transcript_cannot_be_read(self):
        self.assertIsNone(GATE.newest_records(self.path))                 # absent
        self.assertIsNone(GATE.newest_records(Path(self._tmp.name)))     # a directory
        self.assertIsNone(GATE.model_calls(None))

    def test_step_kinds_holds_the_newest_record_of_each_step_and_no_content(self):
        tool = {"step_index": 2, "source": "MODEL", "type": "GENERIC", "status": "DONE",
                "content": "TOOL-OUTPUT-SENTINEL"}
        other = {"step_index": 3, "source": "MODEL", "type": "GENERIC", "status": "ERROR"}
        lines = [call_record(1, 9550, 96, 0), dict(tool, status="ERROR"), tool, other]
        self.path.write_bytes(b"".join(encoded(record) + b"\n" for record in lines)
                              + encoded(dict(other, step_index=4)))   # written without its newline
        kinds = GATE.step_kinds(GATE.newest_records(self.path))
        self.assertEqual(kinds, {
            1: {"source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE"},
            2: {"source": "MODEL", "type": "GENERIC", "status": "DONE"},   # the newest one
            3: {"source": "MODEL", "type": "GENERIC", "status": "ERROR"}})
        self.assertIsNone(GATE.step_kinds(None))


class Replies(unittest.TestCase):
    def test_each_reply_is_looked_up_from_its_own_turn_however_much_was_styled_before_it(self):
        style = b"\x1b[1m\x1b[22m" * 200   # more styling than text: raw offsets run ahead of the stripped text

        def turn(reply):
            return style + b"typed: the prompt\r\n  " + reply + b"\r\n"

        first, second, third = turn(b"alpha-one"), turn(b"probe-ok"), turn(b"probe-miss")
        buf = first + second + third
        marks = {GATE.REPLY_PLAIN: 0, GATE.REPLY_TOOL: len(first),
                 GATE.REPLY_FAIL: len(first) + len(second)}
        self.assertEqual(GATE.replies_seen(buf, marks), {"plain": True, "tool": True, "fail": True})

        unsaid = first + turn(b"nothing") + third
        self.assertEqual(GATE.replies_seen(unsaid, marks), {"plain": True, "tool": False, "fail": True},
                         "a reply that was never rendered is not seen, whatever the other turns said")
        self.assertEqual(GATE.replies_seen(first + second, {GATE.REPLY_TOOL: len(first)}),
                         {"plain": False, "tool": True, "fail": False},
                         "the broken session sends only the turn with a tool call")

    def test_a_reply_agy_completes_only_in_a_later_repaint_is_still_its_turn_s_reply(self):
        shown = b"\x1b[3A\x1b[K\n  probe-\x1b[K\r\n"   # streamed by agy 1.5.16, then erased
        asked = {GATE.REPLY_PLAIN: 0, GATE.REPLY_TOOL: len(b"alpha-one\r\n"),
                 GATE.REPLY_FAIL: len(b"alpha-one\r\n" + shown)}
        buf = b"alpha-one\r\n" + shown + b"probe-miss\r\n"
        self.assertEqual(GATE.replies_seen(buf, asked)["tool"], False,
                         "the erased half alone is not the reply")
        repaint = (b"\x1b[2J\x1b[HExplored 1 file (probe-target.txt)\r\n\x1b[1m  probe-ok\x1b[m\r\n")
        self.assertEqual(GATE.replies_seen(buf + repaint, asked),
                         {"plain": True, "tool": True, "fail": True},
                         "a full repaint in the following turn completes the reply")
        early = b"probe-ok\r\n" + buf   # the file's word on screen before the turn was asked
        marks = {key: value + len(b"probe-ok\r\n") for key, value in asked.items()}
        self.assertEqual(GATE.replies_seen(early, marks)["tool"], False,
                         "a word rendered before its turn was asked is not its reply")


class HookEvidence(unittest.TestCase):
    """The real hook's log and export, judged by the gate's own checks."""

    @classmethod
    def setUpClass(cls):
        cls.server = start_stub()
        cls.url = "http://127.0.0.1:%d" % cls.server.server_address[1]

    @classmethod
    def tearDownClass(cls):
        stop_stub(cls.server)

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        Stub.requests = []
        self.root = Path(self._tmp.name)
        self.runs = self.root / "runs"   # where the session's hooks log
        self.runs.mkdir()

    def env(self):
        """Built from scratch: the stub is the only endpoint these hooks can reach."""
        return {"PATH": "/usr/bin:/bin", "HOME": str(self.root),
                "XDG_CONFIG_HOME": str(self.root / "xdg"),
                "LANGFUSE_PUBLIC_KEY": "pk-lf-test", "LANGFUSE_SECRET_KEY": "sk-lf-test",
                "LANGFUSE_BASE_URL": self.url}

    def test_gate_accepts_the_log_and_export_of_a_session_and_its_replays(self):
        def tool_record(step, status):
            return {"step_index": step, "source": "MODEL", "type": "GENERIC", "status": status,
                    "content": "TOOL-OUTPUT-SENTINEL"}

        transcript = self.root / "transcript_full.jsonl"
        transcript.write_bytes(b"".join(encoded(record) + b"\n" for record in (
            {"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "status": "DONE",
             "content": "PROMPT-SENTINEL"},
            call_record(1, 9550, 96, 0), call_record(3, 11945, 258, 7493),
            tool_record(4, "DONE"), call_record(5, 2334, 2073, 29459), call_record(7, 2300, 60, 30110),
            tool_record(8, "ERROR"), call_record(9, 2400, 8, 30900))))
        where = str(transcript)
        stop = {"executionNum": 0, "terminationReason": "NO_TOOL_CALL", "error": "",
                "fullyIdle": True, "continuationActive": False}
        session = [
            test_hook.payload("SessionStart"),
            test_hook.payload("PostInvocation", invocationNum=0, initialNumSteps=1,
                              transcriptPath=where),
            test_hook.payload("Stop", **stop),
            test_hook.payload("PostToolUse", stepIdx=4, error="", transcriptPath=where,
                              toolCall={"id": "call_1", "name": "read_file",
                                        "args": {"TargetFile": "x"}}),
            test_hook.payload("PostInvocation", invocationNum=0, initialNumSteps=3,
                              transcriptPath=where),
            test_hook.payload("PostInvocation", invocationNum=1, initialNumSteps=5,
                              transcriptPath=where),
            test_hook.payload("Stop", **stop),
            test_hook.payload("PostToolUse", stepIdx=8, error="ERROR-SENTINEL: not found",
                              transcriptPath=where,
                              toolCall={"id": "call_2", "name": "read_file",
                                        "args": {"TargetFile": "ARG-SENTINEL"}}),
            test_hook.payload("PostInvocation", invocationNum=0, initialNumSteps=7,
                              transcriptPath=where),
            test_hook.payload("PostInvocation", invocationNum=1, initialNumSteps=9,
                              transcriptPath=where),
            test_hook.payload("Stop", **stop),
        ]
        procs = [subprocess.run([str(test_hook.HOOK), body["hookEventName"]], cwd=self.runs,
                                env=self.env(), input=encoded(body), capture_output=True, timeout=10)
                 for body in session]
        raw = (self.runs / GATE.LOG_NAME).read_bytes()
        box = GATE.Sandbox(self.root / "box")
        box.installed = test_hook.HOOK.parent
        replay = GATE.replay_untrusted(box, test_hook.CID, "model-x", sandbox=[sys.executable],
                                       env=self.env())

        spans = [json.loads(request["body"])["resourceSpans"][0]["scopeSpans"][0]["spans"][0]
                 for request in Stub.requests]
        hooks = [body["hookEventName"] for body in session]
        evidence = {
            "lines": [json.loads(line) for line in raw.split(b"\n")[:-1]], "raw": raw,
            "taps": [{"event": body["hookEventName"], "rc": proc.returncode, "ms": 120,
                      "stdout": proc.stdout, "stderr": proc.stderr}
                     for body, proc in zip(session, procs)],
            "snapshots": [[], hooks[:3], hooks[:7], hooks],
            "exit": 0, "replies": {"plain": True, "tool": True, "fail": True},
            "calls": GATE.model_calls(GATE.newest_records(transcript)),
            "kinds": GATE.step_kinds(GATE.newest_records(transcript)), "replay": replay,
            "lf": {"cid": test_hook.CID, "rows": [as_row(span) for span in spans], "status": 200,
                   "read": "stub", "visible_after_s": 0.0, **HELD},
        }
        self.assertEqual(len(spans), len(session) + len(GATE.UNTRUSTED))
        failed = [(item["name"], item["detail"]) for item in GATE.healthy_checks(evidence)
                  if not item["ok"]]
        self.assertEqual(failed, [], "the gate must accept what the hook really produced")

    def test_gate_accepts_what_the_hook_logs_and_sends_for_a_turn_ended_with_an_error(self):
        # As agy 1.5.16 states a turn that a hook ended: no error to the Stop hooks.
        session = [test_hook.payload("SessionStart"),
                   test_hook.payload("Stop", executionNum=0, terminationReason=GATE.INJECT_REASON,
                                     error="", fullyIdle=True, continuationActive=False)]
        procs = [subprocess.run([str(test_hook.HOOK), body["hookEventName"]], cwd=self.runs,
                                env=self.env(), input=encoded(body), capture_output=True, timeout=10)
                 for body in session]
        raw = (self.runs / GATE.LOG_NAME).read_bytes()
        box = GATE.Sandbox(self.root / "box")
        box.installed = test_hook.HOOK.parent
        replay = GATE.replay_error(box, test_hook.CID, "model-x", sandbox=[sys.executable],
                                   env=self.env())   # an ending agy states as an error
        spans = [json.loads(request["body"])["resourceSpans"][0]["scopeSpans"][0]["spans"][0]
                 for request in Stub.requests]
        evidence = {
            "lines": [json.loads(line) for line in raw.split(b"\n")[:-1]], "raw": raw,
            "taps": [{"event": body["hookEventName"], "rc": proc.returncode, "ms": 120,
                      "stdout": proc.stdout, "stderr": proc.stderr}
                     for body, proc in zip(session, procs)],
            "exit": 0,
            "stated": {"terminationReason": GATE.INJECT_REASON, "executionNum": 0, "error": ""},
            "replay": replay,
            "lf": {"cid": test_hook.CID, "rows": [as_row(span) for span in spans], "status": 200,
                   "read": "stub", "visible_after_s": 0.0, **HELD},
        }
        self.assertEqual(len(spans), len(session) + 1)
        failed = [(item["name"], item["detail"]) for item in GATE.error_checks(evidence)
                  if not item["ok"]]
        self.assertEqual(failed, [], "the gate must accept what the hook really produced")
        hook_ended, errored = evidence["lf"]["rows"][1:]
        self.assertEqual((hook_ended["level"], hook_ended["statusMessage"],
                          hook_ended["metadata"]["terminationReason"]),
                         ("DEFAULT", None, GATE.INJECT_REASON),
                         "a turn a hook ended is recorded as agy states it, unflagged")
        self.assertEqual((errored["level"], errored["statusMessage"]), ("ERROR", GATE.REPLAY_TEXT),
                         "the replayed error text is content now: the hook exports it")
        self.assertEqual((errored["metadata"]["terminationReason"], errored["metadata"]["executionNum"]),
                         (GATE.REPLAY_REASON, GATE.REPLAY_NUMBER))
        for text in (raw, replay["raw"]):
            self.assertNotIn(GATE.REPLAY_TEXT.encode(), text,
                             "the log keeps its metadata-only view")
        self.assertIn(GATE.REPLAY_TEXT.encode(),
                      b"".join(request["body"] for request in Stub.requests))

    def test_a_resumed_conversation_joins_its_first_session_and_adds_only_its_new_units(self):
        # Two launches on one conversation, as the gate's resume scenario drives them: a
        # first turn that calls a tool, then --conversation <id> with another tool turn
        # whose step indices continue the transcript. The gate must accept what the hook sends.
        def tool_record(step, status):
            return {"step_index": step, "source": "MODEL", "type": "GENERIC", "status": status,
                    "content": "TOOL-OUTPUT-SENTINEL"}

        user = {"source": "USER_EXPLICIT", "type": "USER_INPUT", "status": "DONE",
                "content": "PROMPT-SENTINEL"}
        system = {"step_index": 5, "source": "SYSTEM", "type": "SYSTEM_MESSAGE", "status": "DONE",
                  "content": "SYSTEM-SENTINEL"}   # what agy puts under a resumed turn's first invocation
        transcript = self.root / "transcript_full.jsonl"
        transcript.write_bytes(b"".join(encoded(record) + b"\n" for record in (
            dict(user, step_index=0), call_record(1, 9550, 96, 0), tool_record(2, "DONE"),
            call_record(3, 11945, 258, 7493), dict(user, step_index=4), system,
            call_record(6, 2334, 2073, 29459), tool_record(7, "DONE"), call_record(8, 2300, 60, 30110))))
        where = str(transcript)
        stop = {"executionNum": 0, "terminationReason": "NO_TOOL_CALL", "error": "",
                "fullyIdle": True, "continuationActive": False}
        first = [
            test_hook.payload("SessionStart"),
            test_hook.payload("PostToolUse", stepIdx=2, error="", transcriptPath=where,
                              toolCall={"id": "call_1", "name": "read_file",
                                        "args": {"TargetFile": "x"}}),
            test_hook.payload("PostInvocation", invocationNum=0, initialNumSteps=1,
                              transcriptPath=where),
            test_hook.payload("PostInvocation", invocationNum=1, initialNumSteps=3,
                              transcriptPath=where),
            test_hook.payload("Stop", **stop),
        ]
        resumed = [
            test_hook.payload("PostToolUse", stepIdx=7, error="", transcriptPath=where,
                              toolCall={"id": "call_2", "name": "read_file",
                                        "args": {"TargetFile": "x"}}),
            test_hook.payload("PostInvocation", invocationNum=0, initialNumSteps=5,
                              transcriptPath=where),
            test_hook.payload("PostInvocation", invocationNum=1, initialNumSteps=8,
                              transcriptPath=where),
            test_hook.payload("Stop", **stop),
        ]
        session = first + resumed
        procs = [subprocess.run([str(test_hook.HOOK), body["hookEventName"]], cwd=self.runs,
                                env=self.env(), input=encoded(body), capture_output=True, timeout=10)
                 for body in session]
        raw = (self.runs / GATE.LOG_NAME).read_bytes()
        lines = [json.loads(line) for line in raw.split(b"\n")[:-1]]
        box = GATE.Sandbox(self.root / "box")
        box.installed = test_hook.HOOK.parent
        replay = GATE.replay_untrusted(box, GATE.FRESH, "model-x", sandbox=[sys.executable],
                                       env=self.env())   # a conversation that began untraced
        spans = [json.loads(request["body"])["resourceSpans"][0]["scopeSpans"][0]["spans"][0]
                 for request in Stub.requests]
        hooks = [body["hookEventName"] for body in session]
        read = {"status": 200, "read": "stub", "visible_after_s": 0.0, **HELD}
        evidence = {
            "lines": lines, "raw": raw,
            "taps": [{"event": body["hookEventName"], "rc": proc.returncode, "ms": 120,
                      "stdout": proc.stdout, "stderr": proc.stderr}
                     for body, proc in zip(session, procs)],
            "snapshots": [[], hooks[:5], hooks[:5], hooks],
            "exits": [0, 0], "replies": {"tool": True, "resume": True}, "first": lines[:5],
            "resumed": test_hook.CID,
            "calls": GATE.model_calls(GATE.newest_records(transcript)),
            "kinds": GATE.step_kinds(GATE.newest_records(transcript)),
            "replay": replay,
            "before": {"cid": test_hook.CID, "rows": [as_row(span) for span in spans[:5]], **read},
            "lf": {"cid": test_hook.CID, "rows": [as_row(span) for span in spans[:9]], **read},
            "rootless": {"cid": GATE.FRESH, "rows": [as_row(span) for span in spans[9:]], **read,
                         "session_traces": [uuid.UUID(GATE.FRESH).hex]},
        }
        self.assertEqual(len(spans), len(session) + len(GATE.UNTRUSTED))
        failed = [(item["name"], item["detail"]) for item in GATE.resume_checks(evidence)
                  if not item["ok"]]
        self.assertEqual(failed, [], "the gate must accept what the hook really produced")

        opened, replayed = spans[:9], spans[9:]
        root = opened[0]["spanId"]
        self.assertEqual(root, GATE.root_id(test_hook.CID))
        self.assertEqual({span["traceId"] for span in opened}, {CID_HEX},
                         "the resumed launch exports into the trace of the first")
        self.assertTrue(all(span["parentSpanId"] == root for span in opened[1:]),
                        "every unit of both launches names the conversation's one root")
        self.assertEqual([span["spanId"] for span in opened[5:8]],
                         [GATE.tool_id(test_hook.CID, "call_2"), GATE.generation_id(test_hook.CID, 5),
                          GATE.generation_id(test_hook.CID, 8)],
                         "the resumed turn's units are keyed by its own call id and continued steps")
        again = as_row(opened[6])["usageDetails"]
        self.assertEqual((again["input"], again["output"], again["cacheRead"]), (2334, 2073, 29459),
                         "the resumed turn's first call reads the record after the system step")
        self.assertEqual(len({span["spanId"] for span in opened}), len(opened),
                         "no unit of the first launch is keyed again by the resumed one")
        self.assertTrue(all(span["parentSpanId"] == GATE.root_id(GATE.FRESH) for span in replayed),
                        "a conversation that began untraced still names the root it never had")
        self.assertNotIn(GATE.root_id(GATE.FRESH), {span["spanId"] for span in spans},
                         "no root was exported for it")


class Injector(unittest.TestCase):
    """The gate's own error injector: it answers as documented, and keeps only what agy stated."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.tap = self.root / "tap"
        self.tap.mkdir()
        GATE.write_injector(self.root / "injector", self.tap)
        self.inject = self.root / "injector" / "inject.py"

    def run_injector(self, event, data):
        return subprocess.run([str(self.inject), event], cwd=self.root, input=data,
                              capture_output=True, timeout=10, env={"PATH": "/usr/bin:/bin"})

    def test_post_invocation_answer_ends_the_turn_with_an_injected_error_message(self):
        for data in (encoded({"hookEventName": "PostInvocation", "invocationNum": 0}),
                     b"", b"{not json"):
            with self.subTest(data=data):
                proc = self.run_injector("PostInvocation", data)
                self.assertEqual((proc.returncode, proc.stderr), (0, b""))
                self.assertEqual(json.loads(proc.stdout), {
                    "injectSteps": [{"errorMessage": {"userMessage": GATE.INJECT_TEXT}}],
                    "terminationBehavior": "terminate"})

    def test_stop_keeps_what_agy_stated_for_the_gate_and_nothing_else(self):
        self.assertIsNone(GATE.read_stated(self.tap / GATE.STATED_NAME))   # nothing kept yet
        proc = self.run_injector("Stop", encoded({
            "terminationReason": GATE.INJECT_REASON, "executionNum": 0,
            "error": "ERROR-SENTINEL: " + GATE.INJECT_TEXT, "lastUserInput": "PROMPT-SENTINEL",
            "toolCall": {"args": "ARG-SENTINEL"}}))
        self.assertEqual((proc.returncode, proc.stdout, proc.stderr), (0, b"", b""))
        kept = self.tap / GATE.STATED_NAME
        self.assertEqual(stat.S_IMODE(kept.stat().st_mode), 0o600, "agy's error text is private")
        self.assertEqual(GATE.read_stated(kept), {
            "terminationReason": GATE.INJECT_REASON, "executionNum": 0,
            "error": "ERROR-SENTINEL: " + GATE.INJECT_TEXT})


class Config(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.path = Path(self._tmp.name, "config.json")

    def write(self, text, mode=0o600):
        self.path.write_text(text)
        self.path.chmod(mode)

    def test_a_private_well_formed_file_gives_the_endpoint(self):
        self.write('{"host":"https://langfuse.example",'
                   '"publicKey":"pk-SECRET-SENTINEL","secretKey":"sk-SECRET-SENTINEL"}')
        path, settings, prices = GATE.load_langfuse(self.path, HOOK)
        self.assertEqual(path, self.path)
        self.assertEqual((settings[0], settings[1], settings[4]),
                         ("https", "langfuse.example", ""))
        self.assertEqual(prices, {}, "a file without prices declares none")

    def test_a_file_readable_by_others_is_refused_without_echoing_it(self):
        self.write('{"host":"https://langfuse.example","publicKey":"pk-SECRET-SENTINEL",'
                   '"secretKey":"sk-SECRET-SENTINEL"}', mode=0o644)
        with self.assertRaises(GATE.GateError) as caught:
            GATE.load_langfuse(self.path, HOOK)
        self.assertIn("mode 0600", str(caught.exception))
        self.assertNotIn("SECRET-SENTINEL", str(caught.exception))

    def test_a_malformed_file_is_refused_without_echoing_it(self):
        cases = ('{"host":"BAD-SENTINEL","publicKey":"pk","secretKey":"sk"}',  # no scheme
                 '{"publicKey":"pk","secretKey":"sk"}',                        # no host
                 '{"host":"https://langfuse.example","publicKey":7,'           # not a string
                 '"secretKey":"sk-SECRET-SENTINEL"}',
                 'not json')                                                  # not a document
        for text in cases:
            with self.subTest(text=text):
                self.write(text)
                with self.assertRaises(GATE.GateError) as caught:
                    GATE.load_langfuse(self.path, HOOK)
                self.assertNotIn("SENTINEL", str(caught.exception))

    def test_environment_mode_is_refused_without_a_config_file(self):
        with mock.patch.object(GATE.shutil, "which", return_value=None):   # no agy could start
            with self.assertRaises(SystemExit) as caught, contextlib.redirect_stderr(io.StringIO()):
                GATE.main(["--langfuse-env", "--accept-onboarding"])
        self.assertEqual(caught.exception.code, 2, "nothing runs without the file")


class SandboxConfig(unittest.TestCase):
    """The two ways a configuration enters the sandbox, each entered for real."""

    @classmethod
    def setUpClass(cls):
        if not shutil.which("bwrap"):
            raise unittest.SkipTest("bwrap is needed to enter the sandbox")
        cls.server = start_stub()
        cls.url = "http://127.0.0.1:%d" % cls.server.server_address[1]
        cls.names = ["/usr/bin/python3", "-c", "import json, os; print(json.dumps(sorted(os.environ)))"]

    @classmethod
    def tearDownClass(cls):
        stop_stub(cls.server)

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        Stub.requests = []
        self.root = Path(self._tmp.name)
        held = self.root / "config.json"
        held.write_text(json.dumps({"host": self.url, "publicKey": "pk-lf-file",
                                    "secretKey": "sk-lf-file"}))
        held.chmod(0o600)
        self.langfuse = GATE.load_langfuse(held, HOOK)
        self.hook = [str(test_hook.HOOK), "Stop"]

    def entered(self, box, command, data=None):
        """Run `command` inside the sandbox. agy's credential mounts are not this test's subject."""
        with mock.patch.object(GATE, "auth_mounts", return_value=[]):
            inside = box.bwrap(tap=False, live=True, cwd=box.root)
        proc = subprocess.run(inside + command, cwd=box.root, input=data, capture_output=True,
                              timeout=60)
        self.assertEqual((proc.returncode, proc.stderr), (0, b""), "the sandbox ran the command")
        return proc

    def test_file_mode_mounts_the_config_where_the_hook_reads_it_and_sets_no_variable(self):
        box = GATE.Sandbox(self.root / "box", self.langfuse)
        box.build()
        self.entered(box, self.hook, test_hook.encoded(test_hook.payload("Stop")))
        self.assertEqual(GATE.read_log(box.root / GATE.LOG_NAME)[1][-1]["send"]["status"], "ok")
        self.assertEqual([name for name in json.loads(self.entered(box, self.names).stdout)
                          if name.startswith("LANGFUSE")], [], "no variable is set")
        self.assertEqual(GATE.Sandbox(self.root / "plain").launch("agy"), ["agy"])

    def test_environment_mode_hands_the_keys_to_a_started_process_and_leaves_the_hook_no_file(self):
        box = GATE.Sandbox(self.root / "box", self.langfuse, via_env=True)
        box.build()
        plain = json.loads(self.entered(box, self.names).stdout)
        started = json.loads(self.entered(box, box.launch(*self.names)).stdout)
        self.assertEqual([name for name in started if name not in plain],
                         ["LANGFUSE_BASE_URL", "LANGFUSE_PUBLIC_KEY", "LANGFUSE_SECRET_KEY"],
                         "a started process gains exactly the three variables")
        self.assertFalse(box.config.parent.exists(), "no file is mounted where the hook reads")

        data = test_hook.encoded(test_hook.payload("Stop"))
        self.entered(box, self.hook, data)   # started as agy starts a hook without the variables
        self.assertEqual(GATE.read_log(box.root / GATE.LOG_NAME)[1][-1]["send"], GATE.UNSENT)
        self.entered(box, box.launch(*self.hook), data)   # with the environment agy is given
        self.assertEqual(GATE.read_log(box.root / GATE.LOG_NAME)[1][-1]["send"]["status"], "ok")
        token = base64.b64encode(b"pk-lf-file:sk-lf-file").decode()
        self.assertEqual([request["headers"].get("Authorization") for request in Stub.requests],
                         ["Basic " + token])


if __name__ == "__main__":
    unittest.main()
