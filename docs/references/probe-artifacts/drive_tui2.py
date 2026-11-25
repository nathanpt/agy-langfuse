#!/usr/bin/env python3
"""Drive agy TUI over a pty: two turns in one conversation, gated on Stop hooks."""
import os, time, json, select, signal, threading, subprocess, fcntl, struct, termios, pty

HOMEDIR = "/tmp/agy-probe-tui"
WORKSPACE = f"{HOMEDIR}/workspace"
HOOKLOG = f"{HOMEDIR}/hooklog.ndjson"
RACE = f"{HOMEDIR}/race.log"
TUILOG = f"{HOMEDIR}/tui2.log"
AGY = "/home/<user>/.local/bin/agy"

race = open(RACE, "a", buffering=1)
def rlog(ev, **kw):
    race.write(json.dumps({"wall": time.time(), "iso": time.strftime("%H:%M:%S", time.gmtime()), "ev": ev, **kw}) + "\n")

def wc_lines(path):
    try:
        with open(path, "rb") as f:
            return sum(1 for _ in f)
    except FileNotFoundError:
        return None

hooklog_off = os.path.getsize(HOOKLOG) if os.path.exists(HOOKLOG) else 0
state = {"cid": None, "tpath": None, "lines": 0, "stops": 0}
stop = threading.Event()

def watcher():
    off = hooklog_off
    rlog("watcher_start", off=off)
    while not stop.is_set():
        try:
            with open(HOOKLOG, "rb") as f:
                f.seek(off)
                data = f.read()
        except FileNotFoundError:
            data = b""
        if data:
            off += len(data)
            for line in data.decode(errors="replace").splitlines():
                if not line.strip():
                    continue
                try:
                    rec = json.loads(line)
                except Exception:
                    continue
                h = rec.get("hook")
                rlog("hook", hook=h, ts=rec.get("ts"),
                     inv=(rec.get("payload") or {}).get("invocationNum"))
                if state["cid"] is None:
                    cid = (rec.get("payload") or {}).get("conversationId")
                    if cid:
                        state["cid"] = cid
                        state["tpath"] = (rec.get("payload") or {}).get("transcriptPath")
                        rlog("conv_detected", cid=cid, tpath=state["tpath"])
                if h == "Stop":
                    state["stops"] += 1
                    rlog("stop_seen", n=state["stops"])
        t = state["tpath"]
        if t:
            try:
                st = os.stat(t)
                lines = wc_lines(t)
                if lines != state["lines"]:
                    rlog("transcript_grow", lines=lines, size=st.st_size, mtime=st.st_mtime)
                    state["lines"] = lines
            except FileNotFoundError:
                pass
        stop.wait(0.12)

wt = threading.Thread(target=watcher, daemon=True)
wt.start()

mfd, sfd = pty.openpty()
fcntl.ioctl(sfd, termios.TIOCSWINSZ, struct.pack("HH", 50, 200))
env = dict(os.environ)
env["TERM"] = "xterm-256color"
p = subprocess.Popen([AGY], stdin=sfd, stdout=sfd, stderr=sfd, cwd=WORKSPACE, env=env, preexec_fn=os.setsid)
os.close(sfd)
rlog("spawned", pid=p.pid)
out = open(TUILOG, "wb")
t0 = time.time()

def pump(until=None, timeout=120, quiet=1.0):
    last = b""; lastdata = time.time(); end = time.time() + timeout
    while time.time() < end:
        r, _, _ = select.select([mfd], [], [], 0.25)
        if r:
            try:
                chunk = os.read(mfd, 65536)
            except OSError:
                break
            if not chunk:
                break
            out.write(chunk); out.flush()
            last = chunk; lastdata = time.time()
            if until and until(last):
                rlog("pump_pred_hit", age=round(time.time() - t0, 2))
                return last
        else:
            if until is None and time.time() - lastdata > quiet:
                return last
        if p.poll() is not None:
            rlog("proc_exit", code=p.returncode); return last
    rlog("pump_timeout"); return last

def send(s):
    rlog("send", text=s); os.write(mfd, s.encode())

def wait_stop(max_stops, timeout=150):
    end = time.time() + timeout
    while time.time() < end:
        if state["stops"] >= max_stops or p.poll() is not None:
            return True
        time.sleep(0.2)
    rlog("wait_stop_timeout"); return False

# readiness: banner + composer visible and output quiet
ready = lambda b: b"Antigravity CLI" in b or (b"\n> " in b)
pump(until=ready, timeout=90)
deadline = time.time() + 6
while time.time() < deadline:  # drain startup paint
    pump(until=None, timeout=2, quiet=1.5)
rlog("ready", elapsed=round(time.time() - t0, 2))
time.sleep(1.0)

base = state["stops"]
send("Reply with exactly: alpha-one\r")
rlog("turn1_sent")
wait_stop(base + 1)
time.sleep(1.5)
pump(until=None, timeout=10, quiet=2.0)
rlog("turn1_done", elapsed=round(time.time() - t0, 2))

base = state["stops"]
send("Use read_file to read probe-target.txt in the current directory, then report the magic word verbatim. Do not use run_command.\r")
rlog("turn2_sent")
wait_stop(base + 1)
time.sleep(2.0)
pump(until=None, timeout=10, quiet=2.0)
rlog("turn2_done", elapsed=round(time.time() - t0, 2))

send("/quit\r")
rlog("quit_sent")
pump(until=None, timeout=15, quiet=2.0)
if p.poll() is None:
    os.killpg(os.getpgid(p.pid), signal.SIGTERM)
    try:
        p.wait(5)
    except subprocess.TimeoutExpired:
        os.killpg(os.getpgid(p.pid), signal.SIGKILL); p.wait(5)
rlog("done", elapsed=round(time.time() - t0, 2), cid=state["cid"], stops=state["stops"])
stop.set(); wt.join(1)
out.close()
print(json.dumps({"cid": state["cid"], "exit": p.returncode, "stops": state["stops"]}))
