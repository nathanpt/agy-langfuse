"""Behavior tests for plugin/hook.py.

Each test runs the real file, or imports it for the one white-box case,
and checks what agy sees: exit code, stdout, stderr, and the plugin log.
"""

import contextlib
import importlib.util
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

HOOK = Path(__file__).resolve().parents[1] / "plugin" / "hook.py"
EVENTS = ("SessionStart", "PostInvocation", "PostToolUse", "Stop")
EMPTY_RESPONSE = (0, b"{}\n", b"")  # exit code, stdout, stderr
ISO_TS = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{6}Z$")
PATH_KEYS = ("cwd", "workspacePaths", "transcriptPath", "artifactDirectoryPath")


def payload(event, **extra):
    """A realistic agy hook payload for `event`, with path fields."""
    base = {"conversationId": "cid-1", "hookEventName": event, "modelName": "model-x",
            "lastUserInput": "hello", "cwd": "/home/user/secret-project",
            "workspacePaths": ["/home/user/secret-project"],
            "transcriptPath": "/home/user/secret-project/t.jsonl",
            "artifactDirectoryPath": "/home/user/secret-project/artifacts"}
    base.update(extra)
    return base


def encoded(body):
    return json.dumps(body).encode()


class HookCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.cwd = Path(self._tmp.name)

    def run_hook(self, *args, data=b"", cwd=None):
        proc = subprocess.run([str(HOOK), *args], cwd=cwd or self.cwd, input=data,
                              capture_output=True, timeout=10)
        self.assertEqual((proc.returncode, proc.stdout, proc.stderr), EMPTY_RESPONSE)
        return proc

    def lines(self, cwd=None):
        path = (cwd or self.cwd) / "hooklog.ndjson"
        return [json.loads(line) for line in path.read_text().splitlines()]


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
                self.assertEqual(set(line), {"hook", "ts", "payload"})
                self.assertRegex(line["ts"], ISO_TS)
                datetime.fromisoformat(line["ts"])  # must be a real instant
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
        self.assertTrue(all(set(line) == {"hook", "ts", "payload"} for line in lines))

    def test_closed_stdin_logs_null_payload_and_answers_empty_object(self):
        proc = subprocess.run(["/bin/sh", "-c", '"$1" "$2" <&-', "sh", str(HOOK), "Stop"],
                              cwd=self.cwd, capture_output=True, timeout=10)
        self.assertEqual((proc.returncode, proc.stdout, proc.stderr), EMPTY_RESPONSE)
        self.assertEqual(self.lines()[0]["payload"], None)

    def test_oversized_stdin_is_drained_and_logged_as_null_payload(self):
        big = encoded(payload("Stop", lastUserInput="x" * (3 << 20)))
        self.assertGreater(len(big), 1 << 20)
        proc = subprocess.Popen([str(HOOK), "Stop"], cwd=self.cwd, stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE)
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
                              cwd=self.cwd, input=encoded(payload("Stop")),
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
