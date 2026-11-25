#!/usr/bin/env python3
"""Drive agy TUI over a pty: two turns in one conversation, second triggers a read_file tool call."""
import os, sys, time, json, select, signal, threading, subprocess, fcntl, struct, termios

HOMEDIR = "/tmp/agy-probe-tui"
WORKSPACE = f"{HOMEDIR}/workspace"
HOOKLOG = f"{HOMEDIR}/hooklog.ndjson"
RACE = f"{HOMEDIR}/race.log"
TUILOG = f"{HOMEDIR}/tui.log"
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

def tail(path, start_off):
    try:
        with open(path, "rb") as f:
            f.seek(start_off)
            return f.read()
    except FileNotFoundError:
        return b""

hooklog_start = os.path.getsize(HOOKLOG) if os.path.exists(HOOKLOG) else 0
seen_hook_off = hooklog_start
conv_state = {"cid": None, "tpath": None, "size": 0, "lines": 0}

stop = threading.Event()
def watcher():
    global seen_hook_off
    rlog("watcher_start", hooklog_start=hooklog_start)
    while not stop.is_set():
        data = tail(HOOKLOG, seen_hook_off)
        if data:
            seen_hook_off += len(data)
            for line in data.decode(errors="replace").splitlines():
                if not line.strip():
                    continue
                try:
                    rec = json.loads(line)
                except Exception:
                    rlog("hookparse_error")
                    continue
                rlog("hook", hook=rec.get("hook"), ts=rec.get("ts"))
                if conv_state["cid"] is None:
                    cid = rec.get("payload", {}).get("conversationId")
                    if cid:
                        conv_state["cid"] = cid
                        conv_state["tpath"] = rec.get("payload", {}).get("transcriptPath")
                        rlog("conv_detected", cid=cid, tpath=conv_state["tpath"])
                if rec.get("hook") == "PostInvocation" and conv_state["tpath"]:
                    t = conv_state["tpath"]
                    rlog("postinv_readback", path=t, lines=wc_lines(t),
                         size=os.path.getsize(t) if os.path.exists(t) else None,
                         mtime=os.path.getmtime(t) if os.path.exists(t) else None)
                    try:
                        with open(t) as f:
                            recs = [json.loads(l) for l in f if l.strip()]
                        pr = [r for r in recs if r.get("type") == "PLANNER_RESPONSE"]
                        rlog("postinv_planner_records", count=len(pr),
                             last=dict(step_index=pr[-1].get("step_index"), created_at=pr[-1].get("created_at"),
                                       model=pr[-1].get("model"), input_tokens=pr[-1].get("input_tokens"),
                                       cache_read_tokens=pr[-1].get("cache_read_tokens"),
                                       output_tokens=pr[-1].get("output_tokens")) if pr else None)
                    except Exception as e:
                        rlog("postinv_readback_err", err=str(e))
        # transcript polling
        t = conv_state["tpath"]
        if t:
            try:
                st = os.stat(t)
                if st.st_size != conv_state["size"] or True:
                    lines = wc_lines(t)
                    if lines != conv_state["lines"]:
                        rlog("transcript_grow", lines=lines, size=st.st_size, mtime=st.st_mtime)
                        conv_state["lines"] = lines
                    conv_state["size"] = st.st_size
            except FileNotFoundError:
                pass
        stop.wait(0.15)

wt = threading.Thread(target=watcher, daemon=True)
wt.start()

# --- pty session ---
import pty
mfd, sfd = pty.openpty()
fcntl.ioctl(sfd, termios.TIOCSWINSZ, struct.pack("HH", 50, 200))
env = dict(os.environ)
env.update({"TERM": "xterm-256color", "HOME": os.environ.get("HOME", os.path.expanduser("~"))})
p = subprocess.Popen([AGY], stdin=sfd, stdout=sfd, stderr=sfd, cwd=WORKSPACE, env=env,
                     preexec_fn=os.setsid)
os.close(sfd)
rlog("spawned", pid=p.pid)

out = open(TUILOG, "wb")
t0 = time.time()
def pump(until_pred=None, timeout=120, quiet_end=1.2):
    """Read pty into tui.log; return when until_pred(last_chunk) true or timeout."""
    last = b""
    lastdata = time.time()
    end = time.time() + timeout
    while time.time() < end:
        r, _, _ = select.select([mfd], [], [], 0.3)
        if r:
            try:
                chunk = os.read(mfd, 65536)
            except OSError:
                break
            if not chunk:
                break
            out.write(chunk); out.flush()
            last = chunk; lastdata = time.time()
            if until_pred and until_pred(last):
                rlog("pump_pred_hit", age=round(time.time() - t0, 3))
                return last
        elif until_pred is None and time.time() - lastdata > quiet_end:
            return last
        if p.poll() is not None:
            rlog("proc_exit", code=p.returncode)
            return last
    rlog("pump_timeout")
    return last

def send(s):
    rlog("send", text=s)
    os.write(mfd, s.encode())

# wait for TUI ready: look for input prompt (">" box) or any model line
ready_marker = lambda b: (b">" in b and len(b) < 4000) or b"esc" in b.lower()
pump(until_pred=ready_marker, timeout=90)
rlog("ready_wait_done", elapsed=round(time.time() - t0, 2))
time.sleep(1.0)

send("Reply with exactly: alpha-one\r")
rlog("turn1_sent")
pump(until_pred=None, timeout=180, quiet_end=8.0)
rlog("turn1_settled", elapsed=round(time.time() - t0, 2))
time.sleep(2.0)

send("Use read_file to read probe-target.txt in the current directory, then tell me the magic word.\r")
rlog("turn2_sent")
pump(until_pred=None, timeout=180, quiet_end=10.0)
rlog("turn2_settled", elapsed=round(time.time() - t0, 2))
time.sleep(3.0)

send("/quit\r")
rlog("quit_sent")
try:
    pump(until_pred=None, timeout=15, quiet_end=2.0)
except Exception:
    pass
if p.poll() is None:
    rlog("sigterm")
    os.killpg(os.getpgid(p.pid), signal.SIGTERM)
    try:
        p.wait(5)
    except subprocess.TimeoutExpired:
        rlog("sigkill")
        os.killpg(os.getpgid(p.pid), signal.SIGKILL)
        p.wait(5)
rlog("done", elapsed=round(time.time() - t0, 2), cid=conv_state["cid"])
stop.set(); wt.join(1)
out.close()
print(json.dumps({"cid": conv_state["cid"], "tui_exit": p.returncode}))
