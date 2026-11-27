"""The committed probe fixtures, judged by the sanitization their README declares.

`docs/references/probe-artifacts/README.md` states what a sanitized fixture holds:
content-bearing fields are markers, the local username is `<user>`, and everything
else is an identifier, an enum word, a timestamp, or a counter. These tests encode
that, so a fixture committed with raw text fails here rather than in the repository
(the feature-008 audit found one raw tool-error message in `events.ndjson`).
"""

import json
import re
import unittest
from pathlib import Path

ARTIFACTS = Path(__file__).resolve().parents[1] / "docs" / "references" / "probe-artifacts"
# The JSON fixtures. The `drive_tui*.py` scripts and the probe plugin are our own
# code, which the README keeps out of this rule.
FIXTURES = ("hooklog.ndjson", "race.log", "events.ndjson", "events-tool.ndjson",
            "events-multiturn.ndjson", "result-json.json", "sanitized-sample-small.jsonl",
            "sanitized-sample-large.jsonl", "sanitized-sample-resume.jsonl")
# Fields whose value is conversation content (the README's list): a marker, or
# empty where agy states that nothing went wrong.
CONTENT_KEYS = {"lastUserInput", "args", "error", "content", "thinking", "text_delta",
                "parameters", "output", "response", "message", "text"}
UUID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
BRAIN = (r"/home/<user>/\.gemini/antigravity-cli/brain/" + UUID
         + r"(/\.system_generated/logs/transcript_full\.jsonl)?")
HOOK = r"SessionStart|PreInvocation|PostInvocation|PreToolUse|PostToolUse|Stop"
TOOL = r"read_file|run_command"
PROBE = r"/tmp/agy-probe-(tui|headless)"
# What a field may hold when it is not content: its own allow-list, or the shapes
# every fixture shares (an enum word, a UUID, a timestamp).
BY_KEY = {
    "conversationId": UUID, "conversation_id": UUID, "cid": UUID, "id": r"call_\d+",
    "created_at": r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z", "ts": r"\d{4}-\d{2}-\d{2}T[\d:.]+Z",
    "iso": r"\d{2}:\d{2}:\d{2}",
    "hook": HOOK, "hookEventName": HOOK,
    "modelName": r"gemini-4-neon-high", "model": r"gemini-4-neon-high",
    "name": TOOL, "tool_name": TOOL,
    "tools": r"[a-z0-9_]+",              # agy's own tool inventory (wait_5_seconds …)
    "ev": r"[a-z][a-z0-9_]*",             # the race watcher's own labels
    "event": r"init|step_update|result",
    "step_type": r"user_input|agent_response|tool",
    "permission_mode": r"request-review",
    "action": r"command", "display_name": r"Bash", "truncated_fields": r"content",
    "cwd": PROBE + r"(/workspace)?", "workspacePaths": PROBE + r"(/workspace)?",
    "transcriptPath": BRAIN, "artifactDirectoryPath": BRAIN, "tpath": BRAIN, "path": BRAIN,
}
SHARED = (re.compile(r"[A-Z][A-Z_]+"),           # NO_TOOL_CALL, DONE, USER_INPUT, TOOL_ERROR …
          re.compile(UUID), re.compile(r"\d{4}-\d{2}-\d{2}T[\d:.]+Z"))
MARKER = re.compile(r"\[redacted( \d+ch)?\]")


def strings(node, key="$"):
    """Every string leaf of a document as (field key, value); a list keeps its own key."""
    if isinstance(node, dict):
        for name, value in node.items():
            yield from strings(value, name)
    elif isinstance(node, list):
        for value in node:
            yield from strings(value, key)
    elif isinstance(node, str):
        yield key, node


def problem(doc):
    """Why the strings of one fixture document are not sanitized: (field, length, reason).

    The length is reported, never the text: a leak must not be repeated in test output.
    """
    held = []
    for key, value in strings(doc):
        if MARKER.fullmatch(value) or value == "":
            continue
        if key in CONTENT_KEYS:
            held.append((key, len(value), "a content-bearing field holds text"))
        elif key in BY_KEY:
            if not re.fullmatch(BY_KEY[key], value):
                held.append((key, len(value), "not an allowed value for this field"))
        elif not any(shape.fullmatch(value) for shape in SHARED):
            held.append((key, len(value), "not an enum word, a UUID, or a timestamp"))
    return held


class Fixtures(unittest.TestCase):
    def load(self, name):
        text = (ARTIFACTS / name).read_text()
        if name.endswith(".json"):
            return [json.loads(text)]
        return [json.loads(line) for line in text.splitlines() if line.strip()]

    def test_every_string_leaf_of_every_committed_fixture_is_sanitized(self):
        checked = 0
        for name in FIXTURES:
            with self.subTest(fixture=name):
                docs = self.load(name)
                self.assertTrue(docs, "a fixture holds at least one document")
                checked += sum(1 for doc in docs for _ in strings(doc))
                bad = [(index,) + item for index, doc in enumerate(docs) for item in problem(doc)]
                self.assertEqual(bad, [], "unsanitized leaves as (document, field, length, reason)")
        self.assertGreater(checked, 300, "the sweep reads the fixtures, not their names")

    def test_the_check_rejects_raw_text_in_a_content_field_and_a_real_home_path(self):
        def doc(message, cwd):
            return {"init": {"cwd": cwd},
                    "step_update": {"tool_info": {"name": "run_command", "parameters": "[redacted]",
                                                  "error": {"type": "TOOL_ERROR", "message": message}}}}

        raw = doc("permission check failed for RAW-SENTINEL", "/home/RAW-SENTINEL/probe")
        self.assertEqual([(key, why) for key, _, why in problem(raw)],
                         [("cwd", "not an allowed value for this field"),
                          ("message", "a content-bearing field holds text")],
                         "raw error text and a path that names a user are both rejected")
        self.assertEqual(problem(doc("[redacted 40ch]", "/tmp/agy-probe-headless")), [],
                         "a marker and a probe's own scratch path are sanitized")
        self.assertTrue(problem(doc("[redacted", "/tmp/agy-probe-headless")),
                        "a truncated marker is not a marker")

    def test_an_unlisted_tool_or_model_is_reported_rather_than_waved_through(self):
        doc = {"payload": {"modelName": "RAW-SENTINEL", "toolCall": {"name": "RAW-SENTINEL"}}}
        self.assertEqual([key for key, _, _ in problem(doc)], ["modelName", "name"],
                         "a new identifier is added to the allow-list deliberately")


if __name__ == "__main__":
    unittest.main()
