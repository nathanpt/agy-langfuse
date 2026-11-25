#!/usr/bin/env python3
"""Live gate for the agy-langfuse hook contract.

Runs agy 1.5.16 in a throwaway bwrap sandbox with the plugin installed,
drives the TUI over a pty, and checks what unit tests cannot see: hooks
dispatched by the real CLI, the metadata-only plugin log, each hook's
stdout and exit code (recorded by an interpreter tap), and fail-open
behavior when the handler is broken.

The gate reads the repository and writes only under a scratch directory
in /tmp. The live agy profile is never modified: HOME points into the
sandbox and the two auth files are read-only mounts.

  --selftest                 offline: prove the checks reject bad evidence
  --accept-onboarding        required for live runs; walks agy's first-run
                             screens in the sandbox, data collection off
  --scenario healthy|broken  default: both
  --keep                     keep the scratch tree after the run
  --human                    one line per check, next to the JSON
"""

import argparse
import difflib
import fcntl
import json
import os
import pty
import re
import select
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import termios
import time
from collections import Counter
from copy import deepcopy
from datetime import datetime
from pathlib import Path

AGY_VERSION = "1.5.16"
PLUGIN_NAME = "agy-langfuse"
BUNDLE = ("hook.py", "hooks.json", "plugin.json")
EVENTS = ("SessionStart", "PostInvocation", "PostToolUse", "Stop")
LOG_NAME = "hooklog.ndjson"
LINE_KEYS = {"hook", "ts", "payload"}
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

TURN_PLAIN = ('Reply with exactly the word "alpha", a hyphen, and the word "one", '
              "with no spaces. Do not use any tools.")
REPLY_PLAIN = b"alpha-one"
TURN_TOOL = ("Use read_file to read probe-target.txt in the current directory, then "
             "reply with its single word. Do not use run_command or write any files.")
