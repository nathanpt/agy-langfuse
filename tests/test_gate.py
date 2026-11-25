"""Behavior tests for the readers in probes/live_gate.py.

The gate's checks are proven offline by its --selftest. These tests run
the code that talks to a Langfuse server — the read-only preflight and the
trace query — against the stub on 127.0.0.1 from test_hook.py, so that the
first live run does not spend model calls to find a bug there.
"""

import importlib.util
import json
import socket
import sys
import tempfile
import time
import unittest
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
        Stub.requests, Stub.pages = [], {}

    def test_preflight_reads_the_version_and_the_project_with_get_only(self):
        Stub.pages = {
            "/api/public/health": [(200, b'{"status":"OK","version":"4.72.0"}')],
            "/api/public/projects": [(200, encoded({"data": [{"id": "proj-1",
                                                              "name": "stub-project"}]}))],
        }
        self.assertEqual(GATE.preflight(HOOK, self.settings),
                         {"health": 200, "version": "4.72.0", "projects": 200,
                          "project": ["stub-project"]})
        self.assertEqual([(request["method"], request["path"]) for request in Stub.requests],
                         [("GET", "/api/public/health"), ("GET", "/api/public/projects")])

    def test_preflight_reports_a_refusal_without_its_text(self):
        Stub.pages = {"/api/public/health": [(401, b'{"error":"REFUSAL-SENTINEL"}')]}
        report = GATE.preflight(HOOK, self.settings)
        self.assertEqual(report, {"health": 401, "version": None})
        self.assertNotIn("REFUSAL-SENTINEL", json.dumps(report))

    def test_trace_query_is_bounded_and_polls_until_the_rows_are_visible(self):
        Stub.pages = {"/api/public/v2/observations": [(200, b'{"data":[]}'),
                                                      (200, encoded({"data": GATE.good_rows(),
                                                                     "meta": {}}))]}
        good = GATE.good_healthy(True)
        with mock.patch.object(time, "sleep"):
            lf = GATE.fetch_rows(HOOK, self.settings, good["lines"], since=time.time())

        self.assertEqual((lf["status"], len(lf["rows"]), lf["cid"]), (200, 7, GATE.CID))
        self.assertIsInstance(lf["visible_after_s"], float)
        query = parse_qs(urlsplit(Stub.requests[-1]["path"]).query)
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

        self.assertEqual((lf["status"], lf["rows"]), (403, []))
        self.assertNotIn("REFUSAL-SENTINEL", json.dumps(lf))
        failed = [item["name"] for item in GATE.healthy_checks({**good, "lf": lf})
                  if not item["ok"]]
        self.assertIn("lf.trace", failed)

    def test_an_unreachable_server_is_named_by_exception_class_only(self):
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        status, page = GATE.ask(HOOK, settings_for("http://127.0.0.1:%d" % port),
                                "/api/public/health")
        self.assertEqual((status, page), ("ConnectionRefusedError", None))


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
        path, settings = GATE.load_langfuse(self.path, HOOK)
        self.assertEqual(path, self.path)
        self.assertEqual((settings[0], settings[1], settings[4]),
                         ("https", "langfuse.example", ""))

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


if __name__ == "__main__":
    unittest.main()
