"""The repository holds no Langfuse key and no endpoint, by execution.

Hard constraint 6 and `ARCHITECTURE.md` say where the endpoint and the keys
live: only in runtime configuration — the three LANGFUSE_* variables, else
the 0600 file — never in code, documentation, or fixtures. This sweep reads
every file of the working tree (feature-009) and holds it to that:

- a Langfuse key (`pk-lf-…` or `sk-lf-…`), and any value long enough to be
  one that is assigned to a key's configuration name, must be one of the
  test placeholders below;
- an http(s) URL must name a loopback stub, a reserved documentation name,
  or one of the documentation hosts below; Langfuse Cloud is not among them;
- the shipped plugin (`plugin/`) names no URL at all.

A finding is reported as file, line, and length, never the value itself: a
leak must not be repeated in test output.
"""

import json
import os
import re
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
NOT_REPO = {".git", "__pycache__"}
SHIPPED = "plugin"
LEAST_KEY = 16   # shorter than any key; identifiers and single letters are not keys
# Keys the tests configure the hook with. A new placeholder is added deliberately.
PLACEHOLDERS = {"pk-lf-test", "sk-lf-test", "pk-lf-file", "sk-lf-file", "pk-lf-env", "sk-lf-env",
                "pk-SECRET-SENTINEL", "sk-SECRET-SENTINEL"}
KEY = re.compile(r"[ps]k-lf-[0-9A-Za-z_-]+")
NAMED = re.compile(r"(?:publicKey|secretKey|LANGFUSE_PUBLIC_KEY|LANGFUSE_SECRET_KEY)"
                   r"['\"]?\s*[:=]\s*['\"]?([^\s'\"`,;)}\]]+)")
URL = re.compile(r"https?://([A-Za-z0-9._~:@%\-]+)")
LOOPBACK = {"127.0.0.1", "localhost", "::1"}
DOCUMENTATION = {"antigravity.google", "github.com", "langfuse.com", "www.w3.org",
                 "img.shields.io", "example.com", "example.net", "example.org"}
RESERVED = (".example", ".invalid", ".localhost", ".test")   # RFC 2606, RFC 6761: never a server


def hostname(token):
    """The host a URL token names, or None when it names none (a bare scheme, `...`)."""
    host = token.rpartition("@")[2].rstrip(":.")
    if host.startswith("["):                          # an IPv6 literal, with or without a port
        host = host[1:host.find("]")] if "]" in host else host[1:]
    elif ":" in host:
        host = host.rsplit(":", 1)[0]
    return host if any(char.isalnum() for char in host) else None


def allowed(host):
    name = host.lower()
    return name in LOOPBACK | DOCUMENTATION or name.endswith(RESERVED)


def findings(text, shipped):
    """Why one file breaks the rule: (line, rule, length) for each key or endpoint in it."""
    held = []
    for number, line in enumerate(text.splitlines(), start=1):
        for match in KEY.finditer(line):
            if match.group() not in PLACEHOLDERS:
                held.append((number, "key", len(match.group())))
        for match in NAMED.finditer(line):
            value = match.group(1)
            if (len(value) >= LEAST_KEY and value not in PLACEHOLDERS
                    and not KEY.fullmatch(value)):
                held.append((number, "named key", len(value)))
        for match in URL.finditer(line):
            host = hostname(match.group(1))
            if host is None:
                continue
            if shipped:
                held.append((number, "url in the shipped plugin", len(match.group())))
            elif not allowed(host):
                held.append((number, "endpoint", len(match.group())))
    return held


def files(root):
    """Every file of the working tree as (path, text); VCS internals and bytecode are not the repository."""
    for base, dirs, names in os.walk(root):
        dirs[:] = sorted(name for name in dirs if name not in NOT_REPO)
        for name in sorted(names):
            path = Path(base, name)
            if path.is_file():
                yield path, path.read_bytes().decode("utf-8", errors="replace")


def sweep(root):
    """(relative path, line, rule, length) for every key or endpoint under `root`."""
    found = []
    for path, text in files(root):
        relative = path.relative_to(root)
        found += [(str(relative),) + item for item in findings(text, relative.parts[0] == SHIPPED)]
    return found


class Repository(unittest.TestCase):
    def test_no_file_of_the_repository_holds_a_key_or_an_endpoint(self):
        read = keys = urls = 0
        for path, text in files(REPO):
            read += 1
            keys += len(KEY.findall(text)) + len(NAMED.findall(text))
            urls += sum(hostname(match.group(1)) is not None for match in URL.finditer(text))
        self.assertEqual(sweep(REPO), [], "keys or endpoints as (file, line, rule, length)")
        self.assertGreater(read, 40, "the sweep reads the tree, not its name")
        self.assertGreater(keys, 30, "the key rules are exercised by the tree")
        self.assertGreater(urls, 15, "the endpoint rule is exercised by the tree")

    def test_the_rules_report_a_key_and_an_endpoint_without_repeating_them(self):
        uuid = "11111111-2222-4333-8444-555555555555"
        public, secret = "pk-" + "lf-" + uuid, "sk-OTHER-" + "SENTINEL"
        endpoint = "ht" + "tps://" + "langfuse.self-hosted.dev"
        loopback, reserved = "ht" + "tp://127.0.0.1:3000", "ht" + "tps://pkg.example/x"
        text = "\n".join([
            json.dumps({"public" + "Key": public, "secret" + "Key": secret, "host": endpoint}),
            "ok: [redacted 12ch]",                            # a marker is not a key
            'pk = {"public' + 'Key": "short", "secret' + 'Key": 7}',
            "export LANG" + "FUSE_SECRET_KEY=" + secret,      # a shell, unquoted
            f"see {loopback} and {reserved}",
        ])
        expected = [(1, "key", 42), (1, "named key", len(secret)), (1, "endpoint", len(endpoint)),
                    (4, "named key", len(secret))]
        found = findings(text, shipped=False)
        self.assertEqual(found, expected, "each rule fires once, by line and length only")
        for value in (uuid, secret, "self-hosted"):
            self.assertNotIn(value, repr(found), "a finding never repeats the value")
        self.assertEqual(findings(text, shipped=True), expected[:2] + [
            (1, "url in the shipped plugin", len(endpoint)),
            (4, "named key", len(secret)),
            (5, "url in the shipped plugin", len(loopback)),
            (5, "url in the shipped plugin", len(reserved) - len("/x"))],
            "the shipped plugin names no URL, loopback or not")

    def test_a_planted_key_is_found_wherever_it_lands_but_not_in_vcs_internals_or_bytecode(self):
        key = "sk-" + "lf-" + "22222222-3333-4444-8555-666666666666"
        origin = "ht" + "tps://langfuse.example"
        document = json.dumps({"host": origin, "secret" + "Key": key})
        with tempfile.TemporaryDirectory() as held:
            root = Path(held)
            planted = {"docs/notes.md": "# fine\n\nconfig: " + document,
                       ".git/config": document,
                       "tests/__pycache__/x.cpython-314.pyc": document,
                       "plugin/extra.json": document}
            for name, text in planted.items():
                (root / name).parent.mkdir(parents=True, exist_ok=True)
                (root / name).write_text(text)
            self.assertEqual(sweep(root), [
                ("docs/notes.md", 3, "key", 42),
                ("plugin/extra.json", 1, "key", 42),
                ("plugin/extra.json", 1, "url in the shipped plugin", len(origin))])


if __name__ == "__main__":
    unittest.main()