REPLY_TOOL = b"probe-ok"
# Prompt, reply, and file-content words: none may appear in the plugin log.
SENTINELS = (b"alpha-one", b"probe-ok", b"probe-target", b"Reply with exactly", b"Do not use")
INJECT = 'raise RuntimeError("intentionally broken handler")'
INJECT_AFTER = "def project(event, payload):\n"
CLOSED_STDOUT_EVENT = "PostToolUse"  # broken scenario: the response channel disappears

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
d=@TAP@; id=$$; ev=${2:-unknown}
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
printf '%s\\n' "$rc" >"$d/$id.rc"
exit "$rc"
"""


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
        out, err = stem.with_suffix(".out"), stem.with_suffix(".err")
        taps.append({
            "event": stem.with_suffix(".ev").read_text().strip(),
            "rc": int(rc_path.read_text().strip()),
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


# ---- checks (pure, so --selftest can prove they fail) --------------------

def healthy_checks(ev):
    lines, raw, taps = ev["lines"], ev["raw"], ev["taps"]
    named = [line for line in lines
             if type(line) is dict and type(line.get("payload")) is dict]
    counts = [Counter(names) for names in ev["snapshots"]]
    first, second = counts[1] - counts[0], counts[2] - counts[1]
    total = counts[2]
    tool_lines = [line for line in named if line["hook"] == "PostToolUse"
                  and type(line["payload"].get("toolCall")) is dict]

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

    leaks = [word.decode() for word in SENTINELS if word in raw]
    stamps = [parse_ts(line.get("ts")) for line in lines if type(line) is dict]
    ids = {line["payload"].get("conversationId") for line in named}

    def tap_events_bad(key, expected):
        return sorted(tap["event"] for tap in taps if tap[key] != expected)

    return [
        check("session.completed", ev["exit"] == 0 and all(ev["replies"].values()),
              f"exit={ev['exit']} replies={ev['replies']}"),
        check("log.shape", bool(lines) and all(
            type(line) is dict and set(line) == LINE_KEYS and line["hook"] in EVENTS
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
        check("dispatch.session-start", total["SessionStart"] == 1,
              f"count={total['SessionStart']}"),
        check("dispatch.turn-1", first["Stop"] == 1 and first["PostToolUse"] == 0
              and first["PostInvocation"] >= 1, f"delta={dict(first)}"),
        check("dispatch.turn-2", second["Stop"] == 1 and second["PostToolUse"] == 1
              and second["PostInvocation"] >= 2 and len(tool_lines) == 1
              and tool_lines[0]["payload"]["toolCall"].get("name") == "read_file",
              f"delta={dict(second)}"),
        check("dispatch.all-four", set(total) == set(EVENTS), f"events={sorted(total)}"),
        check("tap.count", bool(taps) and len(taps) == len(lines),
              f"taps={len(taps)} lines={len(lines)}"),
        check("tap.exit-zero", bool(taps) and not tap_events_bad("rc", 0),
              f"nonzero={tap_events_bad('rc', 0)}"),
        check("tap.stdout", bool(taps) and not tap_events_bad("stdout", b"{}\n")),
        check("tap.stderr", bool(taps) and not tap_events_bad("stderr", b"")),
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

    def __init__(self, root):
        self.root = root
        self.home = root / "home"
        self.workspace = root / "workspace"
        self.tap = root / "tap"
        self.installed = self.home / ".gemini" / "config" / "plugins" / PLUGIN_NAME
        self.hooklog = self.installed / LOG_NAME

    def build(self):
        for rel in (".gemini/antigravity-cli", ".config/antigravity"):
            (self.home / rel).mkdir(parents=True)
        for name in ("workspace", "tmp", "run", "tap"):
            (self.root / name).mkdir()
        (self.workspace / "probe-target.txt").write_text("probe-ok\n")
        shim = self.tap / "python3"
        shim.write_text(SHIM.replace("@TAP@", str(self.tap)))
        shim.chmod(0o755)

    def bwrap(self, tap, live):
        """bwrap arguments; the command to run is appended after them."""
        path = f"{self.tap}:/usr/bin:/bin" if tap else "/usr/bin:/bin"
        args = ["bwrap", "--die-with-parent", "--ro-bind", "/", "/",
                "--dev", "/dev", "--proc", "/proc",
                "--bind", str(self.root), str(self.root), "--chdir", str(self.workspace),
                "--clearenv", "--setenv", "HOME", str(self.home),
                "--setenv", "PATH", path,
                "--setenv", "XDG_CONFIG_HOME", str(self.home / ".config"),
                "--setenv", "XDG_RUNTIME_DIR", str(self.root / "run"),
                "--setenv", "TMPDIR", str(self.root / "tmp"),
                "--setenv", "TERM", "xterm-256color"]
        if not live:
            return args + ["--unshare-net", "--"]
        # Private, ephemeral profile dirs; the real auth files are read-only.
        return (args
                + ["--tmpfs", str(self.home / ".gemini" / "antigravity-cli"),
                   "--tmpfs", str(self.home / ".config" / "antigravity")]
                + auth_mounts(self.home) + ["--"])

    def agy(self, agy_path, *args):
        return subprocess.run(self.bwrap(tap=False, live=False) + [agy_path, *args],
                              capture_output=True, text=True, timeout=120)

    def install(self, agy_path, plugin_dir):
        proc = self.agy(agy_path, "plugin", "validate", "--strict", str(plugin_dir))
        if proc.returncode != 0 or "Validation passed" not in proc.stdout:
            raise GateError("strict validation failed: "
                            + (proc.stdout + proc.stderr).strip()[-300:])
        proc = self.agy(agy_path, "plugin", "install", str(plugin_dir))
        if proc.returncode != 0:
            raise GateError("plugin install failed: " + (proc.stdout + proc.stderr).strip()[-300:])
        proc = self.agy(agy_path, "plugin", "list", "--json")
        try:
            listed = [item for item in json.loads(proc.stdout) if item.get("name") == PLUGIN_NAME]
        except ValueError:
            listed = []
        expected = {"enabled": True, "path": str(self.installed), "hooks": [PLUGIN_NAME]}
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


def run_scenario(name, repo_plugin, scratch, agy_path):
    box = Sandbox(scratch / name)
    box.build()
    plugin_dir = Path(repo_plugin)
    if name == "broken":
        plugin_dir = box.root / "plugin-broken"
        broken_copy(repo_plugin, plugin_dir)
        (box.tap / f"fault.{CLOSED_STDOUT_EVENT}.close-stdout").write_text("")
    check_bundle(plugin_dir)
    box.install(agy_path, plugin_dir)

    argv = (["timeout", "--foreground", "-k", "5s", "300s"]
            + box.bwrap(tap=True, live=True) + [agy_path, "--log-file", "/dev/null"])
    tui = Tui(argv, box.workspace, scratch / f"{name}.render.log")
    marks = {}
    snapshots = []
    try:
        tui.reach_composer()
        snapshots.append(hook_names(box.hooklog))
        turns = [(TURN_PLAIN, REPLY_PLAIN), (TURN_TOOL, REPLY_TOOL)]
        if name == "broken":
            turns = turns[1:]
        for index, (prompt, reply) in enumerate(turns, start=1):
            if name == "healthy":
                done = lambda: hook_names(box.hooklog).count("Stop") >= index
            else:  # the broken handler writes no log line; the tap still sees Stop
                done = lambda: any(tap["event"] == "Stop" for tap in read_taps(box.tap))
            marks[reply] = tui.turn(prompt, done)
            tui.settle()
            snapshots.append(hook_names(box.hooklog))
        exit_code = tui.quit()
    finally:
        tui.close()

    text = clean(tui.buf)
    replies = {
        "plain": REPLY_PLAIN in text[marks.get(REPLY_PLAIN, len(text)):] if name == "healthy" else True,
        "tool": REPLY_TOOL in text[marks[REPLY_TOOL]:],
    }
    raw, lines = read_log(box.hooklog)
    evidence = {"lines": lines, "raw": raw, "taps": read_taps(box.tap),
                "snapshots": snapshots, "exit": exit_code, "replies": replies}
    checks = (healthy_checks if name == "healthy" else broken_checks)(evidence)
    return {
        "verdict": "pass" if all(item["ok"] for item in checks) else "fail",
        "checks": checks,
        **summarize(snapshots, evidence["taps"]),
        "payload_keys": {event: sorted({key
                                        for line in lines
                                        if type(line) is dict and line.get("hook") == event
                                        and type(line.get("payload")) is dict
                                        for key in line["payload"]})
                         for event in EVENTS},
    }


# ---- offline self-test ----------------------------------------------------

def line(hook, **payload):
    return {"hook": hook, "ts": "2026-11-24T18:00:00.000001Z",
            "payload": {"conversationId": "cid", "hookEventName": hook, "modelName": "m",
                        "lastUserInput": "[redacted 12ch]", **payload}}


def good_healthy():
    stop = dict(executionNum=0, terminationReason="NO_TOOL_CALL", fullyIdle=True,
                continuationActive=False)
    lines = [line("SessionStart"), line("PostInvocation", invocationNum=0, initialNumSteps=1),
             line("Stop", **stop),
             line("PostToolUse", stepIdx=4, error="",
                  toolCall={"id": "c", "name": "read_file", "args": "[redacted]"}),
             line("PostInvocation", invocationNum=0, initialNumSteps=3),
             line("PostInvocation", invocationNum=1, initialNumSteps=5), line("Stop", **stop)]
    return {
        "lines": deepcopy(lines),
        "raw": b"".join(json.dumps(item).encode() + b"\n" for item in lines),
        "taps": [{"event": item["hook"], "rc": 0, "stdout": b"{}\n", "stderr": b""}
                 for item in lines],
        "snapshots": [["SessionStart"], ["SessionStart", "PostInvocation", "Stop"],
                      [item["hook"] for item in lines]],
        "exit": 0, "replies": {"plain": True, "tool": True},
    }


def good_broken():
    taps = [{"event": event, "rc": 0, "stdout": b"{}\n", "stderr": b""} for event in EVENTS]
    taps[2]["stdout"] = None  # PostToolUse ran with stdout closed
    return {"lines": [], "raw": b"", "taps": taps, "exit": 0, "replies": {"tool": True}}


def mutations():
    healthy = [
        ("session.completed", lambda e: e.__setitem__("exit", 124)),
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
        ("dispatch.session-start", lambda e: e["snapshots"][2].append("SessionStart")),
        ("dispatch.turn-1", lambda e: e["snapshots"][1].append("PostToolUse")),
        ("dispatch.turn-2", lambda e: e["snapshots"][2].pop()),
        ("dispatch.all-four", lambda e: e["snapshots"][2].remove("PostToolUse")),
        ("tap.count", lambda e: e["taps"].pop()),
        ("tap.exit-zero", lambda e: e["taps"][4].__setitem__("rc", 1)),
        ("tap.stdout", lambda e: e["taps"][4].__setitem__("stdout", b"{}\nnoise\n")),
        ("tap.stderr", lambda e: e["taps"][4].__setitem__("stderr", b"Traceback")),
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
    return [("healthy", healthy, good_healthy(), healthy_checks),
            ("broken", broken, good_broken(), broken_checks)]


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
    expected = {"counts": {"SessionStart": 1, "PostInvocation": 3, "Stop": 2, "PostToolUse": 1},
                "tap_counts": {"SessionStart": 1, "PostInvocation": 3, "Stop": 2, "PostToolUse": 1}}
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
    parser.add_argument("--scenario", choices=("healthy", "broken"))
    parser.add_argument("--keep", action="store_true")
    parser.add_argument("--human", action="store_true")
    args = parser.parse_args(argv)
    if args.selftest:
        return selftest()
    if not args.accept_onboarding:
        parser.error("--accept-onboarding is required: a live run completes agy's first-run "
                     "screens inside the sandbox and spends model calls")

    repo = Path(__file__).resolve().parents[1]
    plugin = repo / "plugin"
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
    scenarios = [args.scenario] if args.scenario else ["healthy", "broken"]
    report = {"agy": version, "scratch": str(scratch), "scenarios": {}}
    for name in scenarios:
        try:
            report["scenarios"][name] = run_scenario(name, plugin, scratch, agy_path)
        except GateError as error:
            report["scenarios"][name] = {"verdict": "error", "error": str(error)}
    passed = all(item["verdict"] == "pass" for item in report["scenarios"].values())
    (scratch / "report.json").write_text(json.dumps(report, indent=1, sort_keys=True) + "\n")

    if args.human:
        for name, result in report["scenarios"].items():
            print(f"[{name}] {result['verdict']}" + (f": {result['error']}" if "error" in result else ""))
            for item in result.get("checks", []):
                print(f"  {'ok  ' if item['ok'] else 'FAIL'} {item['name']}  {item['detail']}")
    if passed and not args.keep:
        shutil.rmtree(scratch)
        report["scratch"] = None
    else:
        print(f"scratch kept: {scratch}", file=sys.stderr)
    print(json.dumps(report, indent=1, sort_keys=True))
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
